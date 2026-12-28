"""指标告警（spec 93 §7.4）

**为什么看相对变化**：Agent 的故障很少是明确报错，更多是指标悄悄变差。
绝对值阈值在不同任务类型之间没有可比性，所以比较「本窗口 vs 上一同长窗口」。

**不误报**：

- 两个窗口合计样本 < 20 → `insufficient_data: true`，不产出任何告警；
- 上一窗口没有数据（刚部署 / 长时间无流量）→ 只展示不比较，不报「暴涨」。

本模块是纯函数：不读库、不读配置。
"""
from __future__ import annotations

from typing import Any

#: 样本下限（两个窗口合计对话数）
MIN_SAMPLES = 20
#: 工具错误率上升超过 10 个百分点
TOOL_FAILURE_DELTA = 0.10
#: 平均轮次 / 单任务成本上升超过 50%
GROWTH_THRESHOLD = 0.50

LEVEL_WARN = "warn"
LEVEL_INFO = "info"


def _rate(failures: Any, calls: Any) -> float | None:
    try:
        total = int(calls)
        failed = int(failures)
    except (TypeError, ValueError):
        return None
    return failed / total if total > 0 else None


def _growth(current: Any, previous: Any) -> float | None:
    if current is None or previous is None:
        return None
    try:
        cur = float(current)
        prev = float(previous)
    except (TypeError, ValueError):
        return None
    if prev <= 0:
        return None
    return (cur - prev) / prev


def _num(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def evaluate(*, window: str = "24h", current: dict | None = None,
             previous: dict | None = None,
             min_samples: int = MIN_SAMPLES) -> dict[str, Any]:
    """比较两个同长窗口，产出告警列表。

    Args:
        window: 窗口标识（原样回传）
        current: 本窗口统计（`conversations` / `tool_calls` / `tool_failures` /
            `avg_llm_calls` / `cost_per_conversation` / `usage_missing`）
        previous: 上一同长窗口统计，字段同上
        min_samples: 两个窗口合计对话数下限
    """
    now = current or {}
    before = previous or {}
    total_calls = _num(now.get("conversations")) + _num(before.get("conversations"))
    if total_calls < min_samples:
        return {"window": window, "alerts": [], "insufficient_data": True}

    alerts: list[dict[str, Any]] = []

    current_rate = _rate(now.get("tool_failures"), now.get("tool_calls"))
    previous_rate = _rate(before.get("tool_failures"), before.get("tool_calls"))
    if current_rate is not None and previous_rate is not None:
        delta = current_rate - previous_rate
        if delta > TOOL_FAILURE_DELTA:
            alerts.append({
                "metric": "tool_failure_rate",
                "level": LEVEL_WARN,
                "current": round(current_rate, 4),
                "previous": round(previous_rate, 4),
                "message": (f"工具错误率从 {previous_rate:.1%} 升到 {current_rate:.1%}"
                            f"（+{delta * 100:.1f} 个百分点，阈值 10）"),
            })

    rounds_growth = _growth(now.get("avg_llm_calls"), before.get("avg_llm_calls"))
    if rounds_growth is not None and rounds_growth > GROWTH_THRESHOLD:
        alerts.append({
            "metric": "avg_llm_calls",
            "level": LEVEL_WARN,
            "current": round(float(now["avg_llm_calls"]), 2),
            "previous": round(float(before["avg_llm_calls"]), 2),
            "message": (f"平均轮次从 {float(before['avg_llm_calls']):.1f} 升到 "
                        f"{float(now['avg_llm_calls']):.1f}（+{rounds_growth:.1%}，阈值 50%）"),
        })

    cost_growth = _growth(now.get("cost_per_conversation"),
                          before.get("cost_per_conversation"))
    if cost_growth is not None and cost_growth > GROWTH_THRESHOLD:
        alerts.append({
            "metric": "cost_per_conversation",
            "level": LEVEL_WARN,
            "current": round(float(now["cost_per_conversation"]), 6),
            "previous": round(float(before["cost_per_conversation"]), 6),
            "message": (f"单任务成本从 {float(before['cost_per_conversation']):.4f} 升到 "
                        f"{float(now['cost_per_conversation']):.4f}"
                        f"（+{cost_growth:.1%}，阈值 50%）"),
        })

    missing = _num(now.get("usage_missing"))
    if missing > 0:
        alerts.append({
            "metric": "usage_missing",
            "level": LEVEL_INFO,
            "current": missing,
            "previous": _num(before.get("usage_missing")),
            "message": f"本窗口有 {missing} 次调用缺少 usage，token 与成本无法计入",
        })

    if _num(now.get("conversations")) == 0:
        alerts.append({
            "metric": "conversations",
            "level": LEVEL_INFO,
            "current": 0,
            "previous": _num(before.get("conversations")),
            "message": "本窗口没有对话",
        })

    return {"window": window, "alerts": alerts, "insufficient_data": False}


__all__ = ["evaluate", "MIN_SAMPLES", "TOOL_FAILURE_DELTA", "GROWTH_THRESHOLD"]
