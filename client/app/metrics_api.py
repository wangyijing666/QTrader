"""指标查询 API（spec 92 一期 + 二期）

补齐「采集侧已有、查询侧缺失」的那一层：`/metrics` 只吐 Prometheus 原始文本，
本模块提供**可被前端直接消费**的 JSON 端点：

    GET /api/local/metrics/quantiles?metric=agent|llm|tool&window=all|5m|1h|24h|7d
    GET /api/local/metrics/tokens?window=...
    GET /api/local/metrics/timeseries?metric=requests|p95_llm|tokens&window=1h
    GET /api/local/metrics/quality?window=...
    GET /api/local/metrics/conversations?window=...&limit=50
    GET /api/local/metrics/trace/<trace_id>
    GET /api/local/metrics/trace/<trace_id>/review
    GET /api/local/metrics/overview?window=...
    POST /api/local/metrics/reset

**窗口语义**：
- `all` = MySQL 明细累计，清除后仅统计起点以来的记录；
- `5m|1h|24h|7d` = 滚动窗口与统计起点的交集；
- 非法窗口一律 400，**禁止静默降级**，否则前端会把累计数当窗口数展示。
"""
from __future__ import annotations

import logging

from flask import Blueprint, Response, g, jsonify, request

from client.services import agent_call_storage as storage

logger = logging.getLogger(__name__)

metrics_bp = Blueprint("metrics", __name__)

_METRIC_MSG = "metric 必须是 agent|llm|tool"
_WINDOW_MSG = "window 仅支持 all|5m|1h|24h|7d；滑动窗口见 spec 92 二期"

#: 趋势图允许的指标（前端三个 tab 的底层键）
_TREND_METRICS = frozenset({
    "requests", "llm_calls", "tool_calls", "tool_failures", "tokens",
    "p95_agent", "p95_llm", "p95_tool",
})
_DASHBOARD_VIEWS = frozenset({
    "get_quantiles", "get_tokens", "get_timeseries", "get_ttft", "get_quality",
    "get_conversations", "get_alerts", "get_attribution", "get_overview",
    "get_eval", "get_eval_history",
})


@metrics_bp.before_request
def apply_dashboard_scope() -> tuple[Response, int] | None:
    """同一个看板请求共享统计起点，独立 Trace 查询保留完整明细。"""
    view = (request.endpoint or "").rsplit(".", 1)[-1]
    if view not in _DASHBOARD_VIEWS:
        return None
    try:
        g.dashboard_scope_token = storage.dashboard_since.set(storage.read_dashboard_since())
    except Exception:
        logger.exception("[METRICS_API] 读取看板统计起点失败")
        return _error("读取看板统计起点失败", code=500)
    reuse = view == "get_overview" or (view == "get_timeseries" and request.args.get("metric") == "tokens")
    g.dashboard_read_token = storage.dashboard_read.set(storage.DashboardRead(results={} if reuse else None))
    return None


@metrics_bp.teardown_request
def release_dashboard_scope(_exc: BaseException | None) -> None:
    read_token = g.pop("dashboard_read_token", None)
    if read_token is not None:
        storage.dashboard_read.reset(read_token)
    token = g.pop("dashboard_scope_token", None)
    if token is not None:
        storage.dashboard_since.reset(token)


@metrics_bp.post("/reset")
def reset_dashboard() -> Response | tuple[Response, int]:
    """清除看板显示范围，不删除运行指标、聊天或评测归档。"""
    try:
        since = storage.reset_dashboard()
    except Exception:
        logger.exception("[METRICS_API] 清除看板数据失败")
        return _error("清除看板数据失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": {"dashboard_since": since.isoformat(sep=" ")}})


def _error(msg: str, code: int = 400) -> tuple[Response, int]:
    """统一错误体（spec 92 §2.4 写死形状）。"""
    return jsonify({"code": code, "ok": False, "msg": msg, "data": None}), code


@metrics_bp.errorhandler(storage.MetricReadError)
def metric_read_error(exc: storage.MetricReadError) -> tuple[Response, int]:
    """未分区处理的明细读取故障也遵守统一的 JSON 错误契约。"""
    logger.warning("[METRICS_API] 明细读取失败: %s", type(exc.__cause__).__name__)
    return _error("指标明细读取失败，请稍后重试。", code=500)


def _window() -> str | None:
    """读取并校验 window；非法返回 None（调用方回 400）"""
    from client.infra.metrics_window import WINDOWS

    window = request.args.get("window", "all", type=str)
    return window if window in WINDOWS else None


def _window_error():
    return _error(_WINDOW_MSG)


def _tokens_payload(window: str) -> dict:
    from client.services.llm_cost import (
        build_cost_report,
        build_cost_report_from_window,
    )

    # 窗口口径一律逐次计价（峰谷 + 缓存命中拆分）；`all` 优先用窗口样本，
    # 进程刚启动还没有样本时回退 Prometheus 累计（标 approximate）。
    report = build_cost_report_from_window(window)
    if window == "all" and not report.get("models") and storage.dashboard_since.get() is None:
        return build_cost_report()
    return report


@metrics_bp.get("/quantiles")
def get_quantiles():
    """延迟分位（P50/P90/P95/P99）+ 样本可信度标注。"""
    from client.infra.quantile import SUPPORTED_METRICS, quantiles

    metric = request.args.get("metric", "agent", type=str)
    window = _window()
    if metric not in SUPPORTED_METRICS:
        return _error(_METRIC_MSG)
    if window is None:
        return _window_error()

    try:
        payload = quantiles(metric, window=window)
    except ValueError as e:
        return _error(str(e))
    except Exception as e:  # noqa: BLE001 — 看板查询失败不得 500 拖垮页面
        logger.warning("[METRICS_API] 分位查询失败(%s): %s", metric, e)
        return _error("分位查询失败", code=500)

    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/tokens")
def get_tokens():
    """Token 用量与估算成本（按模型汇总）"""
    window = _window()
    if window is None:
        return _window_error()

    try:
        payload = _tokens_payload(window)
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] 成本查询失败: %s", e)
        return _error("成本查询失败", code=500)

    payload["window"] = window
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/timeseries")
def get_timeseries():
    """按时间桶的趋势数据；空桶补 0，保证折线连续"""
    from client.infra.metrics_window import BUCKET_SECONDS, store

    metric = request.args.get("metric", "requests", type=str)
    window = _window()
    if metric not in _TREND_METRICS:
        return _error(f"metric 必须是 {'|'.join(sorted(_TREND_METRICS))}")
    if window is None:
        return _window_error()

    bucket = request.args.get("bucket", type=int)
    try:
        if metric == "tokens":
            rows_in = store.timeseries("token_input", window, bucket)
            rows_out = store.timeseries("token_output", window, bucket)
            by_ts = {row["ts"]: dict(row) for row in rows_in}
            for row in rows_out:
                slot = by_ts.setdefault(row["ts"], {
                    "ts": row["ts"], "ts_iso": row["ts_iso"],
                    "count": 0, "sum": 0.0, "p95": None,
                })
                slot["count"] += row["count"]
                slot["sum"] += row["sum"]
            points = [by_ts[key] for key in sorted(by_ts)]
        elif metric.startswith("p95_"):
            points = store.timeseries(metric[4:], window, bucket)
        else:
            # 前端「请求数」对应窗口里的 llm_calls（窗口存储没有名为 requests 的指标）
            series_key = {"requests": "llm_calls"}.get(metric, metric)
            points = store.timeseries(series_key, window, bucket)
    except ValueError as e:
        return _error(str(e))
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] 趋势查询失败(%s): %s", metric, e)
        return _error("趋势查询失败", code=500)

    return jsonify({
        "code": 200,
        "ok": True,
        "data": {
            "metric": metric,
            "window": window,
            "bucket_seconds": bucket or BUCKET_SECONDS.get(window),
            "points": points,
        },
    })


@metrics_bp.get("/ttft")
def get_ttft():
    """首 token 延迟（TTFT）：首个 delta 与请求发出的间隔"""
    from client.infra.metrics_window import store

    window = _window()
    if window is None:
        return _window_error()
    payload = store.query("ttft", window, group_by="model")
    payload["metric_name"] = "qtrader_llm_ttft_seconds"
    payload["unit"] = "seconds"
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/quality")
def get_quality():
    """质量代理：工具失败率、零工具直答率、平均轮次、usage_missing"""
    from client.infra.metrics_window import store

    window = _window()
    if window is None:
        return _window_error()
    return jsonify({"code": 200, "ok": True, "data": store.quality(window)})


@metrics_bp.get("/conversations")
def get_conversations():
    """最近对话列表（瀑布图入口）"""
    from client.infra.metrics_window import store

    window = _window()
    if window is None:
        return _window_error()
    limit = request.args.get("limit", 50, type=int)
    limit = max(1, min(200, limit))
    return jsonify({
        "code": 200,
        "ok": True,
        "data": {
            "window": window,
            "conversations": store.conversations(window, limit=limit),
        },
    })


@metrics_bp.get("/trace/<trace_id>")
def get_trace(trace_id: str):
    """按 trace_id 回放事件序列（瀑布图）"""
    from client.infra.agent_observability import load_trace

    try:
        payload = load_trace(trace_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] trace 查询失败(%s): %s", trace_id, e)
        return _error("trace 查询失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": payload})


def _alert_stats(seconds: int, offset: int = 0) -> dict:
    """汇总一个时间窗口的告警输入指标"""
    from client.services.agent_call_storage import (
        fetch_conversations,
        fetch_llm_calls,
        fetch_tool_calls,
    )

    llm = fetch_llm_calls(seconds, offset=offset)
    tools = fetch_tool_calls(seconds, offset=offset)
    conversations = len(fetch_conversations(seconds, offset=offset))
    total_cost = 0.0
    for row in llm:
        value = row.get("total_cost")
        if value is not None:
            total_cost += float(value)
    return {
        "conversations": conversations,
        "tool_calls": len(tools),
        "tool_failures": sum(1 for row in tools if not row.get("success")),
        "avg_llm_calls": (len(llm) / conversations) if conversations else None,
        "cost_per_conversation": (total_cost / conversations) if conversations else None,
        "usage_missing": sum(1 for row in llm if row.get("usage_missing")),
    }


@metrics_bp.get("/alerts")
def get_alerts():
    """相对变化告警（spec 93 §7.4）：本窗口 vs 上一同长窗口"""
    from client.infra.metrics_window import parse_window
    from client.services.metric_alerts import evaluate

    window = _window()
    if window is None:
        return _window_error()
    try:
        seconds = parse_window(window)
        payload = evaluate(
            window=window,
            current=_alert_stats(seconds, 0),
            previous=_alert_stats(seconds, seconds) if seconds else {},
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] 告警查询失败: %s", e)
        return _error("告警查询失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/attribution")
def get_attribution():
    """成本归因（spec 93 §7.2）：按对话 / 工具 / 轮次拆成本"""
    from client.infra.metrics_window import parse_window
    from client.services.agent_call_storage import fetch_llm_calls, fetch_tool_calls
    from client.services.cost_attribution import build_attribution

    window = _window()
    if window is None:
        return _window_error()
    try:
        seconds = parse_window(window)
        payload = build_attribution(
            window=window,
            llm_calls=fetch_llm_calls(seconds),
            tool_calls=fetch_tool_calls(seconds),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] 成本归因失败: %s", e)
        return _error("成本归因查询失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/eval")
def get_eval():
    """读取最新或指定的行为评测报告。"""
    from client.services.eval_report import build_payload

    name = request.args.get("report_file")
    try:
        payload = build_payload(report_file=name, since=storage.dashboard_since.get())
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] 评测报告读取失败: %s", e)
        return _error("评测报告查询失败", code=500)
    if name is not None and not payload["available"]:
        return _error("未找到评测报告", code=404)
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/eval/history")
def get_eval_history():
    """按倒序分页查询评测历史。"""
    from client.services.eval_report import report_history

    offset = request.args.get("offset", "0")
    limit = request.args.get("limit", "20")
    if not offset.isascii() or not offset.isdecimal() or len(offset) > 9:
        return _error("评测历史偏移量无效")
    if not limit.isascii() or not limit.isdecimal() or len(limit) > 2 or not 1 <= int(limit) <= 50:
        return _error("每页评测记录数须在 1 至 50 之间")
    payload = report_history(offset=int(offset), limit=int(limit), since=storage.dashboard_since.get())
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/eval/<report_file>/trace/<trace_id>")
def get_eval_trace(report_file: str, trace_id: str):
    """读取评测试次自己的事件、调用树和保留的聊天正文。"""
    from client.services.eval_report import archived_trial

    try:
        payload = archived_trial(report_file, trace_id)
    except (OSError, ValueError) as exc:
        logger.warning("[METRICS_API] 评测归档读取失败: %s", exc)
        return _error("评测归档读取失败", code=500)
    if payload is None:
        return _error("未找到评测试次", code=404)
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/trace/<trace_id>/tree")
def get_trace_tree(trace_id: str):
    """Trace / Span 调用树（spec 93 §7.1）：run → turn → model/tool"""
    from client.infra.agent_observability import load_trace
    from client.infra.trace_tree import build_tree
    from client.services.agent_call_storage import fetch_llm_calls

    days = request.args.get("days", 7, type=int)
    try:
        events = load_trace(trace_id, days=days).get("events", [])
        calls = fetch_llm_calls(trace_id=trace_id)
        payload = build_tree(trace_id, events=events, llm_calls=calls)
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] trace 树查询失败(%s): %s", trace_id, e)
        return _error("trace 树查询失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": payload})


@metrics_bp.get("/trace/<trace_id>/review")
def get_trace_review(trace_id: str) -> Response | tuple[Response, int]:
    """从同一批留存事件构建时间线和节点证据，独立于看板统计时间。"""
    from client.infra.agent_observability import load_trace
    from client.infra.trace_tree import build_tree

    try:
        trace = load_trace(trace_id, days=None, limit=501)
        archive_truncated = trace["event_count"] > 500
        events = trace["events"][:500]
        tree = build_tree(trace_id, events=events, llm_calls=storage.fetch_llm_calls(trace_id=trace_id) if events else [])
        tree["truncated"] = tree["truncated"] or archive_truncated
        # 历史归档可能含旧版原始载荷；时间线只接收展示所需字段。
        fields = ("ts", "event_type", "model", "duration_ms", "action_name", "success", "failure_reason",
                   "clarification_id", "origin_trace_id", "execution_id", "plan_version_id",
                   "error_kind", "task_id", "field")
        trace["events"] = [{key: row[key] for key in fields if key in row} for row in events]
        trace["event_count"] = len(events)
        summary = next((row for row in events if row.get("type") == "conversation_summary"), None)
        trace["summary"] = {key: summary[key] for key in (
            "ts", "type", "duration_ms", "llm_calls", "tool_calls", "outcome",
        ) if key in summary} if summary is not None else None
    except Exception:
        logger.exception("[METRICS_API] 读取轨迹复盘失败")
        return _error("读取轨迹复盘失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": {"trace": trace, "tree": tree}})


@metrics_bp.get("/overview")
def get_overview():
    """首屏聚合：一次返回 KPI + 三个延迟 + token + 质量"""
    from client.infra.metrics_window import store
    from client.infra.quantile import SUPPORTED_METRICS, quantiles

    window = _window()
    if window is None:
        return _window_error()
    try:
        quality = store.quality(window)
        since = storage.dashboard_since.get()
        payload = {
            "window": window,
            "dashboard_since": since.isoformat(sep=" ") if since is not None else None,
            "quantiles": {m: quantiles(m, window=window) for m in SUPPORTED_METRICS},
            "tokens": _tokens_payload(window),
            "quality": quality,
            "kpi": {
                "conversations": quality.get("conversations", 0),
                "llm_calls": store.count("llm_calls", window),
                "tool_calls": store.count("tool_calls", window),
                "tool_failures": store.count("tool_failures", window),
                "tool_failure_rate": quality.get("tool_failure_rate"),
            },
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("[METRICS_API] 概览查询失败: %s", e)
        return _error("概览查询失败", code=500)
    return jsonify({"code": 200, "ok": True, "data": payload})


__all__ = ["metrics_bp"]
