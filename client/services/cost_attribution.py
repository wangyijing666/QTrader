"""成本归因（spec 93 §7.2）

在「按模型 / 按时段」之上，把成本摊到**对话、工具、轮次**三个维度：

- `by_trace`：一次对话花了多少；
- `by_tool`：一次工具调用**引发了多少钱**——定义是该工具完成之后、
  下一次模型调用之前的那次 LLM 调用；同一间隙有多个并行工具时分摊；
- `by_round`：第 N 轮的输入 token 与成本，用于验证「成本随轮次增长」；
- `resend_cost`：工具结果进入上下文后会逐轮重发。用**输入 token 增量**估算
  （本轮 input 比上轮多出的部分），单独字段，**绝不并入真实成本**。

**纪律**：

1. 真实成本只取 `agent_llm_call.total_cost`（写入时冻结）；
2. 归因不到的成本落 `unattributed_cost`，不丢弃、不按比例摊派；
3. 估算值带 `estimated: true`，与真实账单分开。

本模块是纯函数：不读库、不读配置，调用方负责取数。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

COST_ROUND = 6


def _epoch(value: Any) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _cost(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _group_by_trace(rows: Iterable[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        trace_id = str(row.get("trace_id") or "")
        if not trace_id:
            continue
        grouped.setdefault(trace_id, []).append(row)
    for items in grouped.values():
        items.sort(key=_epoch_key)
    return grouped


def _epoch_key(row: dict) -> float:
    return _epoch(row.get("called_at"))


def _by_trace(llm_by_trace: dict[str, list[dict]],
              tool_by_trace: dict[str, list[dict]]) -> tuple[list[dict], float]:
    rows: list[dict] = []
    total = 0.0
    for trace_id in set(llm_by_trace) | set(tool_by_trace):
        calls = llm_by_trace.get(trace_id, [])
        cost = sum(item for item in (_cost(c.get("total_cost")) for c in calls)
                   if item is not None)
        tokens = sum(_int(c.get("input_tokens")) + _int(c.get("output_tokens"))
                     for c in calls)
        total += cost
        rows.append({
            "trace_id": trace_id,
            "cost": round(cost, COST_ROUND),
            "llm_calls": len(calls),
            "tokens": tokens,
            "tool_calls": len(tool_by_trace.get(trace_id, [])),
        })
    rows.sort(key=lambda row: (-row["cost"], row["trace_id"]))
    return rows, total


def _by_round(llm_by_trace: dict[str, list[dict]]) -> list[dict]:
    rounds: dict[int, dict] = {}
    for calls in llm_by_trace.values():
        for index, call in enumerate(calls, start=1):
            slot = rounds.setdefault(index, {
                "round": index, "input_tokens": 0, "output_tokens": 0,
                "cost": 0.0, "calls": 0,
            })
            slot["calls"] += 1
            slot["input_tokens"] += _int(call.get("input_tokens"))
            slot["output_tokens"] += _int(call.get("output_tokens"))
            cost = _cost(call.get("total_cost"))
            if cost is not None:
                slot["cost"] = round(slot["cost"] + cost, COST_ROUND)
    return [rounds[key] for key in sorted(rounds)]


def _attribute_tools(llm_by_trace: dict[str, list[dict]],
                     tool_by_trace: dict[str, list[dict]]) -> tuple[list[dict], float]:
    """把「工具完成 → 下一次模型调用」的成本归给工具，并行工具平分"""
    by_tool: dict[str, dict] = {}
    attributed = 0.0

    for trace_id, calls in llm_by_trace.items():
        tools = tool_by_trace.get(trace_id, [])
        if not tools:
            continue
        for name in {str(t.get("tool_name") or "unknown") for t in tools}:
            by_tool.setdefault(name, {
                "tool_name": name, "downstream_calls": 0,
                "downstream_cost": 0.0,
            })

        for index in range(1, len(calls)):
            previous_ts = _epoch_key(calls[index - 1])
            current_ts = _epoch_key(calls[index])
            cost = _cost(calls[index].get("total_cost"))
            if cost is None:
                continue
            window_tools = [
                t for t in tools
                if previous_ts < _epoch_key(t) <= current_ts
            ]
            if not window_tools:
                continue
            share = cost / len(window_tools)
            for tool in window_tools:
                name = str(tool.get("tool_name") or "unknown")
                slot = by_tool[name]
                slot["downstream_calls"] += 1
                slot["downstream_cost"] += share
            attributed += cost

    rows: list[dict] = []
    for name, slot in by_tool.items():
        rows.append({
            "tool_name": name,
            "downstream_calls": slot["downstream_calls"],
            "downstream_cost": round(slot["downstream_cost"], COST_ROUND),
            "attributed": slot["downstream_calls"] > 0,
        })
    rows.sort(key=lambda row: (-row["downstream_cost"], row["tool_name"]))
    return rows, attributed


def _resend(llm_by_trace: dict[str, list[dict]],
            total_tokens: int) -> dict | None:
    """重发成本估算：本轮相对上轮的输入增量 × 后续剩余轮数"""
    resend_tokens = 0
    resend_cost = 0.0
    for calls in llm_by_trace.values():
        for index, call in enumerate(calls):
            if index == 0:
                continue
            previous = _int(calls[index - 1].get("input_tokens"))
            current = _int(call.get("input_tokens"))
            delta = max(0, current - previous)
            remaining = len(calls) - 1 - index
            if delta <= 0 or remaining <= 0:
                continue
            resend_tokens += delta * remaining
            unit = None
            input_tokens = _int(call.get("input_tokens"))
            input_cost = _cost(call.get("input_cost"))
            if input_tokens > 0 and input_cost is not None:
                unit = input_cost / input_tokens
            if unit is not None:
                resend_cost += delta * remaining * unit

    if resend_tokens <= 0:
        return None
    return {
        "estimated": True,
        "method": "input_delta",
        "tokens": resend_tokens,
        "cost": round(resend_cost, COST_ROUND),
        "coefficient": round(resend_tokens / total_tokens, 4) if total_tokens else 0.0,
    }


def build_attribution(*, window: str = "all",
                      llm_calls: Iterable[dict] | None = None,
                      tool_calls: Iterable[dict] | None = None) -> dict[str, Any]:
    """组装 §7.2 的归因载荷。

    Args:
        window: 窗口标识（原样回传）
        llm_calls: `agent_llm_call` 行（需 `trace_id` / `total_cost` / `called_at`）
        tool_calls: `agent_tool_call` 行（需 `trace_id` / `tool_name` / `called_at`）
    """
    llm_rows = [row for row in (llm_calls or []) if isinstance(row, dict)]
    tool_rows = [row for row in (tool_calls or []) if isinstance(row, dict)]
    llm_by_trace = _group_by_trace(llm_rows)
    tool_by_trace = _group_by_trace(tool_rows)

    by_trace, total_cost = _by_trace(llm_by_trace, tool_by_trace)
    by_tool, attributed = _attribute_tools(llm_by_trace, tool_by_trace)
    total_tokens = sum(_int(c.get("input_tokens")) for c in llm_rows)
    missing = sum(1 for c in llm_rows if _cost(c.get("total_cost")) is None)

    notes: list[str] = []
    if not llm_rows and not tool_rows:
        notes.append("无样本")
    if missing:
        notes.append(f"{missing} 次调用缺少成本（单价未配置），未计入归因")

    return {
        "window": window,
        "by_trace": by_trace,
        "by_tool": by_tool,
        "by_round": _by_round(llm_by_trace),
        "resend_cost": _resend(llm_by_trace, total_tokens),
        "total_cost": round(total_cost, COST_ROUND),
        "unattributed_cost": round(max(0.0, total_cost - attributed), COST_ROUND),
        "note": "；".join(notes) if notes else None,
    }


__all__ = ["build_attribution"]
