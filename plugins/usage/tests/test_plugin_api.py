"""usage 插件后端测试用例（先于实现编写 — TDD）。

被测对象: 本仓库 plugins/usage/dashboard/plugin_api.py

测试策略:
- 合成 fixture: 临时 sqlite 库，建 session_model_usage / messages / sessions 表，
  灌入受控数据，验证统计语义（活动归因、日界、缓存占比等）。
- 真实库冒烟: 对本机 ~/.hermes/state.db 只读调用各端点，验证形状与不抛错。
- FastAPI TestClient 直接打 router，与生产挂载方式一致。

覆盖的功能面（对照 token-usage plugin.js 全部数据依赖）:
  GET /stats        → usage.session   (会话 token 明细 + by_model)
  GET /daily        → usage.daily     (今日汇总)
  GET /weekly       → usage.weekly    (近7天)
  GET /monthly      → usage.monthly   (近30天)
  GET /history      → usage.history   (N天逐日序列, sparkline)
  GET /web          → usage.web       (今日/周/月 web_search/web_extract 计数)
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
API_FILE = PLUGIN_DIR / "dashboard" / "plugin_api.py"


def _load_module():
    assert API_FILE.exists(), f"plugin_api.py 不存在: {API_FILE}"
    spec = importlib.util.spec_from_file_location("usage_plugin_api_test", API_FILE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["usage_plugin_api_test"] = mod
    spec.loader.exec_module(mod)
    return mod


# ─────────────────────────── fixture 构造 ───────────────────────────

SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL DEFAULT 0,
    model TEXT,
    billing_base_url TEXT,
    model_config TEXT
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    tool_name TEXT DEFAULT '',
    timestamp REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    message_uid TEXT
);
CREATE TABLE session_model_usage (
    session_id TEXT NOT NULL,
    model TEXT NOT NULL,
    api_call_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    first_seen REAL,
    last_seen REAL,
    PRIMARY KEY (session_id, model)
);
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """带合成 state.db 的模块实例 + TestClient。"""
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()

    monkeypatch.setenv("USAGE_TEST_DB", str(db_path))
    mod = _load_module()

    # 测试钩子：实现必须支持 USAGE_TEST_DB 覆盖库路径（只读打开）。
    # 与生产一致：router 必须 include 进 FastAPI app 再测（裸 APIRouter
    # 不是完整 ASGI app，缺 fastapi_middleware_astack）。
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(mod.router)
    client = TestClient(app)
    return {"mod": mod, "db": str(db_path), "client": client}


def _make_client(mod):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(mod.router)
    return TestClient(app)


def seed(env, rows):
    """rows: list of dict(session_id, model, in_, out, cr, cw, rz, calls, first, last)"""
    conn = sqlite3.connect(env["db"])
    for r in rows:
        conn.execute(
            "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                r["session_id"], r["model"],
                r.get("calls", 0), r.get("in_", 0), r.get("out", 0),
                r.get("cr", 0), r.get("cw", 0), r.get("rz", 0),
                r.get("first"), r.get("last"),
            ),
        )
    # 每行造一条对应 session 记录，满足外键习惯（实现不应依赖它）。
    seen = set()
    for r in rows:
        if r["session_id"] not in seen:
            seen.add(r["session_id"])
            conn.execute(
                "INSERT OR IGNORE INTO sessions (id, source, started_at, model) VALUES (?, 'test', ?, ?)",
                (r["session_id"], r.get("first") or time.time(), r["model"]),
            )
    conn.commit()
    conn.close()


def add_messages(env, sid, stamps, *, role="user", active=1, tool_name="", compacted=0,
                 uid=None):
    conn = sqlite3.connect(env["db"])
    for ts in stamps:
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, timestamp, active, compacted, "
            "message_uid) VALUES (?,?,?,?,?,?,?)",
            (sid, role, tool_name, ts, active, compacted, uid),
        )
    conn.commit()
    conn.close()


def day_local(days_ago=0, hour=12):
    """本地时区 N 天前的正午时间戳。"""
    now = datetime.now().astimezone()
    d = (now - timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return d.timestamp()


def today_midnight_ts():
    now = datetime.now().astimezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


# ─────────────────────── T1 会话统计 /stats ───────────────────────

class TestSessionStats:
    def test_basic_aggregation(self, env):
        """多行同会话聚合：input=in+cr+cw，total=input+output，含 by_model。"""
        now = time.time()
        seed(env, [
            dict(session_id="s1", model="m-a", in_=100, out=50, cr=30, cw=10, calls=2,
                 first=now - 100, last=now),
            dict(session_id="s1", model="m-b", in_=200, out=70, cr=0, cw=0, calls=1,
                 first=now - 50, last=now),
        ])
        r = env["client"].get("/stats", params={"session_id": "s1"}).json()
        assert r["input"] == 100 + 30 + 10 + 200  # 340
        assert r["output"] == 120
        assert r["cache_read"] == 30
        assert r["cache_write"] == 10
        assert r["calls"] == 3
        assert r["total"] == r["input"] + r["output"]
        assert r["from_db"] is True
        models = {m["model"]: m for m in r["by_model"]}
        assert set(models) == {"m-a", "m-b"}
        assert models["m-a"]["input"] == 140

    def test_unknown_session_returns_zeroes(self, env):
        """未知会话 → 全零而非报错（前端 fail-open 显示）。"""
        r = env["client"].get("/stats", params={"session_id": "nope"}).json()
        assert r["input"] == 0 and r["output"] == 0 and r["calls"] == 0

    def test_empty_session_id_rejected(self, env):
        """空 session_id → 422（参数校验），不是 500。"""
        resp = env["client"].get("/stats", params={"session_id": ""})
        assert resp.status_code == 422

    def test_reasoning_reported_separately(self, env):
        """reasoning 单列上报，不计入 output。"""
        now = time.time()
        seed(env, [dict(session_id="s9", model="m", in_=10, out=5, rz=99,
                        calls=1, first=now, last=now)])
        r = env["client"].get("/stats", params={"session_id": "s9"}).json()
        assert r["reasoning"] == 99
        assert r["output"] == 5

    def test_model_context_max_uses_runtime_route_and_catalog(self, env):
        """gateway_runtime 中的真实模型+端点优先用于离线推算窗口上限，未知别名回落 0。"""
        now = time.time()
        seed(env, [
            dict(session_id="s_kimi", model="openrouter/google/gemini-4-hydrogen",
                 in_=10, out=5, calls=1, first=now, last=now),
            dict(session_id="s_alias", model="group/translate",
                 in_=10, out=5, calls=1, first=now, last=now),
        ])
        conn = sqlite3.connect(env["db"])
        conn.execute(
            "UPDATE sessions SET billing_base_url = ?, model_config = ? WHERE id = ?",
            (
                "http://127.0.0.1:3425/v1",
                json.dumps({"gateway_runtime": {"model": "group/kimi-k3.1-pro", "base_url": "http://127.0.0.1:3425/v1"}}),
                "s_kimi",
            ),
        )
        conn.commit()
        conn.close()

        r_kimi = env["client"].get("/stats", params={"session_id": "s_kimi"}).json()
        assert r_kimi["model"] == "group/kimi-k3.1-pro"
        assert r_kimi["model_context_max"] == 1048576

        r_alias = env["client"].get("/stats", params={"session_id": "s_alias"}).json()
        assert r_alias["model_context_max"] == 0


# ─────────────── T2 今日/周/月汇总 daily·weekly·monthly ───────────────

class TestWindows:
    def test_today_includes_started_today_excludes_old(self, env):
        """first_seen 在今日边界后的整行计入；上周的行不计入 daily。"""
        t0 = today_midnight_ts()
        seed(env, [
            dict(session_id="today", model="m", in_=500, out=50, calls=3,
                 first=t0 + 10, last=t0 + 20),
            dict(session_id="old", model="m", in_=999, out=90, calls=9,
                 first=t0 - 8 * 86400, last=t0 - 7 * 86400),
        ])
        r = env["client"].get("/daily").json()
        assert r["input"] == 500
        assert r["sessions"] == 1
        assert r["date"] == datetime.now().strftime("%Y-%m-%d")

    def test_weekly_window_is_7_days(self, env):
        """6 天前的计入 weekly，8 天前的不计入。"""
        mid6 = today_midnight_ts() - 6 * 86400 + 3600
        mid8 = today_midnight_ts() - 8 * 86400 + 3600
        seed(env, [
            dict(session_id="w6", model="m", in_=60, out=6, calls=1,
                 first=mid6, last=mid6 + 10),
            dict(session_id="w8", model="m", in_=80, out=8, calls=1,
                 first=mid8, last=mid8 + 10),
        ])
        r = env["client"].get("/weekly").json()
        assert r["input"] == 60
        assert r["sessions"] == 1

    def test_monthly_window_is_30_days(self, env):
        """29 天前的计入 monthly，31 天前的不计入。"""
        mid29 = today_midnight_ts() - 29 * 86400 + 3600
        mid31 = today_midnight_ts() - 31 * 86400 + 3600
        seed(env, [
            dict(session_id="m29", model="m", in_=290, out=29, calls=1,
                 first=mid29, last=mid29 + 10),
            dict(session_id="m31", model="m", in_=310, out=31, calls=1,
                 first=mid31, last=mid31 + 10),
        ])
        r = env["client"].get("/monthly").json()
        assert r["input"] == 290

    def test_straddler_attributed_by_active_message_share(self, env):
        """跨窗口会话按 active 消息份额归因（核心语义，2026-08-04 修复）。

        会话共 4 条 active 消息，其中 2 条在今日 → 今日 input 应为 400×2/4=200。
        """
        t0 = today_midnight_ts()
        first, last = t0 - 3 * 86400, t0 + 3600
        seed(env, [dict(session_id="strad", model="m", in_=400, out=40, calls=4,
                        first=first, last=last)])
        add_messages(env, "strad", [t0 - 2 * 86400, t0 - 86400,
                                    t0 + 1800, t0 + 2400])
        r = env["client"].get("/daily").json()
        assert abs(r["input"] - 200) <= 2  # 400 × 1/2
        assert abs(r["output"] - 20) <= 1

    def test_by_model_sorted_desc(self, env):
        """by_model 按 input+output 降序。"""
        t0 = today_midnight_ts() + 10
        seed(env, [
            dict(session_id="x", model="small", in_=10, out=1, calls=1, first=t0, last=t0),
            dict(session_id="x", model="big", in_=900, out=90, calls=5, first=t0, last=t0),
        ])
        r = env["client"].get("/daily").json()
        bm = r["by_model"]
        assert len(bm) >= 2
        sizes = [m["input"] + m["output"] for m in bm]
        assert sizes == sorted(sizes, reverse=True)

    def test_inactive_messages_not_counted(self, env):
        """active=0 的消息（rewind/undo）不参与份额归因。"""
        t0 = today_midnight_ts()
        seed(env, [dict(session_id="rw", model="m", in_=200, out=20, calls=2,
                        first=t0 - 86400, last=t0 + 3600)])
        # 只有 inactive 消息在今日 → 无 active 份额可分 → 落入时间比例回退或 0，
        # 但绝不能把整行算进今天。
        add_messages(env, "rw", [t0 + 600], active=0)
        r = env["client"].get("/daily").json()
        assert r["input"] < 200  # 未全额计入今日

    def test_compacted_history_keeps_its_share(self, env):
        """被压缩的历史消息仍占份额（2026-11-28 修复，勿回退）。

        昨日 3 条全部压缩(active=0, compacted=1)，今日 1 条 active：
        份额分母应为 4 → 今日 input=400×1/4=100；只数 active=1 会得到 400。
        """
        t0 = today_midnight_ts()
        seed(env, [dict(session_id="cmp", model="m", in_=400, out=40, calls=4,
                        first=t0 - 86400, last=t0 + 3600)])
        add_messages(env, "cmp", [t0 - 3600, t0 - 3000, t0 - 2400],
                     active=0, compacted=1)
        add_messages(env, "cmp", [t0 + 600])
        r = env["client"].get("/daily").json()
        assert abs(r["input"] - 100) <= 2
        assert abs(r["output"] - 10) <= 1
        assert abs(r["api_calls"] - 1) <= 1

    def test_duplicate_message_uid_counted_once(self, env):
        """同一 message_uid 被压缩重复插入多行时只算一条逻辑消息（2026-11-28 补）。

        真实库里压缩会给同一 uid 插最多 5 行（含跨不同时间戳的 48 个 uid），
        逐行计数等于把同一句话算成多次「活动」，份额被扭曲。
        """
        t0 = today_midnight_ts()
        seed(env, [dict(session_id="dup", model="m", in_=400, out=40, calls=4,
                        first=t0 - 86400, last=t0 + 3600)])
        # 昨日 1 条（被压缩，重复归档 3 行，同 uid）+ 今日 1 条 active
        add_messages(env, "dup", [t0 - 3600] * 3, active=0, compacted=1, uid="u1")
        add_messages(env, "dup", [t0 + 600], uid="u2")
        r = env["client"].get("/daily").json()
        assert abs(r["input"] - 200) <= 2  # 2 条逻辑消息 → 今日 1/2
        assert abs(r["api_calls"] - 2) <= 1


# ─────────────────── T3 逐日序列 /history ───────────────────

class TestHistory:
    def test_shape_and_order(self, env):
        """返回 days 数组，长度=requested，旧→新，日期为本地 YYYY-MM-DD。"""
        r = env["client"].get("/history", params={"days": 7}).json()
        days = r["days"]
        assert len(days) == 7
        dates = [d["date"] for d in days]
        assert dates == sorted(dates)
        today = datetime.now().strftime("%Y-%m-%d")
        assert dates[-1] == today
        for d in days:
            assert set(d) >= {"date", "input", "output", "cache_read", "sessions", "api_calls"}

    def test_days_clamped(self, env):
        """days<1 回落 7；days>31 封顶 31（防滥用）。"""
        assert len(env["client"].get("/history", params={"days": 0}).json()["days"]) == 7
        assert len(env["client"].get("/history", params={"days": 365}).json()["days"]) == 31

    def test_row_started_today_lands_whole_in_today(self, env):
        """first_seen≥今日边界的行整体落入今日桶（不按消息稀释）。"""
        t0 = today_midnight_ts()
        seed(env, [dict(session_id="fresh", model="m", in_=77, out=7, calls=1,
                        first=t0 + 5, last=t0 + 300)])
        add_messages(env, "fresh", [t0 + 10, t0 + 20])
        days = env["client"].get("/history", params={"days": 7}).json()["days"]
        assert days[-1]["input"] == 77
        assert sum(d["input"] for d in days[:-1]) == 0

    def test_history_splits_compacted_history(self, env):
        """逐日序列同样按 (active OR compacted) 份额切分（2026-11-28 修复）。

        回归场景：长会话被压缩后，只数 active=1 会把该会话全部 token
        一次性算到压缩发生的那天（今天），昨天显示为 0。
        """
        t0 = today_midnight_ts()
        seed(env, [dict(session_id="cmp3", model="m", in_=400, out=40, calls=4,
                        first=t0 - 86400, last=t0 + 3600)])
        add_messages(env, "cmp3", [t0 - 3600, t0 - 3000, t0 - 2400],
                     active=0, compacted=1)
        add_messages(env, "cmp3", [t0 + 600])
        days = env["client"].get("/history", params={"days": 3}).json()["days"]
        by = {d["date"]: d for d in days}
        now = datetime.now().astimezone()
        today = now.strftime("%Y-%m-%d")
        yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        assert abs(by[yday]["input"] - 300) <= 2
        assert abs(by[today]["input"] - 100) <= 2

    def test_point_row_without_messages_lands_in_its_day(self, env):
        """first_seen==last_seen 且无对应消息的行，整行落在它所属那天（2026-11-28 补）。

        以前这种行在 /history 里被 `span <= 0: continue` 直接丢掉，导致 7 日序列之和
        小于 /weekly（真实库实测差 4.4M token / 86 calls）。
        """
        t0 = today_midnight_ts()
        ts = t0 - 2 * 86400 + 3600
        seed(env, [dict(session_id="pt", model="m", in_=123, out=7, calls=1,
                        first=ts, last=ts)])
        days = env["client"].get("/history", params={"days": 7}).json()["days"]
        by = {d["date"]: d for d in days}
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        assert by[day]["input"] == 123
        assert by[day]["api_calls"] == 1
        week = env["client"].get("/weekly").json()
        assert abs(sum(d["input"] for d in days) - week["input"]) <= 4

    def test_series_sum_matches_weekly(self, env):
        """不变量：7 日序列之和 ≈ weekly 总量（同一归因算法的自洽性）。"""
        t0 = today_midnight_ts()
        seed(env, [
            dict(session_id="a", model="m", in_=300, out=30, calls=3,
                 first=t0 - 2 * 86400, last=t0 + 60),
            dict(session_id="b", model="m", in_=700, out=70, calls=7,
                 first=t0 - 5 * 86400, last=t0 - 4 * 86400),
        ])
        add_messages(env, "a", [t0 - 2 * 86400 + 60, t0 + 30])  # 一半在今日
        hist = env["client"].get("/history", params={"days": 7}).json()["days"]
        week = env["client"].get("/weekly").json()
        # 序列总和应等于窗口总量（允许 int 取整 ±几 token）
        assert abs(sum(d["input"] for d in hist) - week["input"]) <= 4
        assert abs(sum(d["output"] for d in hist) - week["output"]) <= 4


# ─────────────────── T4 Web 工具计数 /web ───────────────────

class TestWebUsage:
    def test_today_counts_by_tool(self, env):
        t0 = today_midnight_ts()
        add_messages(env, "s", [], )  # 空占位，直接插 tool 行
        conn = sqlite3.connect(env["db"])
        for i, tn in enumerate(["web_search", "web_extract", "web_search",
                                "mcp__exa__web_search_exa"]):
            conn.execute(
                "INSERT INTO messages (session_id, role, tool_name, timestamp, active, compacted)"
                " VALUES ('w', 'tool', ?, ?, 1, 0)", (tn, t0 + 60 * i))
        conn.commit(); conn.close()
        r = env["client"].get("/web").json()
        assert r["today"]["web_search"] == 2
        assert r["today"]["web_extract"] == 1
        assert r["today"]["exa_search"] == 1
        assert r["today"]["total"] == 3  # web_search+web_extract

    def test_compacted_rows_count_archived_dont(self, env):
        """compacted=1 计数（调用确实发生过）；active=0 且 compacted=0 不计。"""
        t0 = today_midnight_ts()
        conn = sqlite3.connect(env["db"])
        for act, comp, expect_key in [(1, 0, "counted"), (0, 1, "counted"), (0, 0, "dropped")]:
            conn.execute(
                "INSERT INTO messages (session_id, role, tool_name, timestamp, active, compacted)"
                " VALUES ('w', 'tool', 'web_search', ?, ?, ?)",
                (t0 + 120, act, comp))
        conn.commit(); conn.close()
        r = env["client"].get("/web").json()
        assert r["today"]["web_search"] == 2

    def test_windows_split(self, env):
        """today 只含今日；week 含 6 天前；month 含 29 天前；8/31 天前排除。"""
        t0 = today_midnight_ts()
        conn = sqlite3.connect(env["db"])
        for ts in (t0 + 30, t0 - 6 * 86400 + 60, t0 - 29 * 86400 + 60,
                   t0 - 8 * 86400 + 60, t0 - 32 * 86400 + 60):
            conn.execute(
                "INSERT INTO messages (session_id, role, tool_name, timestamp, active, compacted)"
                " VALUES ('w', 'tool', 'web_search', ?, 1, 0)", (ts,))
        conn.commit(); conn.close()
        r = env["client"].get("/web").json()
        assert r["today"]["web_search"] == 1
        assert r["week"]["web_search"] == 2      # 今日 + 6天前
        assert r["month"]["web_search"] == 4     # + 29天前 + 8天前(仍在30天内)
        assert len(r["days"]) == 7
        assert r["days"][-1]["web_search"] == 1

    def test_missing_db_fail_open(self, env, monkeypatch):
        """库文件不存在 → 返回零结构而不是 500（fail-open 契约）。"""
        monkeypatch.setenv("USAGE_TEST_DB", "/nonexistent/dir/x.db")
        mod = _load_module()
        c = _make_client(mod)
        r = c.get("/web").json()
        assert r["today"] == {} or r["today"].get("web_search", 0) == 0


# ─────────────────── T5 健壮性 / 契约 ───────────────────

class TestContract:
    def test_all_endpoints_survive_empty_db(self, env):
        """全新空库：所有端点都返回可用结构（不抛错、不 500）。"""
        c = env["client"]
        for path in ("/daily", "/weekly", "/monthly"):
            r = c.get(path).json()
            assert r["input"] == 0 and "by_model" in r
        assert c.get("/history").json()["days"]
        assert c.get("/web").json()["days"] is not None
        assert c.get("/stats", params={"session_id": "ghost"}).json()["total"] == 0

    def test_corrupt_rows_tolerated(self, env):
        """NULL 时间戳/负数 token 不炸（fail-open）。"""
        seed(env, [dict(session_id="null-ts", model="m", in_=5, out=5,
                        calls=1, first=None, last=None)])
        r = env["client"].get("/daily").json()
        assert isinstance(r["input"], int)

    def test_router_has_no_side_effect_ports(self, env):
        """契约：插件绝不监听端口 —— router 是纯挂载式 APIRouter。"""
        import fastapi
        assert isinstance(env["mod"].router, fastapi.APIRouter)


# ───────────── T6 真实 state.db 冒烟（只读、形状断言） ─────────────

class TestRealDBSmoke:
    @pytest.fixture(scope="class")
    def real_client(self):
        if not (Path.home() / ".hermes" / "state.db").exists():
            pytest.skip("本机无 state.db")
        os.environ.pop("USAGE_TEST_DB", None)
        mod = _load_module()
        c = _make_client(mod)
        return c

    def test_real_daily_shape(self, real_client):
        r = real_client.get("/daily").json()
        assert r["date"] == datetime.now().strftime("%Y-%m-%d")
        assert isinstance(r["input"], int)
        assert isinstance(r["by_model"], list)

    def test_real_history_7d(self, real_client):
        days = real_client.get("/history", params={"days": 7}).json()["days"]
        assert len(days) == 7
        total_in = sum(d["input"] for d in days)
        assert total_in > 0, "真实库 7 天内应有用量"

    def test_real_web(self, real_client):
        r = real_client.get("/web").json()
        assert {"today", "week", "month", "days"} <= set(r)

    def test_real_session_stats(self, real_client):
        import sqlite3 as s3
        db = s3.connect(Path.home() / ".hermes" / "state.db")
        row = db.execute(
            "SELECT session_id FROM session_model_usage ORDER BY last_seen DESC LIMIT 1"
        ).fetchone()
        db.close()
        assert row
        r = real_client.get("/stats", params={"session_id": row[0]}).json()
        assert r["from_db"] is True
