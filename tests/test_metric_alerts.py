"""监控告警测试（spec 93 §7.4）

原则：Agent 的故障很少是明确报错，更多是指标悄悄变差。
所以告警看**相对变化**（本窗口 vs 上一同长窗口），不看绝对值；
样本不足时只展示不告警。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.services.metric_alerts import evaluate


def _stats(*, conversations=30, tool_calls=100, tool_failures=2,
           avg_llm_calls=2.0, cost_per_conversation=0.05, usage_missing=0):
    return {
        "conversations": conversations,
        "tool_calls": tool_calls,
        "tool_failures": tool_failures,
        "avg_llm_calls": avg_llm_calls,
        "cost_per_conversation": cost_per_conversation,
        "usage_missing": usage_missing,
    }


def _by_metric(payload):
    return {item["metric"]: item for item in payload["alerts"]}


class TestRates:

    def test_tool_failure_rate_jump_triggers_warn(self):
        payload = evaluate(window="24h",
                           current=_stats(tool_failures=25),
                           previous=_stats(tool_failures=10))
        alert = _by_metric(payload)["tool_failure_rate"]
        assert alert["level"] == "warn"
        assert alert["current"] == pytest.approx(0.25)
        assert alert["previous"] == pytest.approx(0.10)
        assert "10" in alert["message"]

    def test_tool_failure_rate_small_change_no_alert(self):
        payload = evaluate(window="24h",
                           current=_stats(tool_failures=12),
                           previous=_stats(tool_failures=10))
        assert "tool_failure_rate" not in _by_metric(payload)

    def test_rate_improvement_no_alert(self):
        payload = evaluate(window="24h",
                           current=_stats(tool_failures=1),
                           previous=_stats(tool_failures=30))
        assert "tool_failure_rate" not in _by_metric(payload)


class TestRoundsAndCost:

    def test_avg_rounds_jump_triggers_warn(self):
        payload = evaluate(window="24h",
                           current=_stats(avg_llm_calls=3.4),
                           previous=_stats(avg_llm_calls=2.0))
        alert = _by_metric(payload)["avg_llm_calls"]
        assert alert["level"] == "warn"
        assert "50%" in alert["message"]

    def test_avg_rounds_within_threshold_no_alert(self):
        payload = evaluate(window="24h",
                           current=_stats(avg_llm_calls=2.8),
                           previous=_stats(avg_llm_calls=2.0))
        assert "avg_llm_calls" not in _by_metric(payload)

    def test_cost_jump_triggers_warn(self):
        payload = evaluate(window="24h",
                           current=_stats(cost_per_conversation=0.10),
                           previous=_stats(cost_per_conversation=0.05))
        assert _by_metric(payload)["cost_per_conversation"]["level"] == "warn"


class TestInfo:

    def test_usage_missing_is_info(self):
        payload = evaluate(window="24h",
                           current=_stats(usage_missing=1),
                           previous=_stats())
        alert = _by_metric(payload)["usage_missing"]
        assert alert["level"] == "info"

    def test_zero_conversations_is_info(self):
        payload = evaluate(window="24h",
                           current=_stats(conversations=0, tool_calls=0,
                                          tool_failures=0, avg_llm_calls=None,
                                          cost_per_conversation=None),
                           previous=_stats(conversations=25))
        assert _by_metric(payload)["conversations"]["level"] == "info"


class TestInsufficient:

    def test_insufficient_samples_returns_empty_alerts(self):
        payload = evaluate(window="24h",
                           current=_stats(conversations=3, tool_failures=3),
                           previous=_stats(conversations=2, tool_failures=0))
        assert payload["insufficient_data"] is True
        assert payload["alerts"] == []

    def test_enough_samples_marks_false(self):
        payload = evaluate(window="24h",
                           current=_stats(conversations=20),
                           previous=_stats(conversations=5))
        assert payload["insufficient_data"] is False

    def test_missing_previous_data_no_false_alarm(self):
        """上一窗口没有数据（例如刚部署）时不得据此报「暴涨」"""
        payload = evaluate(window="24h",
                           current=_stats(conversations=30, avg_llm_calls=3.0,
                                          cost_per_conversation=0.2),
                           previous=_stats(conversations=0, tool_calls=0,
                                           tool_failures=0, avg_llm_calls=None,
                                           cost_per_conversation=None))
        metrics = _by_metric(payload)
        assert "avg_llm_calls" not in metrics
        assert "cost_per_conversation" not in metrics
        assert "tool_failure_rate" not in metrics
