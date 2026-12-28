"""成本归因测试（spec 93 §7.2）

三条纪律：
- 真实成本只来自 `agent_llm_call.total_cost`（写入时冻结），估算值单独字段；
- 归因不到的成本必须落 `unattributed_cost`，不丢弃、不摊派；
- 对账：`sum(by_tool)` + `unattributed_cost` == `total_cost`。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.services.cost_attribution import build_attribution


def _llm(trace, key, ts, cost, *, inp=1000, out=100, model="m1", currency="CNY"):
    return {
        "trace_id": trace, "call_key": key, "model": model,
        "input_tokens": inp, "output_tokens": out,
        "total_cost": cost, "called_at": ts, "currency": currency,
    }


def _tool(trace, name, ts):
    return {"trace_id": trace, "tool_name": name, "called_at": ts}


class TestByTrace:

    def test_sums_cost_and_calls(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "a", 100, 0.1),
            _llm("t1", "b", 200, 0.2),
            _llm("t2", "c", 300, 0.3),
        ], tool_calls=[])
        by_trace = {row["trace_id"]: row for row in payload["by_trace"]}
        assert by_trace["t1"]["cost"] == pytest.approx(0.3)
        assert by_trace["t1"]["llm_calls"] == 2
        assert by_trace["t1"]["tokens"] == 2200
        assert by_trace["t2"]["cost"] == pytest.approx(0.3)
        assert payload["total_cost"] == pytest.approx(0.6)

    def test_sorted_by_cost_desc(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("small", "a", 100, 0.1),
            _llm("big", "b", 200, 0.9),
        ], tool_calls=[])
        assert [row["trace_id"] for row in payload["by_trace"]] == ["big", "small"]


class TestByRound:

    def test_round_numbered_by_time_within_trace(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "a", 300, 0.3),
            _llm("t1", "b", 100, 0.1),
            _llm("t1", "c", 200, 0.2),
        ], tool_calls=[])
        rounds = payload["by_round"]
        assert [r["round"] for r in rounds] == [1, 2, 3]
        # 第 1 轮是最早那次（ts=100）
        assert rounds[0]["cost"] == pytest.approx(0.1)
        assert rounds[2]["cost"] == pytest.approx(0.3)


class TestByTool:

    def test_cost_after_tool_attributed_to_tool(self):
        # 工具在 150 完成，下一次 LLM 在 200
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "first", 100, 0.1),
            _llm("t1", "after-tool", 200, 0.5),
        ], tool_calls=[_tool("t1", "get_market_quote", 150)])
        row = next(r for r in payload["by_tool"] if r["tool_name"] == "get_market_quote")
        assert row["downstream_calls"] == 1
        assert row["downstream_cost"] == pytest.approx(0.5)
        assert row["attributed"] is True

    def test_parallel_tools_split_downstream_cost(self):
        # 两个工具都在 100-200 之间完成，共同引发 200 那次调用 → 平分
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "first", 100, 0.1),
            _llm("t1", "after", 300, 0.6),
        ], tool_calls=[
            _tool("t1", "tool_a", 150),
            _tool("t1", "tool_b", 200),
        ])
        rows = {r["tool_name"]: r for r in payload["by_tool"]}
        assert rows["tool_a"]["downstream_cost"] == pytest.approx(0.3)
        assert rows["tool_b"]["downstream_cost"] == pytest.approx(0.3)
        assert payload["unattributed_cost"] == pytest.approx(0.1)

    def test_tool_without_following_call_is_unattributed(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "only", 100, 0.1),
        ], tool_calls=[_tool("t1", "tool_a", 200)])
        row = next(r for r in payload["by_tool"] if r["tool_name"] == "tool_a")
        assert row["attributed"] is False
        assert row["downstream_cost"] == 0.0
        assert payload["unattributed_cost"] == pytest.approx(0.1)

    def test_reconciles_with_total(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "a", 100, 0.1),
            _llm("t1", "b", 200, 0.2),
            _llm("t2", "c", 300, 0.3),
        ], tool_calls=[
            _tool("t1", "x", 150),
            _tool("t2", "y", 250),
        ])
        attributed = sum(r["downstream_cost"] for r in payload["by_tool"])
        assert attributed + payload["unattributed_cost"] == pytest.approx(
            payload["total_cost"])


class TestResend:

    def test_resend_estimated_and_not_in_totals(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "r1", 100, 0.1, inp=1000),
            _llm("t1", "r2", 200, 0.2, inp=3000),  # 增量 2000 → 后续 0 轮
            _llm("t1", "r3", 300, 0.3, inp=5000),  # 增量 2000 → 后续 1 轮
        ], tool_calls=[])
        resend = payload["resend_cost"]
        assert resend["estimated"] is True
        assert resend["coefficient"] > 0
        assert resend["tokens"] > 0
        # 估算值不得并入真实总成本
        assert payload["total_cost"] == pytest.approx(0.6)


class TestEmpty:

    def test_empty_returns_zero_state(self):
        payload = build_attribution(window="all", llm_calls=[], tool_calls=[])
        assert payload["by_trace"] == []
        assert payload["by_tool"] == []
        assert payload["by_round"] == []
        assert payload["total_cost"] == 0.0
        assert payload["unattributed_cost"] == 0.0
        assert payload["note"] == "无样本"

    def test_pricing_missing_cost_none_does_not_crash(self):
        payload = build_attribution(window="all", llm_calls=[
            _llm("t1", "a", 100, None),
            _llm("t1", "b", 200, 0.2),
        ], tool_calls=[_tool("t1", "x", 150)])
        assert payload["total_cost"] == pytest.approx(0.2)
        row = next(r for r in payload["by_tool"] if r["tool_name"] == "x")
        assert row["downstream_cost"] == pytest.approx(0.2)
        assert payload["unattributed_cost"] == pytest.approx(0.0)
        assert "缺少成本" in (payload["note"] or "")
