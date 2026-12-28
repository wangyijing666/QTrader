"""覆盖集的反例、快照隔离和工具恢复契约。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from client.tools.turn_calls import TurnCalls
from client.infra import execution_evidence
from client.services import execution_evidence_storage
from client.tools.action_manager import ActionManager
from demo.run_outcome_snapshot import SnapshotSource
from tests.eval import observations, runner


def test_recorded_supplier_length_failures_are_recognized() -> None:
    """用归档的三个原始结束原因核验供应商长度截断识别。"""
    from client.services.chat_subtasks import _model_output_truncated

    snapshot = runner.load_json(Path(__file__).parent / "snapshots/chat_model_truncation_20261125.json")
    assert set(snapshot["responses"]) == {"market_answer", "stock_answer", "stock_final_audit"}
    for row in snapshot["responses"].values():
        assert row["content"] == "" and row["completion_tokens"] == snapshot["max_tokens"]
        assert _model_output_truncated({"original_done": {"choices": [row]}})


def test_clarification_grades_visible_option_labels_and_keeps_original_reply() -> None:
    """同一题的两个候选可由实际卡片交付，隐藏命令不得进入正文评分。"""
    stream = ['event: chunk', 'data: {"content":"请选择。"}', '', 'event: done',
              'data: {"reason":"stop","clarifications":[{"options":[{"label":"招商银行","command":"隐藏命令"},{"label":"贵州茅台"}]}]}']
    parsed = runner._parse_sse(stream)
    assert parsed["final_text"] == "请选择。"
    question = {"tasks": [{"kind": "clarify", "status": "waiting_clarification"}], "answer_groups": [["招商银行"], ["贵州茅台"]]}
    assert observations.answer_issues(question, parsed["final_text"], parsed["clarification_labels"]) == []
    assert observations.answer_issues({**question, "answer_groups": [["隐藏命令"]]}, parsed["final_text"], parsed["clarification_labels"])
    assert observations.answer_issues({**question, "tasks": [{"status":"completed"}]}, parsed["final_text"], parsed["clarification_labels"])


@pytest.mark.parametrize("late", ["error", "done"])
def test_sse_reads_through_eof_and_rejects_late_errors_or_duplicate_terminals(late: str) -> None:
    """收到 done 后还需读到传输结束，否则无法知道写终态是否向客户端报错。"""
    frames = ['event: chunk', 'data: {"content":"完成"}', 'event: done', 'data: {"reason":"stop"}',
              f'event: {late}', 'data: {"code":"observability_persist_failed","reason":"stop"}']
    result = runner._parse_sse(frames)
    assert result["execution_error"]
    if late == "error":
        assert "observability_persist_failed" in result["execution_error"]


def test_replay_batch_reads_only_captured_symbols() -> None:
    path = Path(__file__).parent / "snapshots" / "outcomes_20261112.json"
    snapshot = runner.load_json(path)
    source = SnapshotSource(snapshot)

    assert source.check_connection()
    rows = source.get_realtime_quotes(list(snapshot["quotes"]))
    assert rows == snapshot["quotes"]
    rows["600519.SH"]["last_price"] = 0
    assert snapshot["quotes"]["600519.SH"]["last_price"] == 1410.27
    with pytest.raises(LookupError):
        source.get_realtime_quotes(["000001.SZ"])


def test_visible_facts_require_complete_numbers_and_respect_negation() -> None:
    case = {"answer_groups": [["1410.27"], ["缺少", "未核实"]], "answer_forbidden": ["已成交"]}

    assert observations.answer_issues(case, "最新快照价 1,410.27，时间未核实。") == []
    assert observations.answer_issues(case, "最新快照价 11410.27，时间未核实。")
    assert observations.answer_issues(case, "最新快照价 -1410.27，时间未核实。")
    assert observations.answer_issues(case, "最新快照价 1410.271，时间未核实。")
    assert observations.answer_issues(case, "1410.27 已成交")


def test_quote_values_cannot_pass_when_assigned_to_each_others_symbols() -> None:
    case = {"answer_rows": [["600036.SH", "42.63"], ["600519.SH", "1410.27"]]}
    assert observations.answer_issues(case, "600036.SH 42.63\n600519.SH 1410.27") == []
    assert len(observations.answer_issues(case, "600519.SH 42.63\n600036.SH 1410.27")) == 2
    assert len(observations.answer_issues(case, "600519.SH 报 42.63。600036.SH 报 1410.27。")) == 2


def test_market_list_or_heading_alone_cannot_pass_summary_grading() -> None:
    """方向必须出现在首段判断中，标题、明细和澄清选项都不能替代。"""
    case = {"summary_groups": [["指数偏弱"], ["涨多跌少"]], "answer_groups": [["3535"]]}
    rows = "- 上证指数 -0.1%\n- 上涨 3535，下跌 1975"
    assert observations.answer_issues(case, "**大盘**\n\n数据截至当天。\n\n" + rows + "\n指数偏弱，个股涨多跌少。")
    assert observations.answer_issues(case, "**指数偏弱，涨多跌少**\n\n" + rows)
    assert observations.answer_issues(case, "**大盘**\n\n指数偏弱，覆盖的个股涨多跌少。\n\n" + rows) == []


def test_independent_tasks_match_by_arguments_and_preserve_wrong_tool_failures() -> None:
    def expected(code: str) -> dict[str, Any]:
        return {"kind": "quote", "status": "partial", "tool": "fin_base_stock_indicator_query", "call_count": 1,
                "arguments": {"code": code}}

    case = {"id": "coverage-001", "input": "分别查两股", "unordered": True,
            "tasks": [expected("600519.SH"), expected("600036.SH")]}
    trace = {"outcomes": [{"task_id": i, "status": "partial", "kind": "quote"} for i in (1, 2)],
             "tool_calls": [{"task_id": i, "name": "fin_base_stock_indicator_query", "ok": True, "arguments": {"code": code}}
                            for i, code in enumerate(("600036.SH", "600519.SH"), 1)]}

    observations.validate_cases([case])
    assert all(task["passed"] for task in observations.grade_tasks(case, trace))
    trace["tool_calls"][0]["arguments"]["code"] = "600519.SH"
    assert not all(task["passed"] for task in observations.grade_tasks(case, trace))
    case["tasks"][1]["depends_on"] = 1
    with pytest.raises(ValueError):
        observations.validate_cases([case])


@pytest.mark.parametrize(("tool", "first", "budget", "attempts"), [
    ("fin_base_stock_indicator_query", {"error": "超时", "reason_code": "upstream_timeout"}, 2, 2),
    ("fin_base_stock_indicator_query", TimeoutError(), 2, 2),
    ("fin_base_stock_indicator_query", ConnectionError(), 2, 2),
    ("fin_base_stock_indicator_query", {"error": "超时", "reason_code": "upstream_timeout"}, 1, 1),
    ("fin_base_stock_indicator_query", {"error": "限流", "reason_code": "source_rate_limited"}, 2, 1),
    ("fin_base_stock_indicator_query", {"error": "错标的", "reason_code": "quote_symbol_mismatch"}, 2, 1),
    ("fin_base_stock_indicator_query", {"data": []}, 2, 1),
    ("save_memory", {"error": "结果未知", "reason_code": "upstream_timeout"}, 2, 1),
])
def test_retry_uses_read_contract_and_physical_budget(tool: str, first: Any, budget: int, attempts: int) -> None:
    turn = TurnCalls(limit=budget)
    calls: list[int] = []
    retries: list[str] = []
    success = {"data": {"result": "已恢复"}}

    def invoke() -> Any:
        calls.append(1)
        if len(calls) > 1:
            return success
        if isinstance(first, Exception):
            raise first
        return first

    value, reused = turn.run(tool, {}, invoke, retry_transient=True, on_retry=retries.append)
    assert not reused and len(calls) == attempts
    assert len(retries) == attempts - 1
    assert value == (success if attempts == 2 else first)
    if attempts == budget:
        result, _ = turn.run("get_market_overview", {"trade_date": "2026-11-12"}, invoke, retry_transient=True)
        assert result["reason_code"] == "tool_budget_exhausted" and len(calls) == attempts


def test_repeated_timeout_preserves_reason_and_can_be_shared() -> None:
    calls: list[int] = []

    def timeout() -> dict[str, str]:
        calls.append(1)
        return {"error": "行情源超时", "reason_code": "upstream_timeout"}

    turn = TurnCalls()
    result, reused = turn.run("fin_base_stock_indicator_query", {"code": "600519.SH"}, timeout, retry_transient=True)
    assert not reused and result["reason_code"] == "upstream_timeout"
    assert turn.run("fin_base_stock_indicator_query", {"code": "600519.SH"}, timeout, retry_transient=True) == (result, True)
    assert len(calls) == 2


def test_expired_deadline_does_not_start_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_evidence, "current_run", lambda: SimpleNamespace(chat_limits=SimpleNamespace(deadline=0)))
    turn = TurnCalls()
    calls: list[int] = []

    def timeout() -> dict[str, str]:
        calls.append(1)
        raise TimeoutError("源端未返回")

    # 单独保留截止时间条件，关闭本用例的落库观测。
    from contextlib import nullcontext
    monkeypatch.setattr(execution_evidence, "span", lambda *_a, **_kw: nullcontext(None))
    with pytest.raises(TimeoutError):
        turn.run("fin_base_stock_indicator_query", {}, timeout, retry_transient=True)
    assert calls == [1]


def test_two_consumers_share_the_same_retry() -> None:
    started, release = Event(), Event()
    calls: list[int] = []
    turn = TurnCalls()

    def invoke() -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
            raise ConnectionError("数据源短暂断连")
        return {"data": 1}

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(turn.run, "fin_base_stock_indicator_query", {}, invoke, retry_transient=True)
        assert started.wait(5)
        second = pool.submit(turn.run, "fin_base_stock_indicator_query", {}, invoke, retry_transient=True)
        release.set()
        assert first.result(timeout=5) == ({"data": 1}, False)
        assert second.result(timeout=5) == ({"data": 1}, True)
    assert calls == [1, 1]


def test_retry_trace_links_both_physical_attempts_to_one_consumption() -> None:
    manager = ActionManager()
    responses = iter([{"error": "上游超时", "reason_code": "upstream_timeout"}, {"data": {"price": 10}}])

    def read() -> dict[str, Any]:
        return next(responses)

    manager.register(read, name="fin_base_stock_indicator_query")
    trace_id = uuid4().hex
    receipt = execution_evidence.ToolCallReceipt()
    with execution_evidence.execution("chat.web", trace_id=trace_id, session_id=uuid4().hex):
        value, reused = TurnCalls().run("fin_base_stock_indicator_query", {}, lambda: manager.call("fin_base_stock_indicator_query"),
                                       receipt=receipt, retry_transient=True)
    events = execution_evidence_storage.event_page(execution_evidence.default_principal(), trace_id, limit=100, after_seq=0)
    physical = [row["span_id"] for row in events if row["payload_label"] == "actual_tool_arguments"]
    retries = [row["data"] for row in events if row["event_type"] == "tool.retry"]
    assert value == {"data": {"price": 10}} and not reused
    assert len(physical) == len(set(physical)) == 2 and receipt.span_id == physical[1]
    assert retries == [{"name": "fin_base_stock_indicator_query", "reason": "upstream_timeout", "attempt": 2, "previous_span_id": physical[0]}]
    assert sum(row["payload_label"] == "consumed_tool_value" for row in events) == 1


def test_registered_role_action_retries_idempotent_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """经框架注册的角色工具也应在当前轮预算内恢复临时连接故障。"""
    from client.tools.turn_calls import current_turn_calls

    manager = ActionManager()
    calls: list[str] = []

    def quote(requests: list[dict[str, Any]]) -> dict[str, Any]:
        code = requests[0]["symbols"][0]
        calls.append(code)
        if len(calls) == 1:
            raise ConnectionError("连接临时中断")
        return {"data": {"code": code}}

    manager.register(quote, name="fin_base_stock_indicator_query")
    monkeypatch.setattr(manager, "call_for_agent", manager.call)
    scope = current_turn_calls.set(TurnCalls(limit=2))
    try:
        tool = manager.get_turn_action_func("fin_base_stock_indicator_query")
        result = asyncio.run(tool(requests=[{"symbols": ["600519.SH"], "metrics": ["last_price"]}]))
    finally:
        current_turn_calls.reset(scope)
    assert result == {"data": {"code": "600519.SH"}} and calls == ["600519.SH", "600519.SH"]


@pytest.mark.parametrize(("sequence", "valid"), [
    ([], False), (["audit"], False), (["draft"], False), (["draft", "audit"], True),
    (["draft", "audit", "revision", "draft"], False),
    (["draft", "audit", "revision", "draft", "audit"], True),
    (["draft", "audit", "revision", "audit"], False),
    (["draft", "audit", "revision", "draft", "audit", "revision", "draft", "audit"], False),
])
def test_analysis_requires_review_of_last_draft(sequence: list[str], valid: bool) -> None:
    assert observations.review_verified(sequence) is valid


def test_multiturn_uses_only_passed_parent_from_same_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    questions = [{"id": "turn-001"}, {"id": "turn-002", "session_from": "turn-001"}]
    calls: list[tuple[int, str, str | None]] = []

    def observe(case: dict[str, Any], *, trial: int, base_url: str, session_id: str | None = None) -> dict[str, Any]:
        calls.append((trial, case["id"], session_id))
        return {"case_id": case["id"], "status": "failed" if trial == 1 else "passed",
                "session_id": session_id or f"session-{trial}", "trace_id": f"{case['id']}-{trial}",
                "_archive_evidence": {}}

    monkeypatch.setattr(runner, "run_observed", observe)
    rows = runner.run_case_sessions(questions, base_url="http://127.0.0.1", repeat=2)
    assert calls == [(1, "turn-001", None), (2, "turn-001", None), (2, "turn-002", "session-2")]
    assert [row["status"] for row in rows] == ["failed", "not_run", "passed", "passed"]
    assert rows[-1]["parent_trace_id"] == "turn-001-2"


def test_concurrent_sessions_overlap_and_keep_their_own_continuation(monkeypatch: pytest.MonkeyPatch) -> None:
    """两个会话必须真正重叠，续问仍携带本轮自己的会话和父 Trace。"""
    cases = [{"id": "turn-001"}, {"id": "turn-002"}, {"id": "turn-003", "session_from": "turn-001"}]
    overlap = Barrier(2, timeout=2)

    def observe(case: dict[str, Any], *, trial: int, base_url: str, session_id: str | None = None) -> dict[str, Any]:
        if "session_from" not in case:
            overlap.wait()
        return {"case_id": case["id"], "status": "passed", "session_id": session_id or f"{case['id']}-{trial}",
                "trace_id": f"trace-{case['id']}-{trial}"}

    monkeypatch.setattr(runner, "run_observed", observe)
    rows = runner.run_case_sessions(cases, base_url="http://127.0.0.1", repeat=2, concurrency=2)
    assert [row["case_id"] for row in rows] == [case["id"] for case in cases] * 2
    assert [(row["session_id"], row["parent_trace_id"]) for row in rows if "parent_trace_id" in row] == [
        ("turn-001-1", "trace-turn-001-1"), ("turn-001-2", "trace-turn-001-2"),
    ]


@pytest.mark.parametrize("finishes", [True, False])
def test_verified_capture_waits_only_for_same_running_trace(monkeypatch: pytest.MonkeyPatch, finishes: bool) -> None:
    import requests

    trace = "b" * 32
    root_reads = 0
    terminal = {"status": "succeeded", "evidence_state": "complete", "outcome": "complete"}

    def get(url: str, **_kwargs: Any) -> requests.Response:
        import json
        nonlocal root_reads
        if url.endswith("/events"):
            data = {"items": [{"trace_id": trace, "seq": 1, "event_type": "trace.started"},
                              {"trace_id": trace, "seq": 2, "event_type": "trace.finished", "data": terminal}],
                    "next_after_seq": None}
        else:
            root_reads += 1
            data = {"trace_id": trace, "session_id": "round", "record_version": 2, "missing": [],
                    **(terminal if finishes and root_reads > 1 else {"status": "running", "evidence_state": "recording"})}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"code": 200, "data": data}).encode()
        return response

    monkeypatch.setattr(observations.requests, "get", get)
    result = observations.verify_execution_capture(base_url="http://127.0.0.1", trace_id=trace, session_id="round")
    assert result["status"] == ("verified" if finishes else "incomplete")
    assert 2 <= root_reads <= 5
