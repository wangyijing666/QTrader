"""Agent 指标窗口查询（spec 92，数据源 = MySQL 明细表）

**为什么要落库**：原实现用进程内 `deque` 保存最近 7 天样本，Flask 一重启，
5m / 1h / 24h / 7d 全部归零 ——「累计口径」名不副实，跨天对比也无从谈起。
现在原始样本写 `agent_llm_call` / `agent_tool_call` / `agent_conversation`
三张明细表（见 `agent_call_storage.py`），本模块只负责**按窗口聚合与分位计算**。

**口径纪律**：

- `window="all"` = 库内全部历史，`since` 取表内最早一条记录；空表返回 `None`，不编造时间；
- 其余窗口 = `now - N 秒` 起，响应带 `window_semantics="rolling_window"`；
- 分位用 **nearest-rank**（原始样本可复现），不做桶插值，因此不存在「触顶」；
- `duration_ms` 为 NULL 的调用不计入延迟分位 —— 没有结束事件就没有可信耗时，不补 0；
- 查询失败由接口明确报告，只有成功读取的空表才表示无样本。

**成本口径**：token 成本在写入时已按当时单价冻结在明细行里（见
`agent_call_storage.record_llm_call`），这里只做汇总，**不按当前单价重算历史**。
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Iterable

from client.services import agent_call_storage as storage

#: 合法窗口 → 秒数；`all` 用 0 表示不做时间过滤
WINDOWS: dict[str, int] = {
    "5m": 300,
    "1h": 3600,
    "24h": 86400,
    "7d": 604800,
    "all": 0,
}

#: 折线图默认桶大小（秒）
BUCKET_SECONDS: dict[str, int] = {
    "5m": 30,
    "1h": 300,
    "24h": 3600,
    "7d": 21600,
    "all": 86400,
}

#: 延迟指标名（与 `quantile.SUPPORTED_METRICS` 的短名一致）
LATENCY_METRICS = ("agent", "llm", "tool")

#: 计数指标名
COUNTER_METRICS = (
    "llm_calls",
    "tool_calls",
    "tool_failures",
    "llm_failures",
    "usage_missing",
)

#: 延迟指标 → (明细表, 毫秒字段, 分组键)
_METRIC_SOURCE: dict[str, tuple[str, str, str | None]] = {
    "agent": ("agent_conversation", "duration_ms", None),
    "llm": ("agent_llm_call", "duration_ms", "model"),
    "tool": ("agent_tool_call", "duration_ms", "tool_name"),
    "ttft": ("agent_llm_call", "ttft_ms", "model"),
}

MIN_SAMPLES_RECOMMENDED = {"p50": 5, "p90": 20, "p95": 20, "p99": 100}
LOW_SAMPLE_THRESHOLD = 20


def parse_window(window: str) -> int:
    """把窗口字符串转成秒数；非法值抛 `ValueError`（API 层转 400）"""
    if window not in WINDOWS:
        raise ValueError(
            f"window 仅支持 {'|'.join(WINDOWS)}；滑动窗口见 spec 92 二期"
        )
    return WINDOWS[window]


def _percentile(sorted_values: list[float], q: float) -> float | None:
    """nearest-rank 分位：第 ceil(q*n) 个值

    样本是原始值，nearest-rank 结果可复现，不会把离散值插成中间值。
    """
    if not sorted_values:
        return None
    rank = max(1, min(len(sorted_values), math.ceil(q * len(sorted_values))))
    return float(sorted_values[rank - 1])


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _epoch(value: Any) -> float | None:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _as_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _quantiles(values: Iterable[float]) -> dict[str, float | None]:
    ordered = sorted(values)
    return {
        "p50": _percentile(ordered, 0.50),
        "p90": _percentile(ordered, 0.90),
        "p95": _percentile(ordered, 0.95),
        "p99": _percentile(ordered, 0.99),
    }


class WindowStore:
    """按窗口聚合 MySQL 明细（接口与改造前保持一致，便于 API 层零改动）"""

    # ── 写入（薄封装，转给 storage）──

    def record_llm_call(self, **kwargs: Any) -> None:
        storage.record_llm_call(**kwargs)

    def record_tool_call(self, **kwargs: Any) -> bool | None:
        return storage.record_tool_call(**kwargs)

    def record_conversation(self, **kwargs: Any) -> None:
        storage.record_conversation(**kwargs)

    def record_ttft(self, response_id: str, model: str, seconds: float, *,
                    ts: float | None = None) -> None:
        """TTFT 按 `response_id` 合并进对应的 LLM 调用行，不单独占一行"""
        if not response_id:
            return
        storage.record_llm_call(
            call_key=response_id,
            model=model,
            ttft_ms=seconds * 1000.0,
            at=ts,
        )

    # ── 查询 ──

    def fetch_tool_calls_by_trace(self, trace_id: str) -> list[dict[str, Any]]:
        """按 trace 取工具调用（含返回正文）；评测还原完整轨迹用"""
        return storage.fetch_tool_calls_by_trace(trace_id)

    def _latency_rows(self, metric: str, seconds: int) -> list[tuple[float, float, dict[str, Any]]]:
        """返回 `(ts, 值/秒, labels)`；NULL 耗时行被丢弃"""
        source = _METRIC_SOURCE.get(metric)
        if source is None:
            return []
        table, field_ms, group_key = source
        if table == "agent_conversation":
            rows = storage.fetch_conversations(seconds)
        elif table == "agent_llm_call":
            rows = storage.fetch_llm_calls(seconds)
        else:
            rows = storage.fetch_tool_calls(seconds)

        time_field = "started_at" if table == "agent_conversation" else "called_at"
        result: list[tuple[float, float, dict[str, Any]]] = []
        for row in rows:
            raw = row.get(field_ms)
            if raw is None:
                continue
            ts = _epoch(row.get(time_field))
            if ts is None:
                continue
            labels = {group_key: str(row.get(group_key) or "unknown")} if group_key else {}
            result.append((ts, float(raw) / 1000.0, labels))
        return result

    def _since(self, metric: str, seconds: int,
               samples: list[tuple[float, float, dict[str, Any]]]) -> float | None:
        """窗口起点；`all` 且库内无数据时返回 None（不拿当前时间冒充）"""
        now = storage.query_time()
        dashboard_start = storage.dashboard_since.get()
        if dashboard_start is not None:
            since = dashboard_start.timestamp()
            return max(since, now - seconds) if seconds else since
        if seconds:
            return now - seconds
        if samples:
            return min(item[0] for item in samples)
        source = _METRIC_SOURCE.get(metric)
        if source:
            return storage.earliest_ts(source[0])
        return None

    def query(self, metric: str, window: str = "all",
              group_by: str | None = None) -> dict[str, Any]:
        """返回与 `quantile.quantiles` 兼容的分位载荷"""
        seconds = parse_window(window)
        samples = self._latency_rows(metric, seconds)
        values = sorted(item[1] for item in samples)
        count = len(values)
        since = self._since(metric, seconds, samples)

        source = _METRIC_SOURCE.get(metric)
        effective_group = group_by if group_by is not None else (
            source[2] if source else None)

        groups: list[dict[str, Any]] = []
        if effective_group:
            grouped: dict[str, list[float]] = {}
            for _ts, value, labels in samples:
                key = str(labels.get(effective_group) or "unknown")
                grouped.setdefault(key, []).append(value)
            for key in sorted(grouped):
                vals = sorted(grouped[key])
                groups.append({
                    "group_key": key,
                    "samples": len(vals),
                    "count": len(vals),
                    "sum": sum(vals),
                    **_quantiles(vals),
                    "capped": False,
                    "low_sample": len(vals) < LOW_SAMPLE_THRESHOLD,
                    "note": None,
                })
            groups.sort(key=lambda g: (-g["samples"], g["group_key"]))

        return {
            "metric": metric,
            "metric_name": metric,
            "window": window,
            "window_semantics": "rolling_window" if seconds else "cumulative_all_time",
            "since": _iso(since) if since is not None else None,
            "since_ts": since,
            "unit": "seconds",
            "samples": count,
            "count": count,
            "sum": sum(values),
            **_quantiles(values),
            "groups_by": effective_group,
            "group_label": effective_group,
            "groups": groups,
            "capped": False,
            "low_sample": count < LOW_SAMPLE_THRESHOLD,
            "min_samples_recommended": dict(MIN_SAMPLES_RECOMMENDED),
            "truncated": False,
            "note": None if count else "无样本",
        }

    def count(self, metric: str, window: str = "all") -> int:
        seconds = parse_window(window)
        if metric == "llm_calls":
            return len(storage.fetch_llm_calls(seconds))
        if metric == "llm_failures":
            return sum(1 for row in storage.fetch_llm_calls(seconds) if not row.get("success"))
        if metric == "usage_missing":
            return sum(1 for row in storage.fetch_llm_calls(seconds)
                       if row.get("usage_missing"))
        if metric == "tool_calls":
            return len(storage.fetch_tool_calls(seconds))
        if metric == "tool_failures":
            return sum(1 for row in storage.fetch_tool_calls(seconds)
                       if not row.get("success"))
        if metric == "conversations":
            return len(storage.fetch_conversations(seconds))
        return len(self._latency_rows(metric, seconds))

    def _series_points(self, metric: str, seconds: int) -> list[tuple[float, float]]:
        """趋势图统一取值：延迟指标取毫秒→秒，计数取 1，token 取原值"""
        if metric in _METRIC_SOURCE:
            return [(ts, value) for ts, value, _ in self._latency_rows(metric, seconds)]

        if metric in ("llm_calls", "llm_failures", "usage_missing",
                      "token_input", "token_output", "token_cached"):
            rows = storage.fetch_llm_calls(seconds)
            token_field = {
                "token_input": "input_tokens",
                "token_output": "output_tokens",
                "token_cached": "cached_tokens",
            }
            points: list[tuple[float, float]] = []
            for row in rows:
                ts = _epoch(row.get("called_at"))
                if ts is None:
                    continue
                if metric == "llm_failures" and row.get("success"):
                    continue
                if metric == "usage_missing" and not row.get("usage_missing"):
                    continue
                if metric in token_field:
                    value = row.get(token_field[metric])
                    if value is None:
                        continue
                    points.append((ts, float(value)))
                else:
                    points.append((ts, 1.0))
            return points

        if metric in ("tool_calls", "tool_failures"):
            points = []
            for row in storage.fetch_tool_calls(seconds):
                ts = _epoch(row.get("called_at"))
                if ts is None:
                    continue
                if metric == "tool_failures" and row.get("success"):
                    continue
                points.append((ts, 1.0))
            return points
        return []

    def timeseries(self, metric: str, window: str,
                   bucket_seconds: int | None = None) -> list[dict[str, Any]]:
        """按时间桶聚合；空桶补 0，保证折线连续"""
        seconds = parse_window(window)
        bucket = int(bucket_seconds or BUCKET_SECONDS.get(window, 3600))
        if bucket <= 0:
            raise ValueError("bucket_seconds 必须为正数")
        now = storage.query_time()
        cutoff = 0.0 if seconds == 0 else now - seconds
        dashboard_start = storage.dashboard_since.get()
        if dashboard_start is not None:
            cutoff = max(cutoff, dashboard_start.timestamp())
            if cutoff > now:
                return []
        samples = self._series_points(metric, seconds)

        if seconds == 0:
            if not samples:
                return []
            start = math.floor(min(item[0] for item in samples) / bucket) * bucket
        else:
            start = math.floor(cutoff / bucket) * bucket
        end = math.floor(now / bucket) * bucket
        slots: dict[int, list[float]] = {}
        cursor = start
        while cursor <= end:
            slots[int(cursor)] = []
            cursor += bucket

        for ts, value in samples:
            key = int(math.floor(ts / bucket) * bucket)
            slots.setdefault(key, []).append(value)

        rows: list[dict[str, Any]] = []
        for ts in sorted(slots):
            vals = sorted(slots[ts])
            rows.append({
                "ts": ts,
                "ts_iso": _iso(ts),
                "count": len(vals),
                "sum": sum(vals),
                "p95": _percentile(vals, 0.95),
            })
        return rows

    def token_samples(self, window: str = "all") -> list[dict[str, Any]]:
        """逐次 token 样本（含**写入时冻结**的成本，不按当前单价重算）"""
        seconds = parse_window(window)
        rows = storage.fetch_llm_calls(seconds)
        result: list[dict[str, Any]] = []
        for row in rows:
            if row.get("input_tokens") is None and row.get("output_tokens") is None:
                continue
            ts = _epoch(row.get("called_at"))
            if ts is None:
                continue
            result.append({
                "ts": ts,
                "model": str(row.get("model") or "unknown"),
                "input_tokens": _as_int(row.get("input_tokens")),
                "output_tokens": _as_int(row.get("output_tokens")),
                "cached_tokens": _as_int(row.get("cached_tokens")),
                "reasoning_tokens": _as_int(row.get("reasoning_tokens")),
                "total_cost": row.get("total_cost"),
                "input_cost": row.get("input_cost"),
                "output_cost": row.get("output_cost"),
                "pricing_status": str(row.get("pricing_status") or ""),
                "period": str(row.get("period") or ""),
                "currency": str(row.get("currency") or ""),
                "usage_missing": bool(row.get("usage_missing")),
            })
        return result

    def token_summary(self, window: str = "all") -> dict[str, Any]:
        """按模型汇总 token（兼容旧接口；成本见 `llm_cost.build_cost_report_from_window`）"""
        seconds = parse_window(window)
        now = storage.query_time()
        rows = storage.fetch_llm_calls(seconds)
        by_model: dict[str, dict[str, int]] = {}
        for row in rows:
            model = str(row.get("model") or "unknown")
            slot = by_model.setdefault(model, {
                "input_tokens": 0, "output_tokens": 0,
                "cached_tokens": 0, "reasoning_tokens": 0,
            })
            slot["input_tokens"] += _as_int(row.get("input_tokens"))
            slot["output_tokens"] += _as_int(row.get("output_tokens"))
            slot["cached_tokens"] += _as_int(row.get("cached_tokens"))
            slot["reasoning_tokens"] += _as_int(row.get("reasoning_tokens"))

        models = []
        totals = {"input_tokens": 0, "output_tokens": 0,
                  "cached_tokens": 0, "reasoning_tokens": 0}
        for model, counts in sorted(by_model.items()):
            row = {
                "model": model,
                "input_tokens": counts["input_tokens"],
                "output_tokens": counts["output_tokens"],
                "cached_tokens": counts["cached_tokens"],
                "reasoning_tokens": counts["reasoning_tokens"],
                "total_tokens": counts["input_tokens"] + counts["output_tokens"],
            }
            models.append(row)
            for key in totals:
                totals[key] += counts[key]
        totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
        since = now - seconds if seconds else (
            min((_epoch(r.get("called_at")) or now) for r in rows) if rows else None)
        return {
            "window": window,
            "window_semantics": "rolling_window" if seconds else "cumulative_all_time",
            "since": _iso(since) if since is not None else None,
            "since_ts": since,
            "totals": totals,
            "models": models,
        }

    def quality(self, window: str = "all") -> dict[str, Any]:
        seconds = parse_window(window)
        now = storage.query_time()
        conversations = storage.fetch_conversations(seconds)
        tool_calls = storage.fetch_tool_calls(seconds)
        llm_calls = storage.fetch_llm_calls(seconds)

        tool_failures = [row for row in tool_calls if not row.get("success")]
        usage_missing = [row for row in llm_calls if row.get("usage_missing")]

        failed_by_tool: dict[str, int] = {}
        for row in tool_failures:
            name = str(row.get("tool_name") or "unknown")
            failed_by_tool[name] = failed_by_tool.get(name, 0) + 1
        top_failed = sorted(failed_by_tool.items(), key=lambda kv: (-kv[1], kv[0]))[:3]

        conversations_count = len(conversations)
        zero_tool = sum(1 for row in conversations if _as_int(row.get("tool_calls")) == 0)
        total_rounds = sum(_as_int(row.get("llm_calls")) for row in conversations)
        quality_since = now - seconds if seconds else (
            _epoch(conversations[0].get("started_at")) if conversations else None)
        if (dashboard_start := storage.dashboard_since.get()) is not None:
            quality_since = max(dashboard_start.timestamp(), now - seconds) if seconds else dashboard_start.timestamp()
        return {
            "window": window,
            "window_semantics": "rolling_window" if seconds else "cumulative_all_time",
            "since": _iso(quality_since) if quality_since is not None else None,
            "conversations": conversations_count,
            "tool_calls": len(tool_calls),
            "tool_failures": len(tool_failures),
            "tool_failure_rate": (len(tool_failures) / len(tool_calls))
            if tool_calls else None,
            "zero_tool_conversations": zero_tool,
            "zero_tool_rate": (zero_tool / conversations_count)
            if conversations_count else None,
            "avg_llm_calls": (total_rounds / conversations_count)
            if conversations_count else None,
            "usage_missing": len(usage_missing),
            "top_failed_tools": [
                {"tool_name": name, "failures": count} for name, count in top_failed
            ],
        }

    def conversations(self, window: str = "all", limit: int = 50) -> list[dict[str, Any]]:
        seconds = parse_window(window)
        rows = storage.fetch_conversations(seconds, limit=max(1, int(limit)))
        result = []
        for row in reversed(rows):
            ts = _epoch(row.get("started_at"))
            result.append({
                "ts": ts,
                "ts_iso": _iso(ts) if ts is not None else "",
                "duration_ms": _as_int(row.get("duration_ms")),
                "llm_calls": _as_int(row.get("llm_calls")),
                "tool_calls": _as_int(row.get("tool_calls")),
                "outcome": row.get("outcome") or "",
                "trace_id": row.get("trace_id") or "",
                "session_id": row.get("session_id") or "",
                "final_chars": _as_int(row.get("final_chars")),
            })
        return result

    def sizes(self) -> dict[str, int]:
        return {
            "llm_calls": len(storage.fetch_llm_calls()),
            "tool_calls": len(storage.fetch_tool_calls()),
            "conversations": len(storage.fetch_conversations()),
        }

    def clear(self) -> None:
        """**仅供测试**：清空三张明细表。

        强制校验当前库名以 `_test` 结尾 —— 这三张表在测试里是纯测试数据，
        但同一个函数如果误连生产库就会删掉真实调用记录，所以库名不对直接抛。
        """
        from client.services.local_db import get_db

        db = get_db("live")
        rows = db.execute("SELECT DATABASE() AS db")
        name = str(rows[0].get("db") or "") if rows else ""
        if not name.endswith("_test"):
            raise RuntimeError(f"clear() 只允许在测试库执行，当前库: {name or '未知'}")
        db.execute_update("DELETE FROM agent_llm_call")
        db.execute_update("DELETE FROM agent_tool_call")
        db.execute_update("DELETE FROM agent_conversation")


#: 全局单例：生产写入与查询共用
store = WindowStore()


__all__ = [
    "WINDOWS",
    "BUCKET_SECONDS",
    "LATENCY_METRICS",
    "COUNTER_METRICS",
    "MIN_SAMPLES_RECOMMENDED",
    "LOW_SAMPLE_THRESHOLD",
    "WindowStore",
    "store",
    "parse_window",
]
