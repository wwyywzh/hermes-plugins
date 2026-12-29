"""system-monitor 插件 — macOS 资源监控后端。

由 web 服务器挂载为 /api/plugins/system-monitor/*，复用现有本地服务端口，绝不新开监听。

与前端 ~/.hermes/desktop-plugins/system-monitor/plugin.js 的契约：
- GET /snapshot  全量快照 + 历史序列（右侧 pane）
- GET /summary   轻量快照 + 最近 60 拍 CPU/GPU 历史（状态栏 chip）
- GET /health    存活探针（快慢线程、stale/degraded 与探针错误）
- GET /stats     旧版扁平结构，保留兼容（其他消费方可能仍在调用）

设计要点：
- 只读：psutil + ioreg + macmon 采样，不写任何文件。
- 后台采样线程：2s 一拍，惰性启动（首个请求才起线程，线程安全），带上一拍的
  delta 计算 CPU% / 每核 / 网卡吞吐 / 磁盘 IO / 进程 CPU。速率型指标依赖两次
  采样的差值，因此首拍（stale_first=True）速率指标为 None，前端显示 '—'。
- 快慢分离：macmon/ioreg 子进程一次 ~1.1s，放进主采样循环会让 2s 节奏漂移，
  超时还会连坐全部指标。它们由独立的慢速线程 ~5s 刷新一份共享快照，
  主采样循环只读内存缓存。
- 环形历史：保留最近 600 拍（约 20 分钟），/snapshot 下发最近 180 拍（约 6 分钟）
  供前端画 sparkline，响应体积可控。
- 时间基准：速率计算与缓存 TTL 用 time.monotonic()（时钟校时/回拨不受影响），
  展示用时间戳才用 time.time()。
- 温度：macmon pipe --samples 1（Apple Silicon，免 sudo）+ ioreg 电池温度兜底；
  读不到就空 dict（前端整段隐藏）。
"""
from __future__ import annotations

import json
import logging
import platform
import plistlib
import shutil
import socket
import subprocess
import threading
import time
from collections import deque

import psutil
from fastapi import APIRouter

log = logging.getLogger(__name__)

router = APIRouter()

SAMPLE_INTERVAL_S = 2.0
HISTORY_MAX = 600          # 600 拍 ≈ 20 分钟
HISTORY_SERVE = 180        # /snapshot 下发的拍数 ≈ 6 分钟

# 真实文件系统：参与磁盘用量统计。伪 FS / APFS 系统卷一律跳过。
_REAL_FS = {"apfs", "hfs", "exfat", "msdos", "ntfs", "smbfs", "nfs", "webdav", "afpfs"}
# 与 / 同一个 APFS 容器或纯系统卷：数字与 / 重复，跳过避免刷屏。
_SKIP_MOUNTS = {
    "/System/Volumes/Data",
    "/System/Volumes/VM",
    "/System/Volumes/Preboot",
    "/System/Volumes/Update",
    "/System/Volumes/Recovery",
    "/System/Volumes/xarts",
    "/System/Volumes/iSCPreboot",
    "/System/Volumes/Hardware",
    "/private/var/vm",
}
# macOS 上这些网卡不是"用户网络流量"，进榜只会干扰。
_SKIP_IFACES = {"lo0", "gif0", "stf0", "awdl0", "llw0", "bridge0"}


# ────────────────────────── 单拍读取 ──────────────────────────

def _cpu_times() -> list:
    """[(user, nice, system, idle), ...]：第 0 项是各核汇总，之后逐核。"""
    try:
        per = psutil.cpu_times(percpu=True)
    except Exception:
        return []
    if not per:
        return []
    total = [0.0, 0.0, 0.0, 0.0]
    for t in per:
        total[0] += t.user
        total[1] += getattr(t, "nice", 0.0) or 0.0
        total[2] += t.system
        total[3] += t.idle
    rows = [tuple(total)]
    for t in per:
        rows.append((t.user, getattr(t, "nice", 0.0) or 0.0, t.system, t.idle))
    return rows


def _busy_pct(cur: tuple, prev: tuple) -> float | None:
    """两次 cpu_times 的繁忙占比（idle 视为空闲）。"""
    d = [c - p for c, p in zip(cur, prev)]
    total = sum(d)
    if total <= 0:
        return None
    return round(min(100.0, max(0.0, (total - d[3]) / total * 100)), 1)


def _read_mem() -> dict:
    try:
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
    except Exception:
        return {}
    used = max(0, vm.total - vm.available)
    swap_total = getattr(sw, "total", 0) or 0
    swap_used = getattr(sw, "used", 0) or 0
    return {
        "total": vm.total,
        "used": used,
        "available": vm.available,
        "swap_total": swap_total,
        "swap_used": swap_used,
        "pct": round(used / vm.total * 100, 1) if vm.total else 0.0,
    }


def _real_mounts() -> list:
    """[(part, usage)]：真实、可读、非系统容器的挂载点。

    macOS APFS 上 '/' 是只读的系统快照（十几 GB），用户真正关心的是同一个容器里的
    数据卷 —— 这里把 '/' 这一行按数据卷的用量报告，避免显示成 2.8%。
    """
    out = []
    try:
        parts = list(psutil.disk_partitions(all=False))
    except Exception:
        return out

    data_usage = None
    data_dev = None
    for p in parts:
        if p.mountpoint == "/System/Volumes/Data":
            try:
                data_usage = psutil.disk_usage(p.mountpoint)
                data_dev = p.device
            except Exception:
                data_usage = None
            break

    seen = set()
    for p in parts:
        if p.mountpoint == "/":
            try:
                usage = data_usage or psutil.disk_usage("/")
            except Exception:
                continue
            seen.add((usage.total, usage.used))
            out.append((p._replace(device=data_dev) if data_dev else p, usage))
            continue
        if p.mountpoint.startswith("/System/Volumes/"):
            continue
        if p.fstype not in _REAL_FS or p.mountpoint in _SKIP_MOUNTS:
            continue
        if p.mountpoint == "/Volumes/Recovery" or p.mountpoint.endswith("/Recovery"):
            continue
        try:
            usage = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        if not usage.total:
            continue
        # 同一个卷的多条记录按 (total, used) 去重
        key = (usage.total, usage.used)
        if key in seen:
            continue
        seen.add(key)
        out.append((p, usage))
    return out


def _mount_rows(mounts: list) -> list:
    return [
        {
            "mount": p.mountpoint,
            "dev": p.device,
            "fs": p.fstype,
            "used": usage.used,
            "total": usage.total,
            "pct": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
        }
        for p, usage in mounts
    ]


def _read_net() -> dict:
    """{iface: (rx_bytes, tx_bytes)}，跳过 lo0 等非用户流量网卡。"""
    out = {}
    try:
        counters = psutil.net_io_counters(pernic=True)
    except Exception:
        return out
    for iface, c in counters.items():
        if iface in _SKIP_IFACES or iface.startswith("utun"):
            continue
        out[iface] = (c.bytes_recv, c.bytes_sent)
    return out


def _read_procs() -> dict:
    """{pid: (name, cpu_seconds, rss_bytes)}，cpu_seconds = utime + stime。"""
    procs = {}
    for pr in psutil.process_iter(["pid", "name", "cpu_times", "memory_info"]):
        try:
            info = pr.info
            ct = info.get("cpu_times")
            mi = info.get("memory_info")
            if ct is None or mi is None:
                continue
            name = (info.get("name") or "?")[:24]
            procs[info["pid"]] = (name, ct.user + ct.system, getattr(mi, "rss", 0) or 0)
        except Exception:
            continue
    return procs


def _loadavg() -> list:
    try:
        one, five, fifteen = psutil.getloadavg()
        return [round(one, 2), round(five, 2), round(fifteen, 2)]
    except Exception:
        return [0.0, 0.0, 0.0]


def _freq_mhz(macmon: dict | None = None) -> int | None:
    """psutil.cpu_freq() 在 Apple Silicon 上会返回 4 之类的假值，优先用 macmon 的实测频率。"""
    data = macmon if macmon is not None else _slow_snapshot()["macmon"]
    data = data or {}
    cands = [
        v for v in (data.get("pcpu_freq_mhz"), data.get("ecpu_freq_mhz"))
        if isinstance(v, (int, float)) and v > 300
    ]
    if cands:
        return int(max(cands))
    try:
        f = psutil.cpu_freq()
    except Exception:
        return None
    if not f or not f.current or f.current < 500:
        return None
    return int(f.current)


# macmon / ioreg 有子进程和 IOKit 成本：一次 macmon ~1.1s（实测），放进 2s
# 快采样循环会让节奏漂移、超时连坐所有指标。它们由 _slow_metrics 后台线程
# 定期刷新一份共享快照，快采样循环与请求线程都只读内存缓存（O(1)）。
# 慢指标刷新节奏：macmon 5s，ioreg 电池 30s。
# 所有 TTL/年龄计算用 time.monotonic()：时钟校时/回拨不会影响调度。
_SLOW_REFRESH_S = 5.0
_BATT_REFRESH_S = 30.0
_slow_lock = threading.Lock()  # 保护 _slow_state 的读写
_slow_state = {
    "macmon": None,               # 最近一次成功的 macmon 帧（失败时保留旧值）
    "macmon_available": None,     # 二进制是否存在；None=尚未探测
    "macmon_ok": None,            # 最近一次探测是否成功
    "macmon_error": None,
    "macmon_updated": 0.0,        # 最近一次成功 macmon 探测（monotonic）
    "batt_temp": None,            # 最近一次成功的电池温度 °C
    "batt_info": None,            # 最近一次成功的电池/充电详情 dict
    "batt_error": None,           # 无电池/无字段不算错误，异常才算
    "batt_updated": 0.0,
}
_SLOW_STALE_AFTER_S = 3 * _SLOW_REFRESH_S
_slow_thread: threading.Thread | None = None
_slow_start_lock = threading.Lock()
_slow_stop = threading.Event()


def _macmon_probe() -> tuple[dict | None, bool, str | None]:
    """返回 (data, binary_available, error)。失败与未安装是不同状态。"""
    if not shutil.which("macmon"):
        return None, False, None
    try:
        # --samples 1：macmon 输出一帧后自行退出；timeout 兜底
        proc = subprocess.run(
            ["macmon", "pipe", "--samples", "1"],
            capture_output=True, text=True, timeout=4,
        )
        lines = (proc.stdout or "").splitlines()
        if not lines:
            return None, True, "macmon 未返回数据"
        return json.loads(lines[0]), True, None
    except Exception as e:
        return None, True, f"{type(e).__name__}: {e}"


def _find_key_recursive(obj, key: str):
    """在嵌套 IORegistry plist 里找指定键的第一个值。"""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = _find_key_recursive(v, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key_recursive(v, key)
            if found is not None:
                return found
    return None


def _signed_int(val, bits: int = 64) -> int | None:
    if not isinstance(val, int) or isinstance(val, bool):
        return None
    half = 1 << (bits - 1)
    if val >= half:
        return val - (1 << bits)
    return val


def _is_num(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_int(val) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _first_int(*vals) -> int | None:
    for v in vals:
        if _is_int(v):
            return v
    return None


def _battery_probe() -> tuple[float | None, dict | None, str | None]:
    """用 ioreg -a (XML plist) 一次采出电池温度、健康度、循环次数、充放功率与适配器规格。

    返回 (temp_c, batt_info, error)。无电池属于不可用，不是异常。
    """
    try:
        proc = subprocess.run(
            ["ioreg", "-rn", "AppleSmartBattery", "-l", "-w0", "-a"],
            capture_output=True, timeout=4,
        )
        if not proc.stdout:
            return None, None, None
        items = plistlib.loads(proc.stdout)
        if not items or not isinstance(items[0], dict):
            return None, None, None
        d = items[0]
        bd = d.get("BatteryData") or {}

        # 温度（macOS 26+ 在 IORegistryEntryChildren[0].BatteryData 下）
        raw_temp = _find_key_recursive(d, "VirtualTemperature")
        if not _is_int(raw_temp):
            raw_temp = _find_key_recursive(d, "Temperature")
        lifetime_max = _find_key_recursive(d, "MaximumTemperature")
        temp_c = None
        if _is_int(raw_temp):
            max_f = float(lifetime_max) if _is_num(lifetime_max) else None
            temp_c = _battery_temp_celsius(raw_temp, max_f)

        info: dict = {}
        cur_pct = d.get("CurrentCapacity")
        if _is_num(cur_pct):
            info["percent"] = int(cur_pct)
        if isinstance(d.get("ExternalConnected"), bool):
            info["plugged"] = d["ExternalConnected"]
        if isinstance(d.get("IsCharging"), bool):
            info["charging"] = d["IsCharging"]
        if isinstance(d.get("FullyCharged"), bool):
            info["fully_charged"] = d["FullyCharged"]

        cycle = _first_int(d.get("CycleCount"), bd.get("CycleCount"))
        if cycle is not None and cycle >= 0:
            info["cycle_count"] = cycle
        design_cycles = d.get("DesignCycleCount9C")
        if _is_int(design_cycles) and design_cycles > 0:
            info["design_cycle_count"] = design_cycles

        design_cap = _first_int(bd.get("DesignCapacity"), d.get("DesignCapacity"))
        full_cap = _first_int(
            bd.get("FullChargeCapacity"),
            bd.get("AppleRawMaxCapacity"),
            d.get("AppleRawMaxCapacity"),
        )
        raw_cur = _first_int(bd.get("AppleRawCurrentCapacity"), d.get("AppleRawCurrentCapacity"))
        if design_cap is not None and design_cap > 0:
            info["design_mah"] = design_cap
        if full_cap is not None and full_cap > 0:
            info["full_mah"] = full_cap
        if raw_cur is not None and raw_cur >= 0:
            info["current_mah"] = raw_cur
        if design_cap is not None and design_cap > 0 and full_cap is not None and full_cap > 0:
            info["health_pct"] = round(full_cap / design_cap * 100, 1)

        volt_mv = d.get("Voltage")
        amp_ma = _signed_int(d.get("InstantAmperage"))
        if amp_ma is None:
            amp_ma = _signed_int(d.get("Amperage"))
        if _is_int(volt_mv) and volt_mv > 0:
            info["voltage_v"] = round(volt_mv / 1000.0, 2)
        if amp_ma is not None:
            info["amperage_a"] = round(amp_ma / 1000.0, 2)
        if _is_int(volt_mv) and volt_mv > 0 and amp_ma is not None:
            # 正值表示向电池充电功率，负值表示电池放电功率，0 表示外部旁路供电
            info["battery_w"] = round((volt_mv * amp_ma) / 1_000_000.0, 2)

        tr = d.get("TimeRemaining")
        if _is_int(tr) and 0 < tr < 65535:
            info["time_remaining_min"] = tr

        ad = d.get("AdapterDetails") or {}
        if isinstance(ad, dict) and ad:
            adapter: dict = {}
            if _is_num(ad.get("Watts")):
                adapter["watts"] = int(ad["Watts"])
            if _is_num(ad.get("AdapterVoltage")):
                adapter["voltage_v"] = round(ad["AdapterVoltage"] / 1000.0, 1)
            if _is_num(ad.get("Current")):
                adapter["current_a"] = round(ad["Current"] / 1000.0, 2)
            if isinstance(ad.get("Description"), str) and ad["Description"]:
                adapter["desc"] = ad["Description"]
            if adapter:
                info["adapter"] = adapter

        pt = d.get("PowerTelemetryData") or {}
        if isinstance(pt, dict):
            sys_in = pt.get("SystemPowerIn")
            if _is_num(sys_in) and sys_in >= 0:
                info["input_w"] = round(sys_in / 1000.0, 2)

        return temp_c, (info or None), None
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"


def _slow_metrics_loop():
    """慢指标刷新线程：macmon 5s，电池信息/温度 30s；失败不阻塞快采样。"""
    next_batt = 0.0
    while not _slow_stop.is_set():
        macmon, available, macmon_error = _macmon_probe()
        now = time.monotonic()
        batt_due = now >= next_batt
        batt_temp = batt_info = batt_error = None
        if batt_due:
            batt_temp, batt_info, batt_error = _battery_probe()
            next_batt = now + _BATT_REFRESH_S
        with _slow_lock:
            _slow_state["macmon_available"] = available
            _slow_state["macmon_ok"] = macmon is not None
            _slow_state["macmon_error"] = macmon_error
            if macmon is not None:
                _slow_state["macmon"] = macmon
                _slow_state["macmon_updated"] = now
            if batt_due:
                _slow_state["batt_error"] = batt_error
                if batt_temp is not None or batt_info is not None:
                    if batt_temp is not None:
                        _slow_state["batt_temp"] = batt_temp
                    if batt_info is not None:
                        _slow_state["batt_info"] = batt_info
                    _slow_state["batt_updated"] = now
        _slow_stop.wait(_SLOW_REFRESH_S)


def _ensure_slow_thread():
    """惰性启动慢指标线程（线程安全）。"""
    global _slow_thread
    if _slow_thread is not None and _slow_thread.is_alive():
        return
    with _slow_start_lock:
        if _slow_thread is not None and _slow_thread.is_alive():
            return
        _slow_stop.clear()
        _slow_thread = threading.Thread(
            target=_slow_metrics_loop, name="system-monitor-slow", daemon=True
        )
        _slow_thread.start()


def _slow_snapshot() -> dict:
    """读慢指标快照（不触发子进程），同时计算各探针的真实数据年龄。"""
    now = time.monotonic()
    with _slow_lock:
        macmon_age = (now - _slow_state["macmon_updated"]) if _slow_state["macmon_updated"] else None
        batt_age = (now - _slow_state["batt_updated"]) if _slow_state["batt_updated"] else None
        return {
            "macmon": _slow_state["macmon"],
            "macmon_available": _slow_state["macmon_available"],
            "macmon_ok": _slow_state["macmon_ok"],
            "macmon_error": _slow_state["macmon_error"],
            "macmon_age_s": round(macmon_age, 1) if macmon_age is not None else None,
            # 未安装是能力缺失，不是 stale；已安装但从未成功/数据过老才是 stale。
            "macmon_stale": bool(_slow_state["macmon_available"]) and (
                macmon_age is None or macmon_age > _SLOW_STALE_AFTER_S
            ),
            "batt_temp": _slow_state["batt_temp"],
            "batt_info": _slow_state["batt_info"],
            "batt_error": _slow_state["batt_error"],
            "batt_age_s": round(batt_age, 1) if batt_age is not None else None,
        }


def _gpu_from(macmon: dict | None) -> dict:
    """从 macmon 一帧里取 GPU 利用率/频率（同一帧，避免重复跑子进程）。"""
    data = macmon or {}
    ratio = data.get("gpu_active_ratio")
    freq = data.get("gpu_freq_mhz")
    mem_alloc = data.get("gpu_mem_alloc")
    mem_used = data.get("gpu_mem_in_use")
    return {
        "percent": round(ratio * 100, 1) if isinstance(ratio, (int, float)) else None,
        "freq_mhz": int(freq) if isinstance(freq, (int, float)) else None,
        "mem_alloc": int(mem_alloc) if isinstance(mem_alloc, (int, float)) else None,
        "mem_used": int(mem_used) if isinstance(mem_used, (int, float)) else None,
    }


def _power_from(macmon: dict | None) -> dict:
    """从同一帧 macmon 取功耗/电池状态（没有就空 dict，前端隐藏）。"""
    data = macmon or {}
    out = {}
    for k_src, k_dst in (
        ("cpu_power", "cpu_w"),
        ("gpu_power", "gpu_w"),
        ("sys_power", "sys_w"),
        ("chip_power", "chip_w"),
    ):
        v = data.get(k_src)
        if isinstance(v, (int, float)):
            out[k_dst] = round(v, 2)
    batt_pct = data.get("battery_percent")
    if isinstance(batt_pct, (int, float)):
        out["battery_pct"] = int(batt_pct)
    if isinstance(data.get("battery_charging"), bool):
        out["battery_charging"] = data["battery_charging"]
    if isinstance(data.get("battery_plugged"), bool):
        out["battery_plugged"] = data["battery_plugged"]
    # 风扇转速（无风扇机型为空数组 → 前端隐藏）
    fans = data.get("fans")
    if isinstance(fans, list) and fans:
        rpms = [f.get("rpm") for f in fans if isinstance(f, dict) and isinstance(f.get("rpm"), (int, float))]
        if rpms:
            out["fan_rpm"] = [int(r) for r in rpms]
    return out


def _mem_pressure_from(macmon: dict | None) -> dict:
    """从同一帧 macmon 取内存压力（Apple Silicon 的 Memory Pressure）。"""
    data = (macmon or {}).get("memory")
    if not isinstance(data, dict):
        return {}
    out = {}
    if isinstance(data.get("pressure_level"), (int, float)):
        out["pressure_level"] = int(data["pressure_level"])
    if isinstance(data.get("pressure_percent"), (int, float)):
        out["pressure_percent"] = int(data["pressure_percent"])
    if isinstance(data.get("ram_usage"), (int, float)):
        out["ram_usage"] = int(data["ram_usage"])
    return out


def _cpu_freqs_from(macmon: dict | None) -> dict:
    """从同一帧 macmon 取 P/E 核频率（不是最大值，分别展示）。"""
    data = macmon or {}
    out = {}
    p = data.get("pcpu_freq_mhz")
    e = data.get("ecpu_freq_mhz")
    if isinstance(p, (int, float)) and p > 300:
        out["p_mhz"] = int(p)
    if isinstance(e, (int, float)) and e > 300:
        out["e_mhz"] = int(e)
    return out


def _battery_temp_celsius(raw: int, lifetime_max: float | None) -> float | None:
    """把 AppleSmartBattery 的原始温度值解释成摄氏度。

    单位随平台/系统版本变，而两种解释的原始值都落在 3000 附近，靠数值区间分不开：
      老 Intel（顶层 Temperature）：0.1 K   → raw/10 - 273.15
      Apple Silicon / 新 macOS（BatteryData.Temperature）：0.01 °C → raw/100
    实测这台 M5：raw=3400 → 34.0 °C（0.01 °C），按 0.1 K 解释会得到 66.9 °C。

    判别手段是同一份 BatteryData 里的 LifetimeData.MaximumTemperature（整包历史最高温，
    单位 °C）：这颗电池 12 次循环、历史最高 43 °C，66.9 °C 不可能出现过，34.0 °C 才对。
    先按架构排候选顺序，再用历史最高温把离谱的解释剔掉；两边都离谱就宁可不报。
    """
    preferred = (raw / 100.0, raw / 10.0 - 273.15) if platform.machine() == "arm64" \
        else (raw / 10.0 - 273.15, raw / 100.0)
    for celsius in preferred:
        if not (-10.0 <= celsius <= 90.0):
            continue
        if lifetime_max is not None and celsius > lifetime_max + 5.0:
            continue      # 超过这颗电芯一生记录到的最高温 → 单位解释错了
        return round(celsius, 1)
    return None


def _battery_temp() -> float | None:
    """电池温度（°C）。从慢速线程的缓存读，不触发子进程。

    macOS 26+ 把 Temperature/VirtualTemperature 放进 AppleSmartBattery
    的嵌套字典，必须带 -l -w0 才不被截断（只有 -rn 时这两个键根本不出现）。
    """
    return _slow_snapshot()["batt_temp"]


def _read_temps(macmon: dict | None = None, batt_temp: float | None = None) -> dict:
    """温度汇总。优先用传入的 macmon/batt（同一帧），否则读慢速缓存。"""
    temps = {}
    data = macmon if macmon is not None else _slow_snapshot()["macmon"]
    t = (data or {}).get("temp") or {}
    if isinstance(t, dict):
        if isinstance(t.get("cpu_temp_avg"), (int, float)):
            temps["CPU"] = round(t["cpu_temp_avg"], 1)
        if isinstance(t.get("gpu_temp_avg"), (int, float)):
            temps["GPU"] = round(t["gpu_temp_avg"], 1)
    batt = batt_temp if batt_temp is not None else _slow_snapshot()["batt_temp"]
    if batt is not None:
        temps["Battery"] = batt
    return temps


def _uptime_s() -> float:
    try:
        return round(time.time() - psutil.boot_time(), 1)
    except Exception:
        return 0.0


# ────────────────────────── 采样器 ──────────────────────────

class _Sampler:
    """后台采样线程：2s 一拍，维护 delta 派生指标与环形历史。

    dt 用 time.monotonic()（时钟校时/回拨不会让速率失真），
    展示用 ts 才用 time.time()。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.history: deque = deque(maxlen=HISTORY_MAX)
        self.latest: dict | None = None
        self._prev_mono: float | None = None   # 上一拍的 monotonic 时间
        self._prev_cpus: list = []
        self._prev_net: dict = {}
        self._prev_io: tuple | None = None
        self._prev_procs: dict = {}
        self._ncpu = psutil.cpu_count() or 1
        self._ready = threading.Event()      # 首帧落库后置位，供首个请求短暂等待
        # 健康状态：年龄用 monotonic，wall-clock ts 只用于展示
        self.last_success_ts: float | None = None
        self.last_success_mono: float | None = None
        self.last_error: str | None = None          # 最近一次异常信息
        self.consecutive_errors: int = 0

    def ensure_running(self):
        """惰性启动（线程安全）：首个请求到达才起线程。"""
        _ensure_slow_thread()   # 慢指标线程也在这里启动
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="system-monitor-sampler", daemon=True)
            self._thread.start()

    def _run(self):
        # 立即拍一帧建立基准（该帧速率指标为 None）。短耗时可由下一拍补偿，
        # 但睡眠唤醒/长 stall 后丢弃过期的所有 deadline，绝不追帧 burst。
        self._tick()
        next_at = time.monotonic() + SAMPLE_INTERVAL_S
        while not self._stop.is_set():
            now = time.monotonic()
            if next_at < now - SAMPLE_INTERVAL_S:
                next_at = now + SAMPLE_INTERVAL_S
            wait = next_at - now
            if wait > 0 and self._stop.wait(wait):
                break
            self._tick()
            next_at += SAMPLE_INTERVAL_S

    def _tick(self):
        try:
            sample = self._sample()
        except Exception as e:
            log.exception("system-monitor 采样失败")
            with self._lock:
                self.last_error = f"{type(e).__name__}: {e}"
                self.consecutive_errors += 1
            return
        with self._lock:
            self.latest = sample
            self.history.append(sample)
            self.last_success_ts = time.time()
            self.last_success_mono = time.monotonic()
            self.last_error = None
            self.consecutive_errors = 0
            self._ready.set()

    def health_info(self) -> dict:
        """健康状态：快采样存活/新鲜度 + 慢探针线程与各探针错误。"""
        _ensure_slow_thread()
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            n = len(self.history)
            last_ok = self.last_success_ts
            last_mono = self.last_success_mono
            last_err = self.last_error
            consec = self.consecutive_errors
        age = (time.monotonic() - last_mono) if last_mono is not None else None
        stale = (age is None) or (age > 3 * SAMPLE_INTERVAL_S)
        slow = _slow_snapshot()
        slow_running = _slow_thread is not None and _slow_thread.is_alive()
        # 未安装 macmon / 无电池只是能力缺失；已安装探针失败、数据过老、
        # 慢线程退出才是 degraded。核心 ok 同时反映慢指标是否可信。
        degraded = (
            not slow_running
            or bool(slow["macmon_error"])
            or slow["macmon_stale"]
            or bool(slow["batt_error"])
        )
        return {
            "ok": running and not stale and not degraded,
            "sampler_running": running,
            "slow_running": slow_running,
            "degraded": degraded,
            "samples": n,
            "last_success_ts": last_ok,
            "sample_age_s": round(age, 1) if age is not None else None,
            "stale": stale,
            "last_error": last_err,
            "consecutive_errors": consec,
            "macmon_available": slow["macmon_available"],
            "macmon_ok": slow["macmon_ok"],
            "macmon_error": slow["macmon_error"],
            "macmon_age_s": slow["macmon_age_s"],
            "macmon_stale": slow["macmon_stale"],
            "battery_temp_error": slow["batt_error"],
            "battery_temp_age_s": slow["batt_age_s"],
        }

    def _sample(self) -> dict:
        mono = time.monotonic()
        now = time.time()
        cpus = _cpu_times()
        net = _read_net()
        mounts = _real_mounts()
        procs = _read_procs()
        try:
            io = psutil.disk_io_counters(perdisk=False)
            io_pair = (io.read_bytes, io.write_bytes) if io else None
        except Exception:
            io_pair = None

        is_first = self._prev_mono is None
        dt = (mono - self._prev_mono) if not is_first else None
        has_delta = dt is not None and dt > 0

        # CPU：总量 + 每核
        cpu_pct = None
        cores: list = []
        if has_delta and self._prev_cpus and cpus:
            cpu_pct = _busy_pct(cpus[0], self._prev_cpus[0])
            cores = [
                c for c in (
                    _busy_pct(cur, prev)
                    for cur, prev in zip(cpus[1:], self._prev_cpus[1:])
                ) if c is not None
            ]

        # 网络：每网卡吞吐 + 聚合总吞吐；计数器回退（网卡重连）时跳过这一拍。
        # utun* 已在 _read_net 里排除（VPN 场景避免与物理网卡重复计数）。
        net_list = []
        rx_bps_sum = tx_bps_sum = None   # 首拍为 None，不是 0.0
        if has_delta:
            rx_acc = tx_acc = 0.0
            for iface, (rx, tx) in net.items():
                prev = self._prev_net.get(iface)
                if not prev or rx < prev[0] or tx < prev[1]:
                    continue
                rx_bps = (rx - prev[0]) / dt
                tx_bps = (tx - prev[1]) / dt
                if rx_bps <= 0 and tx_bps <= 0:
                    continue    # 空闲的虚拟网卡（anpi*/en1-4/ap1/nan0…）不进榜
                net_list.append({
                    "name": iface,
                    "rx_bps": round(rx_bps, 1),
                    "tx_bps": round(tx_bps, 1),
                })
                rx_acc += rx_bps
                tx_acc += tx_bps
            net_list.sort(key=lambda n: -(n["rx_bps"] + n["tx_bps"]))
            rx_bps_sum = round(rx_acc, 1)
            tx_bps_sum = round(tx_acc, 1)

        # 磁盘 IO：整机字节差值（首拍为 None）
        io_read_bps = io_write_bps = None
        if has_delta and io_pair and self._prev_io:
            if io_pair[0] >= self._prev_io[0] and io_pair[1] >= self._prev_io[1]:
                io_read_bps = round((io_pair[0] - self._prev_io[0]) / dt, 1)
                io_write_bps = round((io_pair[1] - self._prev_io[1]) / dt, 1)

        # 进程：CPU% = cpu_times 差 / (dt * ncpu)，即"占整机全部 CPU 容量的百分比"
        # （活动监视器口径是单核 100% 满，多核可超 100%）。RSS 取当前值，不依赖 delta，
        # 所以 top_mem 在首拍也能出数。
        proc_rows = []
        if has_delta and procs:
            denom = dt * self._ncpu
            for pid, (name, total_s, rss) in procs.items():
                prev = self._prev_procs.get(pid)
                if prev is None or denom <= 0:
                    continue
                delta = total_s - prev[1]
                if delta < 0:      # 计数器复位
                    continue
                cpu_pct_p = delta / denom * 100
                if cpu_pct_p < 0.1 and rss == 0:
                    continue
                proc_rows.append({
                    "pid": pid,
                    "name": name,
                    "cpu_pct": round(cpu_pct_p, 1),
                    "rss": rss,
                })
            proc_rows.sort(key=lambda r: -r["cpu_pct"])

        # top_mem 从当前所有进程取（不依赖 prev），首拍/新进程也能上榜；
        # 已有 CPU delta 的进程补上相同口径的 CPU 值。
        cpu_by_pid = {r["pid"]: r["cpu_pct"] for r in proc_rows}
        top_mem_rows = sorted(
            ({"pid": pid, "name": name, "rss": rss, "cpu_pct": cpu_by_pid.get(pid)}
             for pid, (name, _, rss) in procs.items()),
            key=lambda r: -r["rss"],
        )[:5]

        self._prev_mono = mono
        self._prev_cpus = cpus
        self._prev_net = net
        self._prev_io = io_pair
        self._prev_procs = procs

        # 慢指标：只读内存缓存，不触发子进程（快采样循环的关键保证）
        slow = _slow_snapshot()
        macmon = slow["macmon"]
        batt_temp = slow["batt_temp"]
        batt_info = slow["batt_info"]

        return {
            "ts": round(now, 3),
            "stale_first": is_first,      # True 只表示冷启动基准帧；dt<=0 不会误标首拍
            "cpu_pct": cpu_pct,
            "cores": cores,
            "load": _loadavg(),
            "freq_mhz": _freq_mhz(macmon),
            "cpu_freqs": _cpu_freqs_from(macmon),
            "mem": _read_mem(),
            "mem_pressure": _mem_pressure_from(macmon),
            "disks": _mount_rows(mounts),
            "io_read_bps": io_read_bps,
            "io_write_bps": io_write_bps,
            "net": net_list,
            "rx_bps": rx_bps_sum,
            "tx_bps": tx_bps_sum,
            "temps": _read_temps(macmon, batt_temp),
            "gpu": _gpu_from(macmon),
            "power": _power_from(macmon),
            "battery": batt_info or {},
            "top_cpu": proc_rows[:5],
            "top_mem": top_mem_rows,
            "uptime_s": _uptime_s(),
            "capabilities": {
                "macmon": slow["macmon_available"],
                "macmon_healthy": bool(slow["macmon_ok"]) and not slow["macmon_stale"],
                "gpu": macmon is not None,
                "battery": batt_temp is not None or batt_info is not None,
            },
        }


_sampler = _Sampler()


def _static_info() -> dict:
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = ""
    return {
        "hostname": hostname,
        "kernel": platform.release(),
        "arch": platform.machine(),
        "ncpu": psutil.cpu_count() or 1,
    }


# ────────────────────────── 端点 ──────────────────────────

@router.get("/snapshot")
def snapshot():
    """全量快照 + 最近 ~6 分钟历史序列（右侧 pane）。"""
    _sampler.ensure_running()
    # 首个请求：最多等一个采样周期，避免前端拿到 latest=None 直接显示错误态
    if _sampler.latest is None:
        _sampler._ready.wait(3.0)
    with _sampler._lock:
        latest = dict(_sampler.latest) if _sampler.latest else None
        hist = list(_sampler.history)[-HISTORY_SERVE:]
    history = {
        "ts": [h["ts"] for h in hist],
        "cpu": [h["cpu_pct"] for h in hist],
        # 采样异常时 mem 可能是 {} —— 用 None 占位，保持与 ts/cpu 等长
        "mem": [h["mem"]["pct"] if h.get("mem") else None for h in hist],
        "mem_pressure": [h["mem_pressure"].get("pressure_percent") if h.get("mem_pressure") else None for h in hist],
        "gpu": [h["gpu"]["percent"] if h.get("gpu") else None for h in hist],
        "rx": [h["rx_bps"] for h in hist],
        "tx": [h["tx_bps"] for h in hist],
        "io_r": [h["io_read_bps"] for h in hist],
        "io_w": [h["io_write_bps"] for h in hist],
    }
    return {
        "ok": latest is not None,
        "host": _static_info(),
        "latest": latest,
        "history": history,
        "interval_s": SAMPLE_INTERVAL_S,
        "health": _sampler.health_info(),
    }


@router.get("/summary")
def summary():
    """chip 轻量通道：当前快照 + 仅 CPU/GPU 的最近 60 拍，不带全量历史。"""
    _sampler.ensure_running()
    if _sampler.latest is None:
        _sampler._ready.wait(3.0)
    with _sampler._lock:
        latest = dict(_sampler.latest) if _sampler.latest else None
        hist = list(_sampler.history)[-60:]
    return {
        "ok": latest is not None,
        "host": _static_info(),
        "latest": latest,
        "history": {
            "cpu": [h["cpu_pct"] for h in hist],
            "gpu": [h["gpu"]["percent"] if h.get("gpu") else None for h in hist],
        },
        "interval_s": SAMPLE_INTERVAL_S,
        "health": _sampler.health_info(),
    }


@router.get("/health")
def health():
    """真实健康检查：线程存活 + 数据新鲜度 + 最近错误。"""
    _sampler.ensure_running()
    return _sampler.health_info()


@router.get("/stats")
def stats():
    """旧版扁平结构（兼容仍在调用它的消费方）。

    注意：process.cpu_pct 是"占整机全部 CPU 容量的百分比"（归一化口径），
    与活动监视器的"单核 100% 满、多核可超 100%"不同。单位仍是 GiB（1024³），
    字段名 used_gb 是历史遗留，实际是 GiB。
    """
    _sampler.ensure_running()
    with _sampler._lock:
        s = dict(_sampler.latest) if _sampler.latest else {}
    mem = s.get("mem") or {}
    disks = s.get("disks") or []
    root = next((d for d in disks if d.get("mount") == "/"), disks[0] if disks else {})
    temps = s.get("temps") or {}
    gpu = s.get("gpu") or {}
    mem_pressure = s.get("mem_pressure") or {}
    return {
        "cpu": {
            "percent": s.get("cpu_pct"),  # 首拍为 None，不是 0.0
            "cores": psutil.cpu_count() or 1,
            "per_core": s.get("cores") or [],
        },
        "memory": {
            "used_gb": round((mem.get("used") or 0) / (1024 ** 3), 1),
            "total_gb": round((mem.get("total") or 0) / (1024 ** 3), 1),
            "percent": mem.get("pct") or 0.0,
            "pressure_percent": mem_pressure.get("pressure_percent"),
            "pressure_level": mem_pressure.get("pressure_level"),
        },
        "disk": {
            "used_gb": round((root.get("used") or 0) / (1024 ** 3), 1),
            "total_gb": round((root.get("total") or 0) / (1024 ** 3), 1),
            "percent": root.get("pct") or 0.0,
        },
        "network": {
            "up_bps": s.get("tx_bps"),   # 首拍为 None
            "down_bps": s.get("rx_bps"), # 首拍为 None
        },
        "temperature": {
            "cpu": temps.get("CPU"),
            "gpu": temps.get("GPU"),
            "battery": temps.get("Battery"),
            "available": bool(temps),
        },
        "gpu": {
            "percent": gpu.get("percent"),
            "freq_mhz": gpu.get("freq_mhz"),
        },
        "uptime_hours": round((s.get("uptime_s") or 0) / 3600, 1),
        "health": _sampler.health_info(),
    }
