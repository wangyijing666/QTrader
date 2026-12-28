"""工具调用明细的工具返回落库与按 trace 还原（spec 93 §2.5.3）

**为什么要存正文**：评测的结构化输出与数字接地两个断言必须拿到工具**完整返回**，
而 SSE 只下发截断摘要。明细表是唯一事实源，SSE 解析是兜底。

**不存进 SSE 的原因**：全市场扫描类工具返回可达数万字符，推给浏览器只会
增加流量与内存，前端也从不需要它。
"""
from __future__ import annotations

import time
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit

from client.infra.metrics_window import WindowStore


@pytest.fixture
def store():
    instance = WindowStore()
    instance.clear()
    yield instance
    instance.clear()


def test_adjacent_windows_share_no_calls_and_exclude_future_rows(store: WindowStore) -> None:
    """按秒存储的调用不能在相邻告警窗口里重复，也不能提前计入下一秒。"""
    from client.services.agent_call_storage import fetch_tool_calls

    now = int(time.time())
    for offset in (-600, -599, -300, -299, 0, 1):
        store.record_tool_call(tool_name="boundary", trace_id=str(offset), at=now + offset)

    previous = fetch_tool_calls(300, offset=300, now=now)
    current = fetch_tool_calls(300, now=now)

    assert [row["trace_id"] for row in previous] == ["-599", "-300"]
    assert [row["trace_id"] for row in current] == ["-299", "0"]


class TestResultText:
    def test_v2_tool_span_replay_keeps_one_metric_sample(self, store: WindowStore) -> None:
        trace_id, first, second = (uuid4().hex for _ in range(3))
        fields = {"tool_name": "get_quote", "trace_id": trace_id}
        assert store.record_tool_call(**fields, evidence_span_id=first, result_text="首次实际结果") is True
        assert store.record_tool_call(**fields, evidence_span_id=first, result_text="重复事件") is False
        assert store.record_tool_call(**fields, evidence_span_id=second, result_text="同名的另一执行") is True
        rows = store.fetch_tool_calls_by_trace(trace_id)
        assert [row["result_text"] for row in rows] == ["首次实际结果", "同名的另一执行"]


    def test_roundtrip_by_trace(self, store):
        store.record_tool_call(
            tool_name="review_signal", trace_id="t-1", duration_ms=12.5,
            success=True, result_text='{"data": {"verdict": "strong"}}')
        rows = store.fetch_tool_calls_by_trace("t-1")
        assert len(rows) == 1
        assert rows[0]["tool_name"] == "review_signal"
        assert rows[0]["result_text"] == '{"data": {"verdict": "strong"}}'
        assert rows[0]["success"] in (1, True)

    def test_missing_result_text_is_empty(self, store):
        store.record_tool_call(tool_name="get_quote", trace_id="t-2")
        rows = store.fetch_tool_calls_by_trace("t-2")
        assert rows[0]["result_text"] == ""

    def test_unknown_trace_returns_empty(self, store):
        assert store.fetch_tool_calls_by_trace("no-such-trace") == []

    def test_empty_trace_returns_empty(self, store):
        """空 trace_id 不得把全表捞出来"""
        store.record_tool_call(tool_name="get_quote", trace_id="t-3")
        assert store.fetch_tool_calls_by_trace("") == []

    def test_ordered_by_call_time(self, store):
        now = time.time()
        store.record_tool_call(tool_name="second", trace_id="t-4", at=now)
        store.record_tool_call(tool_name="first", trace_id="t-4", at=now - 5)
        names = [r["tool_name"] for r in store.fetch_tool_calls_by_trace("t-4")]
        assert names == ["first", "second"]

    def test_does_not_leak_other_traces(self, store):
        store.record_tool_call(tool_name="a", trace_id="t-5")
        store.record_tool_call(tool_name="b", trace_id="t-6")
        names = [r["tool_name"] for r in store.fetch_tool_calls_by_trace("t-5")]
        assert names == ["a"]
