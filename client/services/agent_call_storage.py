"""Agent 调用明细存储（spec 92 持久化）

**为什么要落库**：`metrics_window` 原先是进程内 `deque`，Flask 一重启，看板的
5m/1h/24h/7d 全部归零 —— 「累计口径」名不副实。指标改为写 MySQL 后，窗口跨重启
仍成立，`window=all` 才真的是「全部历史」。

**三条口径纪律**（与 spec 92 采集契约一致）：

1. 一次 LLM 调用一行，`call_key` 用 `response_id` 合并 `meta`（token）/
   `completed`（耗时）/ `failed`（成败）三条事件；缺失 `response_id` 时生成
   `local-<uuid>`，**不拿空串当键**（会互相覆盖）。
2. **成本在 token 到达时按当时单价算好并冻结在行里**。之后调价只影响新调用，
   不回写历史 —— 否则跨月对比的分母会跟着价格漂移。
3. **usage 缺失 ≠ 0**：网关没给 usage 时 `input_tokens`/`output_tokens` 保持
   NULL、`usage_missing=1`，绝不写 0 冒充实测值。

**容错**：观测写入失败保留警告，查询失败显式上报，不能等同于真实空表。
"""
from __future__ import annotations

import logging
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from pymysql.err import IntegrityError

logger = logging.getLogger(__name__)

dashboard_since: ContextVar[datetime | None] = ContextVar("dashboard_since", default=None)


class MetricReadError(RuntimeError):
    """明细查询失败，调用端应显示读取失败而非无样本。"""


@dataclass
class DashboardRead:
    """同一请求共享截止时刻，仅在需要多次聚合时暂存查询结果。"""

    results: dict[tuple[str, tuple[Any, ...]], list[dict[str, Any]]] | None = None
    now: float = field(default_factory=time.time)


dashboard_read: ContextVar[DashboardRead | None] = ContextVar("dashboard_read", default=None)


def query_time() -> float:
    """看板以请求开始时刻为准，独立查询读取当前时钟。"""
    scope = dashboard_read.get()
    return scope.now if scope is not None else time.time()


def _db() -> Any:
    from client.services.local_db import get_db

    return get_db("live")


def _dt(at: float | None) -> datetime:
    """epoch / None → 秒级 DATETIME（MySQL 的 DATETIME 没有小数位，先截断避免四舍五入漂移）"""
    value = at if at is not None else datetime.now().timestamp()
    return datetime.fromtimestamp(value).replace(microsecond=0)


def read_dashboard_since() -> datetime | None:
    """读取持久化的看板统计起点；没有清除过时返回空。"""
    rows = _db().execute("SELECT since_at FROM agent_dashboard_state WHERE id = 1")
    return rows[0]["since_at"] if rows else None


def reset_dashboard() -> datetime:
    """从下一整秒开始统计，保留原始数据，且并发清除不会让起点倒退。"""
    since = _dt(None) + timedelta(seconds=1)
    _db().execute_update(
        "INSERT INTO agent_dashboard_state (id, since_at) VALUES (1, %s)"
        " ON DUPLICATE KEY UPDATE since_at = GREATEST(since_at, %s)", (since, since),
    )
    saved = read_dashboard_since()
    if saved is None:
        raise RuntimeError("看板统计起点未保存")
    return saved


def _generated_key() -> str:
    return f"local-{uuid.uuid4().hex}"


# ── 写入 ──

def record_llm_call(
    *,
    call_key: str,
    model: str,
    trace_id: str = "",
    session_id: str = "",
    duration_ms: float | None = None,
    ttft_ms: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    usage_missing: bool = False,
    success: bool = True,
    at: float | None = None,
) -> None:
    """写入 / 合并一次 LLM 调用（按 `call_key` upsert）

    只有 token 齐全时才计算成本并冻结；只有耗时事件到达时才补 `duration_ms`。
    两条事件谁先到都可以，后到的补空字段，已有的值不被 NULL 覆盖。
    """
    key = (call_key or "").strip() or _generated_key()
    model_name = (model or "").strip() or "unknown"
    called_at = _dt(at)

    period = currency = ""
    pricing_status = "pending"
    input_cost = output_cost = total_cost = None
    if input_tokens is not None and output_tokens is not None:
        try:
            from client.services.llm_cost import estimate_cost_detail

            detail = estimate_cost_detail(
                model_name, input_tokens, output_tokens,
                cached_tokens or 0, at=at,
            )
            period = str(detail.get("period") or "")
            currency = str(detail.get("currency") or "")
            pricing_status = str(detail.get("status") or "pending")
            input_cost = detail.get("input_cost")
            output_cost = detail.get("output_cost")
            total_cost = detail.get("total_cost")
        except Exception as e:  # noqa: BLE001 — 计价失败按 pending 落库，不影响采集
            logger.warning("[AGENT_STORAGE] 成本计算失败，按 pending 记录: %s", e)

    sql = """
    INSERT INTO agent_llm_call
        (call_key, trace_id, session_id, model, duration_ms, ttft_ms,
         input_tokens, output_tokens, cached_tokens, reasoning_tokens,
         usage_missing, success, period, currency, pricing_status,
         input_cost, output_cost, total_cost, called_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        trace_id = IF(VALUES(trace_id) = '', trace_id, VALUES(trace_id)),
        session_id = IF(VALUES(session_id) = '', session_id, VALUES(session_id)),
        model = IF(VALUES(model) = '' OR VALUES(model) = 'unknown', model, VALUES(model)),
        duration_ms = COALESCE(VALUES(duration_ms), duration_ms),
        ttft_ms = COALESCE(VALUES(ttft_ms), ttft_ms),
        input_tokens = COALESCE(VALUES(input_tokens), input_tokens),
        output_tokens = COALESCE(VALUES(output_tokens), output_tokens),
        cached_tokens = COALESCE(VALUES(cached_tokens), cached_tokens),
        reasoning_tokens = COALESCE(VALUES(reasoning_tokens), reasoning_tokens),
        usage_missing = IF(VALUES(usage_missing) = 1, 1, usage_missing),
        success = VALUES(success),
        period = IF(VALUES(period) = '', period, VALUES(period)),
        currency = IF(VALUES(currency) = '', currency, VALUES(currency)),
        pricing_status = IF(VALUES(pricing_status) = 'pending', pricing_status,
                            VALUES(pricing_status)),
        input_cost = COALESCE(VALUES(input_cost), input_cost),
        output_cost = COALESCE(VALUES(output_cost), output_cost),
        total_cost = COALESCE(VALUES(total_cost), total_cost)
    """
    params = (
        key, trace_id or "", session_id or "", model_name,
        duration_ms, ttft_ms, input_tokens, output_tokens,
        cached_tokens, reasoning_tokens, 1 if usage_missing else 0,
        1 if success else 0, period, currency, pricing_status,
        input_cost, output_cost, total_cost, called_at,
    )
    try:
        _db().execute_update(sql, params)
    except Exception as e:  # noqa: BLE001 — 观测写入失败不得影响对话
        logger.warning("[AGENT_STORAGE] 写入 LLM 调用失败: %s", e)


def record_tool_call(
    *,
    tool_name: str,
    trace_id: str = "",
    session_id: str = "",
    duration_ms: float | None = None,
    success: bool = True,
    at: float | None = None,
    result_text: str = "",
    evidence_span_id: str | None = None,
) -> bool | None:
    """保存工具明细，按已确认的执行节点去重。

    result_text 是旧评测读取的脱敏截断摘要，原始正文从执行证据读取。
    返回是否插入新行，写入错误返回空值。
    """
    name = (tool_name or "").strip() or "unknown"
    sql = """
    INSERT INTO agent_tool_call
        (trace_id, session_id, tool_name, duration_ms, success, called_at,
         result_text, evidence_span_id)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """
    try:
        _db().execute_update(
            sql,
            (trace_id or "", session_id or "", name, duration_ms,
             1 if success else 0, _dt(at), result_text or "", evidence_span_id),
        )
        return True
    except Exception as e:  # noqa: BLE001
        if evidence_span_id is not None and isinstance(e, IntegrityError) and e.args[0] == 1062:
            return False
        logger.warning("[AGENT_STORAGE] 写入工具调用失败: %s", e)
        return None


def record_conversation(
    *,
    trace_id: str,
    session_id: str = "",
    duration_ms: int = 0,
    llm_calls: int = 0,
    tool_calls: int = 0,
    outcome: str = "",
    final_chars: int = 0,
    at: float | None = None,
) -> None:
    if not (trace_id or "").strip():
        return
    sql = """
    INSERT INTO agent_conversation
        (trace_id, session_id, duration_ms, llm_calls, tool_calls,
         outcome, final_chars, started_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        session_id = IF(VALUES(session_id) = '', session_id, VALUES(session_id)),
        duration_ms = VALUES(duration_ms),
        llm_calls = VALUES(llm_calls),
        tool_calls = VALUES(tool_calls),
        outcome = VALUES(outcome),
        final_chars = VALUES(final_chars)
    """
    try:
        _db().execute_update(
            sql,
            (trace_id.strip(), session_id or "", int(duration_ms), int(llm_calls),
             int(tool_calls), outcome or "", int(final_chars), _dt(at)),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[AGENT_STORAGE] 写入对话指标失败: %s", e)


# ── 查询 ──

def _read(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    """按完整 SQL 和参数复用同请求内的只读结果。失败不产生样本。"""
    scope = dashboard_read.get()
    results = scope.results if scope is not None else None
    key = (sql, params)
    if results is not None and key in results:
        return results[key]
    try:
        rows = _db().execute(sql, params)
    except Exception as exc:
        raise MetricReadError("读取指标明细失败") from exc
    if results is not None:
        results[key] = rows
    return rows


def _window_clause(column: str, seconds: int, offset: int = 0,
                   now: float | None = None) -> tuple[str, tuple]:
    """时间窗口条件；`offset` 表示整体往前推多少秒（用于取「上一同长窗口」）"""
    since = dashboard_since.get()
    if seconds <= 0:
        return (f" AND {column} >= %s", (since,)) if since is not None else ("", ())
    current = now if now is not None else query_time()
    # DATETIME 按整秒保存。包含本秒、排除下一秒，相邻等长窗口恰好首尾衔接。
    end = _dt(current - max(0, int(offset))) + timedelta(seconds=1)
    start = end - timedelta(seconds=seconds)
    if since is not None:
        start = max(start, since)
    return f" AND {column} >= %s AND {column} < %s", (start, end)


def fetch_llm_calls(seconds: int = 0, *, model: str | None = None,
                    trace_id: str | None = None, offset: int = 0,
                    now: float | None = None) -> list[dict[str, Any]]:
    """取窗口内的 LLM 调用明细；`offset` 用于取上一同长窗口"""
    where, params = _window_clause("called_at", seconds, offset, now)
    if model is not None:
        where += " AND model = %s"
        params += (model,)
    if trace_id is not None:
        where += " AND trace_id = %s"
        params += (trace_id,)
    sql = (
        "SELECT id, call_key, trace_id, session_id, model, duration_ms, ttft_ms,"
        " input_tokens, output_tokens, cached_tokens, reasoning_tokens,"
        " usage_missing, success, period, currency, pricing_status,"
        " input_cost, output_cost, total_cost, called_at"
        " FROM agent_llm_call WHERE 1=1" + where + " ORDER BY called_at, id"
    )
    return _read(sql, params)


def fetch_tool_calls(seconds: int = 0, *, tool_name: str | None = None,
                     offset: int = 0,
                     now: float | None = None) -> list[dict[str, Any]]:
    where, params = _window_clause("called_at", seconds, offset, now)
    if tool_name is not None:
        where += " AND tool_name = %s"
        params += (tool_name,)
    sql = (
        "SELECT id, trace_id, session_id, tool_name, duration_ms, success, called_at"
        " FROM agent_tool_call WHERE 1=1" + where + " ORDER BY called_at, id"
    )
    return _read(sql, params)


def fetch_tool_calls_by_trace(trace_id: str) -> list[dict[str, Any]]:
    """按 trace 取工具调用（含返回正文），供评测还原完整轨迹

    空 `trace_id` 直接返回空列表——不带上条件会把全表捞出来。
    """
    key = (trace_id or "").strip()
    if not key:
        return []
    sql = (
        "SELECT tool_name, duration_ms, success, result_text, called_at"
        " FROM agent_tool_call WHERE trace_id = %s ORDER BY called_at, id"
    )
    return _read(sql, (key,))


def fetch_conversations(seconds: int = 0, *, limit: int = 0, offset: int = 0,
                        now: float | None = None) -> list[dict[str, Any]]:
    where, params = _window_clause("started_at", seconds, offset, now)
    order = " ORDER BY started_at, id"
    if limit and limit > 0:
        order = " ORDER BY started_at DESC, id DESC LIMIT %s"
        params += (int(limit),)
    sql = (
        "SELECT id, trace_id, session_id, duration_ms, llm_calls, tool_calls,"
        " outcome, final_chars, started_at"
        " FROM agent_conversation WHERE 1=1" + where + order
    )
    rows = _read(sql, params)
    return rows[::-1] if limit and limit > 0 else rows


def earliest_ts(table: str) -> Optional[float]:
    """表内最早一条记录的时间；空表返回 None（`since` 不编造）"""
    if table not in ("agent_llm_call", "agent_tool_call", "agent_conversation"):
        raise ValueError(f"未知表名: {table}")
    column = "started_at" if table == "agent_conversation" else "called_at"
    where, params = _window_clause(column, 0)
    rows = _read(f"SELECT MIN({column}) AS earliest FROM {table} WHERE 1=1" + where, params)
    value = rows[0].get("earliest") if rows else None
    if isinstance(value, datetime):
        return value.timestamp()
    return None


__all__ = [
    "record_llm_call",
    "record_tool_call",
    "record_conversation",
    "fetch_llm_calls",
    "fetch_tool_calls",
    "fetch_tool_calls_by_trace",
    "fetch_conversations",
    "earliest_ts",
]
