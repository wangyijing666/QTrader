"""Trace / Span 调用树测试（spec 93 §7.1）

树的作用是回答「哪一步最慢、哪一步最贵、哪一步跑偏」，因此：
- 结构（父子、顺序）来自 JSONL 事件的 run_id / parent_run_id；
- 耗时与成本来自明细表（`agent_llm_call` / `agent_tool_call`），两者不混算；
- 孤儿事件不得丢弃，上限截断必须如实标注。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.infra.trace_tree import build_tree


def _event(event_type, ts, *, run_id="r1", parent_run_id=None, root_run_id="r1",
           payload=None, **extra):
    row = {
        "type": "event",
        "ts": ts,
        "event_type": event_type,
        "trace_id": "t1",
        "run_id": run_id,
        "root_run_id": root_run_id,
        "parent_run_id": parent_run_id,
        "payload": payload or {},
        "agent_name": extra.get("agent_name", ""),
    }
    row.update(extra)
    return row


def _requesting(ts, response_id="resp1", model="m1", **kw):
    return _event(
        "model.requesting", ts,
        payload={"response_id": response_id,
                 "request": {"request_options": {"model": model}}},
        **kw,
    )


def _completed(ts, response_id="resp1", duration_ms=1500, **kw):
    return _event(
        "model.completed", ts,
        payload={"response_id": response_id,
                 "model_request_telemetry": {"duration_ms": duration_ms}},
        **kw,
    )


def _tool_started(ts, name="get_market_quote", run_id="r1", command_index=0, **kw):
    return _event("action.started", ts,
                  payload={"action_name": name, "command_index": command_index},
                  run_id=run_id, **kw)


def _tool_completed(ts, name="get_market_quote", run_id="r1", success=True,
                    command_index=None, **kw):
    payload = {"action_name": name, "record": {"success": success}}
    if command_index is not None:
        payload["command_index"] = command_index
    return _event("action.completed", ts, payload=payload, run_id=run_id, **kw)


def _walk(span):
    yield span
    for child in span.get("children", []):
        yield from _walk(child)


class TestStructure:

    def test_basic_tree(self):
        events = [
            _requesting(1000),
            _tool_started(1100),
            _tool_completed(1300),
            _completed(2500, duration_ms=1500),
        ]
        payload = build_tree("t1", events=events)

        assert payload["trace_id"] == "t1"
        assert payload["root"] is not None
        assert payload["root"]["kind"] == "run"
        assert payload["root"]["span_id"] == "r1"

        spans = list(_walk(payload["root"]))
        kinds = [s["kind"] for s in spans]
        assert "turn" in kinds and "model" in kinds and "tool" in kinds

        model = next(s for s in spans if s["kind"] == "model")
        assert model["name"] == "m1"
        assert model["duration_ms"] == 1500
        assert model["status"] == "ok"

        tool = next(s for s in spans if s["kind"] == "tool")
        assert tool["name"] == "get_market_quote"
        assert tool["duration_ms"] == 200

    def test_parallel_completions_without_identity_are_not_attributed(self):
        """同名并行调用缺少结束标识时，不把结果配给任意一个起点。"""
        events = [
            _requesting(1000),
            _tool_started(1100, name="get_kline_data", command_index=0),
            _tool_started(1101, name="get_kline_data", command_index=1),
            _tool_started(1102, name="get_kline_data", command_index=2),
            _tool_completed(1200, name="get_kline_data"),
            _tool_completed(1230, name="get_kline_data"),
            _tool_completed(1260, name="get_kline_data"),
            _completed(2000),
        ]
        payload = build_tree("t1", events=events)
        tools = [s for s in _walk(payload["root"]) if s["kind"] == "tool"]
        assert len(tools) == 6
        assert len([t for t in tools if t["status"] == "running"]) == 3
        assert all(t["start_ts"] is None for t in tools if t.get("orphan"))

    def test_detail_preserves_failure_evidence_and_omits_raw_payload(self):
        events = [
            _event("routing.planned", 1000, duration_ms=80, task_kinds=["quote"]),
            _requesting(1010),
            _event("model.parse_failed", 1020, payload={"response_id": "resp1", "prompt": "不应进入详情"}),
            _completed(1022, duration_ms=12),
            _tool_started(1030, task_id=1, tool_input={"code": "600519", "api_key": "不应进入详情"}),
            _tool_completed(1035, command_index=0, duration_ms=4.75, success=False,
                            failure_reason="上游超时", tool_output={"outcome": "failed"}),
            _event("clarification.resolved", 1040, origin_trace_id="previous", task_id=1),
        ]
        spans = list(_walk(build_tree("t1", events=events)["root"]))
        model = next(s for s in spans if s["kind"] == "model")
        tool = next(s for s in spans if s["kind"] == "tool")
        route = next(s for s in spans if s["kind"] == "routing")
        assert model["status"] == tool["status"] == "error"
        assert [e["type"] for e in model["events"]] == ["model.requesting", "model.parse_failed", "model.completed"]
        assert tool["end_ts"] == 1035 and tool["duration_ms"] == 4.75
        assert tool["events"][0]["input"] == {"code": "600519"}
        assert tool["events"][1]["failure_reason"] == "上游超时"
        assert route["start_ts"] == 920
        assert spans[0]["events"][-1]["origin_trace_id"] == "previous"
        assert "不应进入详情" not in str(spans)

    def test_tool_hangs_under_current_turn(self):
        events = [
            _requesting(1000, response_id="resp1"),
            _tool_started(1100),
            _tool_completed(1200),
            _completed(2000, response_id="resp1"),
            _requesting(2100, response_id="resp2"),
            _completed(3000, response_id="resp2"),
        ]
        payload = build_tree("t1", events=events)
        root = payload["root"]
        turns = [c for c in root["children"] if c["kind"] == "turn"]
        assert len(turns) == 2
        # 工具在第一轮里，第二轮没有工具
        first_tools = [s for s in _walk(turns[0]) if s["kind"] == "tool"]
        second_tools = [s for s in _walk(turns[1]) if s["kind"] == "tool"]
        assert len(first_tools) == 1
        assert second_tools == []

    def test_child_runs_nested_by_parent_id(self):
        events = [
            _event("agent_execution.started", 1000, run_id="root",
                   parent_run_id=None, root_run_id="root"),
            _event("agent_execution.started", 1100, run_id="child",
                   parent_run_id="root", root_run_id="root"),
            _requesting(1200, response_id="resp-c", run_id="child",
                        parent_run_id="root", root_run_id="root"),
        ]
        payload = build_tree("t1", events=events)
        root = payload["root"]
        assert root["span_id"] == "root"
        child = next(c for c in root["children"] if c["kind"] == "run")
        assert child["span_id"] == "child"
        assert any(s["kind"] == "model" for s in _walk(child))


class TestOrdering:

    def test_siblings_sorted_by_start_then_id(self):
        events = [
            _requesting(2000, response_id="b"),
            _requesting(1000, response_id="a"),
            _completed(3000, response_id="a"),
            _completed(4000, response_id="b"),
        ]
        payload = build_tree("t1", events=events)
        turns = [c for c in payload["root"]["children"] if c["kind"] == "turn"]
        starts = [t["start_ts"] for t in turns]
        assert starts == sorted(starts)

    def test_events_sorted_even_if_input_unsorted(self):
        events = [_completed(3000), _requesting(1000)]
        payload = build_tree("t1", events=events)
        model = next(s for s in _walk(payload["root"]) if s["kind"] == "model")
        assert model["start_ts"] == 1000
        assert model["duration_ms"] == 1500


class TestOrphansAndLimits:

    def test_synthetic_completion_ignored(self):
        """无 requesting 且无 usage = supervisor 直答合成事件，不建 span"""
        events = [_completed(2000, response_id="ghost")]
        payload = build_tree("t1", events=events)
        assert payload["ignored_synthetic"] == 1
        spans = list(_walk(payload["root"]))
        assert not [s for s in spans if s["span_id"] == "ghost"]

    def test_orphan_model_kept_when_usage_present(self):
        """缺 requesting 但带 usage：可能是真调用丢了起点，保留孤儿便于排查"""
        events = [_event("model.completed", 2000, payload={
            "response_id": "ghost",
            "model_request_telemetry": {
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        })]
        payload = build_tree("t1", events=events)
        spans = list(_walk(payload["root"]))
        ghost = [s for s in spans if s["span_id"] == "ghost"]
        assert len(ghost) == 1
        assert ghost[0].get("orphan") is True

    def test_missing_parent_gets_synthetic_node(self):
        """编排层父 run 没有事件：按 parent_run_id 补占位节点，保留层级"""
        events = [
            _event("agent_execution.started", 1000, run_id="root",
                   parent_run_id=None, root_run_id="root"),
            _event("model.requesting", 1100, run_id="child",
                   parent_run_id="ghost", root_run_id="root",
                   payload={"response_id": "r1"}),
        ]
        payload = build_tree("t1", events=events)
        root = payload["root"]
        ghost = next(c for c in root["children"] if c["span_id"] == "ghost")
        assert ghost["kind"] == "run"
        assert ghost.get("synthetic") is True
        assert not ghost.get("orphan")
        child = next(c for c in ghost["children"] if c["span_id"] == "child")
        assert not child.get("orphan")

    def test_virtual_root_and_synthetic_chain(self):
        """root_run_id 只作为标签出现时补根；父链一路补到根"""
        events = [
            _event("model.requesting", 1000, run_id="child-a",
                   parent_run_id="missing", root_run_id="trace-root",
                   payload={"response_id": "r1"}),
            _event("model.requesting", 1100, run_id="child-b",
                   parent_run_id="missing", root_run_id="trace-root",
                   payload={"response_id": "r2"}),
        ]
        payload = build_tree("t1", events=events)
        root = payload["root"]
        assert root["span_id"] == "trace-root"
        assert root.get("synthetic") is True
        missing = next(c for c in root["children"] if c["span_id"] == "missing")
        assert {c["span_id"] for c in missing["children"]} == {"child-a", "child-b"}

    def test_empty_events_returns_null_root(self):
        payload = build_tree("t1", events=[])
        assert payload["root"] is None
        assert payload["event_count"] == 0
        assert payload["span_count"] == 0
        assert payload["truncated"] is False

    def test_node_limit_truncates(self):
        events = []
        for i in range(30):
            events.append(_requesting(1000 + i * 100, response_id=f"r{i}"))
            events.append(_completed(1050 + i * 100, response_id=f"r{i}"))
        payload = build_tree("t1", events=events, max_nodes=10)
        assert payload["truncated"] is True
        assert payload["span_count"] <= 10

    def test_depth_limit_truncates(self):
        events = [_event("agent_execution.started", 1000, run_id="r0")]
        parent = "r0"
        for i in range(1, 12):
            events.append(_event("agent_execution.started", 1000 + i,
                                 run_id=f"r{i}", parent_run_id=parent,
                                 root_run_id="r0"))
            parent = f"r{i}"
        payload = build_tree("t1", events=events, max_depth=3)
        assert payload["truncated"] is True


class TestEnrichment:

    def test_tokens_and_cost_from_llm_rows(self):
        events = [_requesting(1000), _completed(2000, duration_ms=1000)]
        rows = [{
            "call_key": "resp1", "model": "m1", "duration_ms": 1000,
            "input_tokens": 100, "output_tokens": 20,
            "cached_tokens": 10, "reasoning_tokens": 0,
            "total_cost": 0.5, "success": 1,
        }]
        payload = build_tree("t1", events=events, llm_calls=rows)
        model = next(s for s in _walk(payload["root"]) if s["kind"] == "model")
        assert model["tokens"] == {
            "input": 100, "output": 20, "cached": 10, "reasoning": 0}
        assert model["cost"] == 0.5

    def test_failed_status_propagates(self):
        events = [
            _requesting(1000),
            _event("model.failed", 1500, payload={"response_id": "resp1"}),
        ]
        payload = build_tree("t1", events=events)
        model = next(s for s in _walk(payload["root"]) if s["kind"] == "model")
        assert model["status"] == "error"

    def test_unfinished_model_is_running(self):
        payload = build_tree("t1", events=[_requesting(1000)])
        model = next(s for s in _walk(payload["root"]) if s["kind"] == "model")
        assert model["status"] == "running"
        assert model["duration_ms"] is None

    def test_turn_closed_when_model_completes(self):
        events = [_requesting(1000), _completed(2000, duration_ms=1000)]
        payload = build_tree("t1", events=events)
        turn = next(s for s in _walk(payload["root"]) if s["kind"] == "turn")
        assert turn["status"] == "ok"
        assert turn["duration_ms"] == 1000

    def test_container_duration_from_children(self):
        events = [_requesting(1000), _completed(2000, duration_ms=1000)]
        payload = build_tree("t1", events=events)
        assert payload["root"]["duration_ms"] == 1000

    def test_root_duration_prefers_summary(self):
        events = [
            _requesting(1000),
            _completed(2000, duration_ms=1000),
            {"type": "conversation_summary", "ts": 5000, "duration_ms": 4000},
        ]
        payload = build_tree("t1", events=events)
        assert payload["root"]["duration_ms"] == 4000
