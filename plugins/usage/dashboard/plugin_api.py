"""usage 插件 — 统一包 Python 后端。

由 web 服务器挂载为 /api/plugins/usage/*（见 hermes_cli/web_server.py
的 _mount_plugin_api_routes），复用现有本地服务端口，绝不新开监听。

统计逻辑移植自 ~/.hermes/desktop-plugins/token-usage/usage_rpcs_snippet.py
与 web-usage/web_usage_rpcs_snippet.py（语义保持逐位一致）：
- 活动归因（activity attribution）：跨窗口会话按「仍在会话里」的消息份额切分，
  判据是 (active=1 OR compacted=1)。压缩只把历史消息标成 active=0 并置
  compacted=1，它们仍属于本会话；只数 active=1 会让分母塌缩成压缩后的尾巴，
  把整段历史 token 挤到最近一天（2026-11-28 修复，勿回退）。
  绝不回退到 first_seen 桶分（2026-08-04 修复，勿回退）。
- 消息行按 message_uid 去重（压缩会重复插入同一 uid 的归档行），无该列时逐行统计；
  first_seen == last_seen 且无消息的「单点用量行」整行归入其所在日（与 /weekly 一致）。
- 日界：系统本地时区零点。
- input = input_tokens + cache_read_tokens + cache_write_tokens（全 prompt 含缓存）；
  reasoning 不叠加在 output 上（API 已含）。
- usage.web：role='tool' 且 (active=1 OR compacted=1)，排除 rewind/undo 行。

数据访问：只读 sqlite3 直连 state.db（mode=ro），不经过 SessionDB 连接池，
因此对核心零侵入、升级免疫；库缺失时 fail-open 返回零结构。

测试钩子：环境变量 USAGE_TEST_DB 可覆盖库路径（仅测试用）。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

log = logging.getLogger(__name__)

router = APIRouter()

WEB_TOOLS = ("web_search", "web_extract", "mcp__exa__web_fetch_exa", "mcp__exa__web_search_exa")

# 消息行读取（每行 = 一条逻辑消息）。
# 压缩会为同一个 message_uid 重复插入归档行（实测同一 uid 最多 5 行、48 个 uid 跨不同
# 时间戳），逐行计数会把同一句话算成多条「活动」，份额被扭曲。有 message_uid 列时按 uid
# 去重：保留最早时间戳（消息最初出现的时刻），任何一份仍活着即算活。
_MSG_ROWS_PLAIN = "SELECT timestamp, (active = 1 OR compacted = 1) FROM messages WHERE session_id = ?"
_MSG_ROWS_DEDUPED = (
    "SELECT ts, live FROM ("
    " SELECT MIN(timestamp) AS ts, MAX(active = 1 OR compacted = 1) AS live"
    " FROM messages WHERE session_id = ?"
    " GROUP BY COALESCE(message_uid, 'id:' || id))"
)


def _message_rows_sql(conn) -> str:
    """按库结构选消息行查询；无 message_uid 列（旧库/测试 fixture）时退回逐行统计。"""
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    except Exception:
        cols = set()
    return _MSG_ROWS_DEDUPED if "message_uid" in cols else _MSG_ROWS_PLAIN

WEB_NAME_KEY = {
    "web_search": "web_search",
    "web_extract": "web_extract",
    "mcp__exa__web_fetch_exa": "exa_fetch",
    "mcp__exa__web_search_exa": "exa_search",
}


# ────────────────────────── 基础设施 ──────────────────────────

def _local_tz():
    return datetime.now().astimezone().tzinfo


def _db_path():
    """state.db 路径：测试钩子优先，否则 $HERMES_HOME/state.db。"""
    override = os.environ.get("USAGE_TEST_DB")
    if override:
        return Path(override)
    try:
        from hermes_constants import get_hermes_home

        return get_hermes_home() / "state.db"
    except Exception:
        return Path.home() / ".hermes" / "state.db"


def _resolve_model_context_max(model: str, base_url: str = "", provider: str = "") -> int:
    """纯本地离线推算模型窗口上限（绝不发起网络请求）。

    优先级：
    1) 用户在 config.yaml / custom_providers 显式设置的 context_length；
    2) hermes 核心的 advertised_context_length（本地 endpoint@base_url 缓存、
       models.dev / OpenRouter 磁盘缓存、以及内置模型名最长子串表）；
    3) 无法识别（例如未知自定义路由别名）时返回 0。
    """
    if not model:
        return 0
    try:
        import sys
        agent_root = Path.home() / ".hermes" / "hermes-agent"
        if agent_root.is_dir() and str(agent_root) not in sys.path:
            sys.path.insert(0, str(agent_root))
        from agent.context_pin import advertised_context_length
        from agent.model_metadata import _config_override_context_length

        override_ctx = _config_override_context_length(model, base_url, provider, None)
        adv_ctx = override_ctx or advertised_context_length(model, base_url)
        return adv_ctx if isinstance(adv_ctx, int) and adv_ctx > 0 else 0
    except Exception:
        log.debug("usage _resolve_model_context_max failed for %r", model, exc_info=True)
        return 0


class _ReadOnlyConn:
    """只读连接上下文。库不存在时 yield None（调用方 fail-open）。"""

    def __enter__(self):
        path = _db_path()
        if not path.exists():
            self._conn = None
            return None
        try:
            # mode=ro: 绝不写、绝不建 WAL，纯旁观者。
            self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.OperationalError:
            log.exception("usage 插件打开 state.db 失败")
            self._conn = None
        return self._conn

    def __exit__(self, *exc):
        if self._conn is not None:
            with __import__("contextlib").suppress(Exception):
                self._conn.close()
        return False


def _window_totals(conn, start_ts):
    """[start_ts, now) 的活动归因总量。移植自 _usage_window_totals。

    份额分母 = 落在 [first_seen, last_seen] 内且 (active=1 OR compacted=1) 的消息数：
    compacted 消息仍属于本会话，漏掉它们会把历史 token 全挤到压缩后的那天。
    """
    rows = conn.execute(
        """
        SELECT s.session_id, s.model, s.first_seen, s.last_seen,
               s.input_tokens, s.output_tokens, s.cache_read_tokens,
               s.cache_write_tokens, s.api_call_count
        FROM session_model_usage s
        WHERE s.last_seen >= ?
           OR EXISTS (
               SELECT 1 FROM messages m
               WHERE m.session_id = s.session_id AND (m.active = 1 OR m.compacted = 1) AND m.timestamp >= ?
           )
        """,
        (start_ts, start_ts),
    ).fetchall()

    totals = {"input": 0.0, "output": 0.0, "sessions": 0, "api_calls": 0.0}
    per_model = {}
    session_ids = set()
    rows_sql = _message_rows_sql(conn)
    msg_cache = {}  # 同一会话的多个用量行共用一次消息读取

    for r in rows:
        sid, model = r[0], r[1]
        first_seen, last_seen = r[2], r[3]
        inp, out = r[4] or 0, r[5] or 0
        cr, cw = r[6] or 0, r[7] or 0
        calls = r[8] or 0

        if (first_seen or 0) >= start_ts:
            frac = 1.0
        else:
            n_total = 0
            n_after = 0
            try:
                msgs = msg_cache.get(sid)
                if msgs is None:
                    msgs = msg_cache[sid] = conn.execute(rows_sql, (sid,)).fetchall()
                for m in msgs:
                    if m[1] and (first_seen or 0) <= m[0] <= (last_seen or float("inf")):
                        n_total += 1
                        if m[0] >= start_ts:
                            n_after += 1
            except Exception:
                n_total = 0
            if n_total > 0:
                frac = n_after / n_total
            else:
                span = (last_seen or 0) - (first_seen or 0)
                frac = ((last_seen or 0) - start_ts) / span if span > 0 else 0.0
            frac = max(0.0, min(1.0, frac))

        if frac <= 0:
            continue
        session_ids.add(sid)

        input_tok = int(inp) + int(cr) + int(cw)
        totals["input"] += input_tok * frac
        totals["output"] += int(out) * frac
        totals["api_calls"] += int(calls) * frac

        m = per_model.setdefault(
            model,
            {"input": 0.0, "output": 0.0, "api_calls": 0.0, "cache_read": 0.0},
        )
        m["input"] += input_tok * frac
        m["output"] += int(out) * frac
        m["api_calls"] += int(calls) * frac
        m["cache_read"] += int(cr) * frac

    by_model = [
        {
            "model": name,
            "input": int(m["input"]),
            "output": int(m["output"]),
            "sessions": 1,
            "api_calls": int(m["api_calls"]),
            "cache_read": int(m["cache_read"]),
        }
        for name, m in per_model.items()
    ]
    by_model.sort(key=lambda x: x["input"] + x["output"], reverse=True)

    return {
        "input": int(totals["input"]),
        "output": int(totals["output"]),
        "sessions": len(session_ids),
        "api_calls": int(totals["api_calls"]),
        "by_model": by_model,
    }


def _daily_series(conn, days=7):
    """近 N 个本地日的逐日活动归因序列。移植自 _usage_daily_series。"""
    tz = _local_tz()
    now = datetime.now(tz)
    boundaries = []
    for i in range(days - 1, -1, -1):
        d = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        boundaries.append(d.timestamp())
    oldest = boundaries[0]

    rows = conn.execute(
        """
        SELECT s.session_id, s.model, s.first_seen, s.last_seen,
               s.input_tokens, s.output_tokens, s.cache_read_tokens,
               s.cache_write_tokens, s.api_call_count
        FROM session_model_usage s
        WHERE s.last_seen >= ?
           OR EXISTS (
               SELECT 1 FROM messages m
               WHERE m.session_id = s.session_id AND (m.active = 1 OR m.compacted = 1) AND m.timestamp >= ?
           )
        """,
        (oldest, oldest),
    ).fetchall()

    day = [{"input": 0.0, "output": 0.0, "cache_read": 0.0,
            "api_calls": 0.0, "sessions": set()} for _ in range(days)]
    rows_sql = _message_rows_sql(conn)
    msg_cache = {}  # 同一会话的多个用量行共用一次消息读取

    for r in rows:
        sid = r[0]
        first_seen, last_seen = r[2], r[3]
        inp, out = r[4] or 0, r[5] or 0
        cr, cw = r[6] or 0, r[7] or 0
        calls = r[8] or 0

        if (first_seen or 0) >= boundaries[-1]:
            day[days - 1]["input"] += int(inp) + int(cr) + int(cw)
            day[days - 1]["output"] += int(out)
            day[days - 1]["cache_read"] += int(cr)
            day[days - 1]["api_calls"] += int(calls)
            day[days - 1]["sessions"].add(sid)
            continue

        ts_list = []
        try:
            msgs = msg_cache.get(sid)
            if msgs is None:
                msgs = msg_cache[sid] = conn.execute(rows_sql, (sid,)).fetchall()
            for m in msgs:
                if m[1] and (first_seen or 0) <= m[0] <= (last_seen or float("inf")):
                    ts_list.append(m[0])
        except Exception:
            ts_list = []

        if not ts_list:
            span = (last_seen or 0) - (first_seen or 0)
            if span <= 0:
                # 单点用量行（first_seen == last_seen，且没有落在区间内的消息，例如单次
                # 子调用）：整行归入 first_seen 所在日；早于窗口则丢弃。
                # /weekly 对 first_seen >= start 的行本来就取 frac=1.0，这里补齐同一语义，
                # 否则 7 日序列之和对不上 weekly（实测差 4.4M token / 86 calls）。
                idx0 = next(
                    (i for i in range(days - 1, -1, -1) if (first_seen or 0) >= boundaries[i]),
                    None,
                )
                if idx0 is None:
                    continue
                day[idx0]["input"] += int(inp) + int(cr) + int(cw)
                day[idx0]["output"] += int(out)
                day[idx0]["cache_read"] += int(cr)
                day[idx0]["api_calls"] += int(calls)
                day[idx0]["sessions"].add(sid)
                continue
            for i in range(days):
                lo = boundaries[i]
                hi = boundaries[i + 1] if i + 1 < days else float("inf")
                overlap = max(0.0, min(last_seen or 0, hi) - max(first_seen or 0, lo))
                if overlap > 0:
                    frac = overlap / span
                    day[i]["input"] += (int(inp) + int(cr) + int(cw)) * frac
                    day[i]["output"] += int(out) * frac
                    day[i]["cache_read"] += int(cr) * frac
                    day[i]["api_calls"] += int(calls) * frac
                    day[i]["sessions"].add(sid)
            continue

        n_total = 0
        counts = [0] * days
        for ts in ts_list:
            n_total += 1
            idx = None
            for i in range(days - 1, -1, -1):
                if ts >= boundaries[i]:
                    idx = i
                    break
            if idx is not None:
                counts[idx] += 1

        if n_total <= 0:
            continue

        input_tok = int(inp) + int(cr) + int(cw)
        output_tok = int(out)
        call_n = int(calls)

        for i in range(days):
            frac = counts[i] / n_total
            if frac <= 0:
                continue
            day[i]["input"] += input_tok * frac
            day[i]["output"] += output_tok * frac
            day[i]["cache_read"] += int(cr) * frac
            day[i]["api_calls"] += call_n * frac
            day[i]["sessions"].add(sid)

    series = []
    for i in range(days):
        d = datetime.fromtimestamp(boundaries[i], tz)
        series.append({
            "date": d.strftime("%Y-%m-%d"),
            "input": int(day[i]["input"]),
            "output": int(day[i]["output"]),
            "cache_read": int(day[i]["cache_read"]),
            "sessions": len(day[i]["sessions"]),
            "api_calls": int(day[i]["api_calls"]),
        })
    return series


def _period_payload(res, now):
    """daily/weekly/monthly 共用响应形状（对齐旧 usage.* RPC 字段）。"""
    return {
        "input": res["input"],
        "output": res["output"],
        "cache_read": sum(m["cache_read"] for m in res["by_model"]),
        "sessions": res["sessions"],
        "api_calls": res["api_calls"],
        "prompt": res["input"],
        "date": now.strftime("%Y-%m-%d"),
        "by_model": res["by_model"],
    }


_EMPTY_PERIOD = {"date": "", "input": 0, "output": 0, "sessions": 0,
                 "api_calls": 0, "by_model": [], "prompt": 0, "cache_read": 0}
_EMPTY_WEB = {"today": {}, "week": {}, "month": {}, "days": [], "generated": ""}
_EMPTY_SESSION = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                  "reasoning": 0, "calls": 0, "prompt": 0, "total": 0,
                  "from_db": True, "model": "", "model_context_max": 0, "by_model": []}


# ────────────────────────── 端点 ──────────────────────────

@router.get("/daily")
def daily():
    """今日 token 用量（活动归因）。"""
    try:
        with _ReadOnlyConn() as conn:
            if conn is None:
                return dict(_EMPTY_PERIOD)
            now = datetime.now(_local_tz())
            start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            return _period_payload(_window_totals(conn, start), now)
    except Exception:
        log.exception("usage /daily failed")
        return dict(_EMPTY_PERIOD)


@router.get("/weekly")
def weekly():
    """近 7 天（含今日）token 用量。"""
    try:
        with _ReadOnlyConn() as conn:
            if conn is None:
                return dict(_EMPTY_PERIOD)
            now = datetime.now(_local_tz())
            start = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                     - timedelta(days=6)).timestamp()
            return _period_payload(_window_totals(conn, start), now)
    except Exception:
        log.exception("usage /weekly failed")
        return dict(_EMPTY_PERIOD)


@router.get("/monthly")
def monthly():
    """近 30 天（含今日）token 用量。"""
    try:
        with _ReadOnlyConn() as conn:
            if conn is None:
                return dict(_EMPTY_PERIOD)
            now = datetime.now(_local_tz())
            start = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                     - timedelta(days=29)).timestamp()
            return _period_payload(_window_totals(conn, start), now)
    except Exception:
        log.exception("usage /monthly failed")
        return dict(_EMPTY_PERIOD)


@router.get("/history")
def history(days: int = Query(7)):
    """近 N 天逐日序列（sparkline 数据源）。N∈[1,31]，越界回落 7/31。"""
    try:
        days = int(days)
        if days < 1:
            days = 7
        if days > 31:
            days = 31
        with _ReadOnlyConn() as conn:
            if conn is None:
                return {"days": []}
            return {"days": _daily_series(conn, days)}
    except Exception:
        log.exception("usage /history failed")
        return {"days": []}


@router.get("/stats")
def stats(session_id: str = Query(..., min_length=1)):
    """单会话聚合（DB 直查，GUI 重启后依然准确）。"""
    try:
        with _ReadOnlyConn() as conn:
            if conn is None:
                return dict(_EMPTY_SESSION)
            row = conn.execute(
                """
                SELECT SUM(input_tokens + cache_read_tokens + cache_write_tokens),
                       SUM(output_tokens),
                       SUM(cache_read_tokens),
                       SUM(cache_write_tokens),
                       SUM(reasoning_tokens),
                       SUM(api_call_count)
                FROM session_model_usage WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone() or (0, 0, 0, 0, 0, 0)

            by_model_rows = conn.execute(
                """
                SELECT model,
                       SUM(input_tokens + cache_read_tokens + cache_write_tokens),
                       SUM(output_tokens),
                       SUM(api_call_count)
                FROM session_model_usage
                WHERE session_id = ?
                GROUP BY model
                ORDER BY (SUM(input_tokens + cache_read_tokens + cache_write_tokens)
                          + SUM(output_tokens)) DESC
                """,
                (session_id,),
            ).fetchall() or []

            sess_row = conn.execute(
                "SELECT model, billing_base_url, model_config FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            session_model, session_base_url, model_config_raw = sess_row if sess_row else ("", "", None)
            if not session_model and by_model_rows:
                session_model = by_model_rows[0][0] or ""

            # 优先读取持久记录里真实运行过该会话的 route（`gateway_runtime`）；
            # `sessions.model` 可能是父会话/别名，而 `gateway_runtime` 是实际发往网关的 model + base_url。
            cfg = {}
            if model_config_raw:
                try:
                    import json as _json
                    parsed = _json.loads(model_config_raw)
                    if isinstance(parsed, dict):
                        cfg = parsed
                except Exception:
                    cfg = {}
            gw_rt = cfg.get("gateway_runtime") if isinstance(cfg.get("gateway_runtime"), dict) else {}
            eff_model = str(gw_rt.get("model") or session_model or "").strip()
            eff_base_url = str(gw_rt.get("base_url") or session_base_url or "").strip()

            provider_hint = str(gw_rt.get("provider") or cfg.get("provider") or "").strip()
            if provider_hint.startswith("custom:"):
                provider_hint = provider_hint.split(":", 1)[1]
            model_context_max = _resolve_model_context_max(eff_model, eff_base_url, provider_hint)

            input_total = int(row[0] or 0)
            payload = {
                "input": input_total,
                "output": int(row[1] or 0),
                "cache_read": int(row[2] or 0),
                "cache_write": int(row[3] or 0),
                "reasoning": int(row[4] or 0),
                "calls": int(row[5] or 0),
                "prompt": input_total,
                "total": input_total + int(row[1] or 0),
                "from_db": True,
                "model": eff_model,
                "model_context_max": model_context_max,
                "by_model": [
                    {"model": mr[0], "input": int(mr[1] or 0),
                     "output": int(mr[2] or 0), "api_calls": int(mr[3] or 0)}
                    for mr in by_model_rows
                ],
            }
            return payload
    except Exception:
        log.exception("usage /stats failed")
        return dict(_EMPTY_SESSION)


@router.get("/web")
def web(days: int = Query(7)):
    """web_search / web_extract 调用计数（今日/周/月 + 逐日序列）。"""
    try:
        days = max(1, min(31, int(days)))
    except Exception:
        days = 7
    scope = ("role = 'tool' AND (active = 1 OR compacted = 1) "
             "AND tool_name IN (%s)" % ",".join("?" * len(WEB_TOOLS)))
    ph = ",".join("?" * len(WEB_TOOLS))

    def fold(rows):
        d = {v: 0 for v in WEB_NAME_KEY.values()}
        for name, c in rows:
            d[WEB_NAME_KEY[name]] = int(c)
        d["total"] = d["web_search"] + d["web_extract"]
        return d

    try:
        with _ReadOnlyConn() as conn:
            if conn is None:
                return dict(_EMPTY_WEB)
            tz = _local_tz()
            now = datetime.now(tz)
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

            def window_total(start_ts):
                rows = conn.execute(
                    f"SELECT tool_name, COUNT(*) FROM messages WHERE {scope} "
                    f"AND timestamp >= ? GROUP BY tool_name",
                    (*WEB_TOOLS, start_ts),
                ).fetchall()
                return fold(rows)

            today = window_total(today_start.timestamp())
            week = window_total((today_start - timedelta(days=6)).timestamp())
            month = window_total((today_start - timedelta(days=29)).timestamp())

            series = []
            for i in range(days - 1, -1, -1):
                day_start = today_start - timedelta(days=i)
                rows = conn.execute(
                    f"SELECT tool_name, COUNT(*) FROM messages WHERE {scope} "
                    f"AND timestamp >= ? AND timestamp < ? GROUP BY tool_name",
                    (*WEB_TOOLS, day_start.timestamp(),
                     (day_start + timedelta(days=1)).timestamp()),
                ).fetchall()
                d = fold(rows)
                d["date"] = day_start.strftime("%Y-%m-%d")
                series.append(d)

            return {
                "today": today,
                "week": week,
                "month": month,
                "days": series,
                "generated": now.strftime("%Y-%m-%d %H:%M:%S"),
            }
    except Exception:
        log.exception("usage /web failed")
        return dict(_EMPTY_WEB)
