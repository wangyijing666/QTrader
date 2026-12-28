"""Spec 113 核心证据提交和派发许可的 MySQL 集成回归。"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event, Thread, current_thread
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from client.services.db_pool import execute_query, execute_write


@pytest.fixture
def trace_ids() -> Iterator[list[str]]:
    """只清理本用例创建的执行根及其从属记录。"""
    ids = [uuid4().hex, uuid4().hex]
    yield ids
    execute_write("DELETE FROM agent_trace_run WHERE trace_id IN (%s,%s)", tuple(ids))


@pytest.mark.integration
@pytest.mark.parametrize("event_type", ["trace.started", "chat.input", "trace.finished"])
@pytest.mark.parametrize("lost", [False, True], ids=["late-ack", "lost-ack"])
def test_committed_event_survives_missing_ack(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str], event_type: str, lost: bool,
) -> None:
    """独立连接能读到对应事件时，原工作线程的迟到或丢失回执不能重做业务。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    original_write, original_create = storage.write_event, storage.create_trace
    release = Event()
    attempts: list[str] = []
    dispatches: list[str] = []
    storage.ensure_schema(deadline=monotonic() + 5)
    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(persist_timeout_ms=350))

    def delay(receipt: storage.Receipt) -> storage.Receipt:
        if lost:
            raise ConnectionResetError("提交后回执连接断开")
        assert release.wait(8), "回查仍依赖原写入线程"
        return receipt

    def create(fields: dict[str, Any], event_id: str, **kwargs: Any) -> storage.Receipt:
        attempts.append("trace.started")
        receipt = original_create(fields, event_id, **kwargs)
        return delay(receipt) if event_type == "trace.started" else receipt

    def write(trace: str, principal: str, kind: str, **kwargs: Any) -> storage.Receipt:
        attempts.append(kind)
        receipt = original_write(trace, principal, kind, **kwargs)
        return delay(receipt) if kind == event_type else receipt

    monkeypatch.setattr(storage, "create_trace", create)
    monkeypatch.setattr(storage, "write_event", write)
    try:
        with evidence.execution("test", trace_id=trace_id) as run:
            payload_id = evidence.record("chat.input", "原始输入", label="input")
            dispatches.append("已派发")
        state = storage.read_trace(run.principal, trace_id)
        assert (state["status"], state["evidence_state"], state["missing"]) == ("succeeded", "complete", [])
        assert storage.read_chunk(run.principal, trace_id, payload_id, 0)["text"] == "原始输入"
        assert attempts == ["trace.started", "chat.input", "trace.finished"]
        assert dispatches == ["已派发"]
    finally:
        release.set()


@pytest.mark.integration
def test_heartbeat_skips_a_locked_trace_without_delaying_others(trace_ids: list[str]) -> None:
    """在 MySQL 持有一条执行根的真实行锁，同行心跳仍能提交，释放后再补上该执行的心跳。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    free, busy = sorted(trace_ids)
    with evidence.execution("test", trace_id=free) as run, evidence.execution("test", trace_id=busy):
        initial = storage.read_trace(run.principal, busy)
        instance = execute_query("SELECT process_instance FROM agent_trace_run WHERE trace_id=%s", (busy,))[0]["process_instance"]
        free_before = storage.read_trace(run.principal, free)["heartbeat_at"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            conn = storage.get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT trace_id FROM agent_trace_run WHERE trace_id=%s FOR UPDATE", (busy,))
                    assert cur.fetchone() == (busy,)
                checked = pool.submit(storage.heartbeat_traces, instance, (free, busy),
                                      deadline=monotonic() + 5)
                checked.result(timeout=1.5)
                assert storage.read_trace(run.principal, free)["heartbeat_at"] > free_before
                assert storage.read_trace(run.principal, busy)["heartbeat_at"] == initial["heartbeat_at"]
            finally:
                conn.rollback()
                conn.close()
        storage.heartbeat_traces(instance, (busy,), deadline=monotonic() + 5)
        assert storage.read_trace(run.principal, busy)["heartbeat_at"] > initial["heartbeat_at"]


@pytest.mark.integration
def test_uncommitted_input_cannot_grant_dispatch(monkeypatch: pytest.MonkeyPatch, trace_ids: list[str]) -> None:
    """在真实事件 INSERT 前阻塞，原时限过后必须回滚且不发放工具许可。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    release, exited = Event(), Event()
    append = storage._append_event
    trace_id = trace_ids[0]
    dispatches: list[str] = []
    with pytest.raises(evidence.EvidenceError):
        with evidence.execution("test", trace_id=trace_id) as run:
            monkeypatch.setattr(run, "config", evidence.CaptureConfig(persist_timeout_ms=200, commit_confirmation_ms=180))

            def hold(*args: Any, **kwargs: Any) -> storage.Receipt:
                if args[3] != "chat.input":
                    return append(*args, **kwargs)
                try:
                    assert release.wait(5)
                    return append(*args, **kwargs)
                finally:
                    exited.set()

            monkeypatch.setattr(storage, "_append_event", hold)
            try:
                evidence.record("chat.input", "不应提交", label="input")
                dispatches.append("已派发")
            finally:
                release.set()
                assert exited.wait(5)
    assert dispatches == []
    assert storage.read_trace(run.principal, trace_id)["evidence_state"] == "failed"
    assert [e["event_type"] for e in storage.event_page(run.principal, trace_id, limit=10, after_seq=0)] == [
        "trace.started", "trace.finished",
    ]


@pytest.mark.integration
def test_definite_precommit_deadline_retries_only_the_original_evidence(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """第一次 INSERT 后跨过写时限，真实回滚后用原事件和正文编号重试一次。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    attempts: list[tuple[str, str]] = []
    dispatches: list[str] = []
    append = storage._append_event
    with evidence.execution("test", trace_id=trace_ids[0]) as run:
        run.config = evidence.CaptureConfig(persist_timeout_ms=200, commit_confirmation_ms=1000)

        def hold(*args: Any, **kwargs: Any) -> storage.Receipt:
            receipt = append(*args, **kwargs)
            if args[3] == "chat.input":
                attempts.append((args[2], args[6]))
                if len(attempts) == 1:
                    sleep(0.25)
            return receipt

        monkeypatch.setattr(storage, "_append_event", hold)
        evidence.record("chat.input", "相同输入", label="input")
        dispatches.append("已派发")
    assert len(attempts) == 2 and attempts[0] == attempts[1] and dispatches == ["已派发"]
    events = storage.event_page(run.principal, run.trace_id, limit=10, after_seq=0)
    assert [row["event_type"] for row in events] == ["trace.started", "chat.input", "trace.finished"]
    assert storage.read_trace(run.principal, run.trace_id)["evidence_state"] == "complete"


@pytest.mark.integration
@pytest.mark.parametrize("rollback", [False, True], ids=["unresolved-terminal", "rolled-back-input"])
def test_confirmation_at_mysql_commit_boundary(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str], rollback: bool,
) -> None:
    """让原连接持有未提交记录，核实真回滚或超出双时限均不会误发许可或重写终态。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    release, ended, entered = Event(), Event(), Event()
    attempts: list[str] = []
    dispatched: list[str] = []
    raw_get, real_write = storage.get_conn, storage.write_event
    kind = "chat.input" if rollback else "trace.finished"

    def write(trace: str, principal: str, event: str, **kwargs: Any) -> storage.Receipt:
        attempts.append(event)
        return real_write(trace, principal, event, **kwargs)

    class Connection:
        def __init__(self) -> None:
            self.conn = raw_get()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.conn, name)

        def commit(self) -> None:
            if entered.is_set() or not current_thread().name.startswith("agent-evidence_"):
                self.conn.commit()
                return
            entered.set()
            try:
                if rollback:
                    self.conn.rollback()
                    raise ConnectionResetError("原连接实际回滚")
                assert release.wait(5)
                self.conn.commit()
            finally:
                ended.set()

    try:
        with pytest.raises(evidence.EvidenceError):
            with evidence.execution("test", trace_id=trace_ids[0]) as run:
                run.config = evidence.CaptureConfig(persist_timeout_ms=250, commit_confirmation_ms=300)
                monkeypatch.setattr(storage, "write_event", write)
                monkeypatch.setattr(storage, "get_conn", Connection)
                started = monotonic()
                if rollback:
                    evidence.record(kind, "必须回滚", label="input")
                else:
                    run.finish()
                dispatched.append(kind)
        assert entered.is_set() and not dispatched
        if not rollback:
            assert 0.49 <= monotonic() - started < 2.5
            assert attempts == [kind]
            assert run._failure == "commit_unconfirmed"
    finally:
        release.set()
        assert ended.wait(5)
    state = storage.read_trace(run.principal, trace_ids[0])
    assert state["evidence_state"] == ("failed" if rollback else "complete")
    assert [e["event_type"] for e in storage.event_page(run.principal, trace_ids[0], limit=10, after_seq=0)] == [
        "trace.started", "trace.finished",
    ]


@pytest.mark.integration
def test_readback_checks_the_original_receipt_identity(trace_ids: list[str]) -> None:
    """同一事件的其他主体、Trace、事件编号、序号和正文均不能取得收据。"""
    from dataclasses import replace
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    event_id = uuid4().hex
    with evidence.execution("test", trace_id=trace_ids[0]) as run:
        receipt = run._write("chat.input", value="原始正文", label="input", event_id=event_id)
    commit = storage.EventCommit(run.trace_id, run.principal, event_id, receipt)
    assert commit.read_committed(monotonic() + 2) == receipt
    for other in [replace(commit, trace_id=trace_ids[1]), replace(commit, principal="another"),
                  replace(commit, event_id=uuid4().hex), replace(commit, candidate=replace(receipt, seq=receipt.seq + 1)),
                  replace(commit, candidate=replace(receipt, payload_id=uuid4().hex))]:
        with pytest.raises(storage.EvidenceNotFound):
            other.read_committed(monotonic() + 2)


@pytest.mark.integration
def test_readback_retries_a_real_row_lock_on_a_fresh_transaction(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """第三条连接短暂占用事件行，解锁后仍只读回原始收据。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    event_id = uuid4().hex
    with evidence.execution("test", trace_id=trace_ids[0]) as run:
        receipt = run._write("chat.input", value="回查锁冲突", label="input", event_id=event_id)
    commit = storage.EventCommit(run.trace_id, run.principal, event_id, receipt)
    conflict = Event()
    query = storage.execute_query

    def observe(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        try:
            return query(sql, params)
        except storage.OperationalError as error:
            if error.args[0] == 3572:
                conflict.set()
            raise

    monkeypatch.setattr(storage, "execute_query", observe)
    conn = storage.get_conn()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT seq FROM agent_trace_event WHERE seq=%s FOR UPDATE", (receipt.seq,))
                assert cur.fetchone() == (receipt.seq,)
            pending = pool.submit(commit.read_committed, monotonic() + 3)
            assert conflict.wait(2)
        finally:
            conn.rollback()
            conn.close()
        assert pending.result(timeout=2) == receipt


@pytest.mark.integration
def test_input_is_committed_before_dispatch_and_output_before_consumer(trace_ids: list[str]) -> None:
    """用独立连接确认输入和输出已提交，并核对三种终态。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    with evidence.execution("test", trace_id=trace_id, session_id="spec113-test") as run:
        with evidence.span("tool", "market_snapshot", inputs={"code": "600519.SH"}) as call:
            assert call is not None
            rows = execute_query(
                "SELECT event_type FROM agent_trace_event WHERE trace_id=%s AND span_id=%s ORDER BY seq",
                (trace_id, call.span_id),
            )
            assert rows == [{"event_type": "span.started"}]
            payload_id = call.finish({"data": "中文正文"}, label="raw_result")
            payload = storage.read_chunk(run.principal, trace_id, payload_id, 0)
            assert payload["text"] == '{"data":"中文正文"}'
            assert payload["next_chunk"] is None
        run.finish(outcome="no_data")

    row = execute_query(
        "SELECT status, outcome, evidence_state, record_version FROM agent_trace_run WHERE trace_id=%s",
        (trace_id,),
    )[0]
    assert row == {"status": "succeeded", "outcome": "no_data", "evidence_state": "complete", "record_version": 2}


@pytest.mark.integration
def test_failed_output_closes_trace_gate_without_losing_committed_input(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """同名在途调用可归档其实际返回，故障后禁止消费结果或授予新许可。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    entered = Event()
    receive = Event()
    sibling_ids: list[str] = []

    def finish_in_flight() -> None:
        with pytest.raises(evidence.EvidenceError, match="observability_persist_failed"):
            with evidence.span("tool", "同时查询", inputs={"query": "第二项"}) as sibling:
                assert sibling is not None
                sibling_ids.append(sibling.span_id)
                entered.set()
                assert receive.wait(timeout=5)
                sibling.finish({"result": "在途返回"}, label="raw_result")
                pytest.fail("故障后不得把在途返回交给新消费者")

    with pytest.raises(evidence.EvidenceError, match="observability_persist_failed"):
        with evidence.execution("test", trace_id=trace_id) as run:
            sibling_context = copy_context()
            with ThreadPoolExecutor(max_workers=1) as executor:
                sibling_task = executor.submit(sibling_context.run, finish_in_flight)
                try:
                    assert entered.wait(timeout=5)
                    with pytest.raises(evidence.EvidenceError, match="observability_persist_failed"):
                        with evidence.span("tool", "同时查询", inputs={"query": "第一项"}) as first:
                            assert first is not None
                            with monkeypatch.context() as context:
                                def broken(*_args: object, **_kwargs: object) -> None:
                                    raise OSError("提交连接中断")

                                context.setattr(storage, "write_event", broken)
                                first.finish({"result": "提交失败"}, label="raw_result")
                    with pytest.raises(evidence.EvidenceError, match="observability_persist_failed"):
                        with evidence.span("tool", "故障后不能派发", inputs={}):
                            pytest.fail("关闭许可后仍发起了工具执行")
                finally:
                    receive.set()
                sibling_task.result(timeout=5)

    siblings = storage.span_page(run.principal, trace_id, limit=10)
    assert len(siblings) == 2 and {row["name"] for row in siblings} == {"同时查询"}
    known = next(row for row in siblings if row["span_id"] == sibling_ids[0])
    missing = next(row for row in siblings if row["span_id"] != sibling_ids[0])
    assert storage.read_chunk(run.principal, trace_id, missing["input_payload_id"], 0)["text"] == '{"query":"第一项"}'
    assert missing["status"] == "interrupted" and missing["output_payload_id"] is None
    assert known["status"] == "succeeded"
    assert storage.read_chunk(run.principal, trace_id, known["output_payload_id"], 0)["text"] == '{"result":"在途返回"}'
    root = storage.read_trace(run.principal, trace_id)
    assert root["status"] == "failed" and root["evidence_state"] == "failed"
    assert root["calls"]["tool_executions"] == root["calls"]["tool_executions_unconfirmed"] == 1
    assert any(row.get("span_id") == missing["span_id"] and known["span_id"] in row.get("in_flight", [])
               for row in root["missing"])


@pytest.mark.integration
def test_body_page_preserves_utf8_and_checks_chunk_integrity(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """分块边界完整保留文字，对损坏正文返回错误而非空结果。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage
    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(payload_chunk_bytes=8))
    trace_id = trace_ids[0]
    with evidence.execution("test", trace_id=trace_id) as run:
        payload_id = evidence.record("context.prepared", "甲乙丙丁戊己", label="final_context")
        assert payload_id
    first = storage.read_chunk(run.principal, trace_id, payload_id, 0)
    assert first["text"] == "甲乙"
    assert first["next_chunk"] == 1
    assert storage.read_chunk(run.principal, trace_id, payload_id, 1)["text"] == "丙丁"
    execute_write(
        "UPDATE agent_trace_payload_chunk SET body=%s WHERE payload_id=%s AND chunk_index=1",
        ("丙丙".encode(), payload_id),
    )
    with pytest.raises(storage.CorruptPayload):
        storage.read_chunk(run.principal, trace_id, payload_id, 1)


@pytest.mark.integration
def test_cross_trace_payload_requires_local_reference_and_same_principal(trace_ids: list[str]) -> None:
    """跨执行消费通过本执行中的正文引用读取，不接受其他执行的裸正文标识。"""
    from client.infra.evidence_payload import event_data
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    with evidence.execution("test", trace_id=trace_ids[0]) as source:
        body_id = evidence.record("tool.result", "可复用结果", label="raw_result")
        assert body_id
    with evidence.execution("test", trace_id=trace_ids[1]) as target:
        # 标识中的连续数字不能破坏引用，同样的自由文本仍要脱敏。
        token = "13900001111a4abc8abcabcdefabcdef"
        for key in ("reference_payload_id", "framework_payload_id", "raw_tool_payload_id",
                    "consumed_payload_id", "tool_budget_payload_id", "raw_tool_span_id", "consumption_span_id"):
            cleaned = event_data({key: token, "message": token}, ())
            assert cleaned[key] == token and cleaned["message"] != token
            assert event_data({key: token[:11]}, ())[key] != token[:11]
        reference_id = target.reference_payload(source.trace_id, body_id, "cached_result")
        linked = storage.read_chunk(target.principal, target.trace_id, reference_id, 0)
        assert linked["text"] == "可复用结果" and linked["source_trace_id"] == source.trace_id
        with pytest.raises(storage.EvidenceAccessError):
            storage.read_chunk(target.principal, target.trace_id, body_id, 0)
        with pytest.raises(storage.EvidenceAccessError):
            storage.read_chunk("a" * 64, target.trace_id, reference_id, 0)


@pytest.mark.integration
def test_direct_http_commit_precedes_wire_and_parser(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """真实回环请求与独立 MySQL 连接证明收发边界和失败重试链。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage
    from client.services import llm_client, resilience

    trace_id = trace_ids[0]
    principal = evidence.default_principal()
    observed_requests: list[tuple[bytes, bytes]] = []
    observed_responses: list[tuple[bytes, bytes]] = []
    invalid = b'{"broken":'
    limited = (
        b'{ "id":"probe-local-2", "choices":[{"message":{"content":"OK"},'
        b'"finish_reason":"length"}],"usage":{"prompt_tokens":15,"completion_tokens":3} }'
    )

    def committed(label: str) -> bytes:
        rows = execute_query(
            "SELECT p.payload_id FROM agent_trace_event e JOIN agent_trace_payload p "
            "ON p.payload_id=e.payload_id WHERE e.trace_id=%s AND p.label=%s ORDER BY e.seq DESC LIMIT 1",
            (trace_id, label),
        )
        if not rows:
            return b""
        return storage.read_chunk(principal, trace_id, rows[0]["payload_id"], 0)["text"].encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            request = self.rfile.read(int(self.headers["Content-Length"]))
            observed_requests.append((request, committed("actual_http_request")))
            body = invalid if len(observed_requests) == 1 else limited
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    parse = httpx.Response.json

    def check_before_parse(response: httpx.Response) -> object:
        observed_responses.append((response.content, committed("raw_http_response")))
        return parse(response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(llm_client, "_model_config", lambda: {
            "api_key": "local-probe-credential", "model_name": "local-probe",
            "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
        })
        monkeypatch.setattr(resilience, "llm_retry_settings", lambda: (1, 0))
        monkeypatch.setattr(httpx.Response, "json", check_before_parse)
        with evidence.execution("test", trace_id=trace_id):
            assert llm_client.call_llm("系统", "问题", timeout=5) == "OK"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert len(observed_requests) == 2
    assert all(sent and sent == saved for sent, saved in observed_requests)
    assert observed_responses == [(invalid, invalid), (limited, limited)]
    attempts = execute_query(
        "SELECT logical_request_id, attempt_index, response_id FROM agent_trace_span "
        "WHERE trace_id=%s AND kind='model_attempt' ORDER BY attempt_index", (trace_id,),
    )
    assert [item["attempt_index"] for item in attempts] == [1, 2]
    assert attempts[0]["logical_request_id"] == attempts[1]["logical_request_id"]
    assert attempts[1]["response_id"] == "probe-local-2"
    results = execute_query(
        "SELECT p.producer_complete FROM agent_trace_event e JOIN agent_trace_payload p ON p.payload_id=e.payload_id "
        "WHERE e.trace_id=%s AND p.label='raw_http_response' ORDER BY e.seq", (trace_id,),
    )
    assert results == [{"producer_complete": None}, {"producer_complete": 0}]
    stages = [row["event_type"] for row in execute_query(
        "SELECT event_type FROM agent_trace_event WHERE trace_id=%s ORDER BY seq", (trace_id,),
    )]
    assert stages.index("model.parse.failed") < stages.index("model.parsed") < stages.index("model.validated")


@pytest.mark.integration
def test_model_attempt_fingerprints_reference_the_archived_request_versions(trace_ids: list[str]) -> None:
    """供应商收到请求前已有脱敏的版本摘要，第二次调用不会改写第一次。"""
    from client.infra import execution_evidence as evidence
    from client.infra.model_evidence import post_json
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    principal = evidence.default_principal()
    credential = "spec113-request-secret-only-for-test"
    requests: list[bytes] = []
    snapshots: list[dict[str, Any]] = []

    def digest(value: Any) -> str:
        """按约定的稳定 JSON 编码独立计算内容指纹。"""
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return sha256(encoded).hexdigest()

    def provider(request: httpx.Request) -> httpx.Response:
        """读取供应商接收同一次请求前已提交的证据。"""
        requests.append(request.content)
        events = storage.event_page(principal, trace_id, limit=20, after_seq=0)
        snapshots.append([row for row in events if row["event_type"] == "span.started"][-1])
        version = {"model_version": "build-2026-11-18", "system_fingerprint": "fp_provider_a"} if len(requests) == 1 else {}
        return httpx.Response(200, json={
            "id": f"reply-{len(requests)}", "model": f"resolved-model-{len(requests)}", **version,
            "choices": [{"message": {"content": "结果"}, "finish_reason": "stop"}],
        })

    with evidence.execution("test.model_versions", trace_id=trace_id), httpx.Client(
        transport=httpx.MockTransport(provider),
    ) as client:
        for index, field in enumerate(("answer", "explanation"), 1):
            response, attempt = post_json(
                client, "http://127.0.0.1:10001/v1/chat/completions",
                headers={"Authorization": f"Bearer {credential}"},
                body={
                    "model": f"requested-model-{index}",
                    "messages": [
                        {"role": "system", "content": f"规则 {index} {credential}"},
                        {"role": "developer", "content": f"业务版本 {index}"},
                        {"role": "user", "content": "请给出结构化答复"},
                    ],
                    "response_format": {"type": "json_schema", "json_schema": {
                        "name": "result", "strict": True, "schema": {
                            "type": "object", "properties": {field: {"type": "string"}}, "required": [field],
                        },
                    }},
                    "tools": [{"type": "function", "function": {"name": f"lookup_{index}", "description": credential}}],
                },
                name="test.model_versions", logical_request_id=uuid4().hex,
            )
            assert response.status_code == 200 and attempt is not None

    events = storage.event_page(principal, trace_id, limit=20, after_seq=0)
    starts = [row for row in events if row["event_type"] == "span.started"]
    ends = [row for row in events if row["event_type"] == "span.finished"]
    assert starts == snapshots and len(requests) == len(ends) == 2
    first, second = [row["data"]["request_snapshot"] for row in starts]
    assert first["model"] == "requested-model-1" and second["model"] == "requested-model-2"
    for row, snapshot, sent in zip(starts, (first, second), requests, strict=True):
        page = storage.read_chunk(principal, trace_id, row["payload_id"], 0)
        archived = page["text"]
        saved = json.loads(archived)
        assert credential.encode() in sent and credential not in archived
        assert snapshot["sha256"] == page["sha256"] == sha256(archived.encode("utf-8")).hexdigest()
        assert snapshot["sha256"] != sha256(sent).hexdigest()
        assert snapshot["messages"] == {"sha256": digest(saved["messages"]), "count": 3}
        assert snapshot["system_instructions"] == {"sha256": digest(saved["messages"][:2]), "count": 2}
        assert snapshot["response_format"] == "json_schema"
        assert snapshot["response_schema"] == {"sha256": digest(saved["response_format"]["json_schema"])}
        assert snapshot["tool_definitions"] == {"sha256": digest({"tools": saved["tools"]})}
        assert credential not in json.dumps(snapshot)
    for field in ("messages", "system_instructions", "response_schema", "tool_definitions"):
        assert first[field]["sha256"] != second[field]["sha256"]
    assert [item["data"]["response_model"] for item in ends] == ["resolved-model-1", "resolved-model-2"]
    assert [item["data"]["response_model_version"] for item in ends] == ["build-2026-11-18", None]
    assert [item["data"]["system_fingerprint"] for item in ends] == ["fp_provider_a", None]


@pytest.mark.integration
def test_history_evidence_tracks_excluded_projected_and_routing_window_messages(
    trace_ids: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """核对历史选择前后快照及实际路由的消费范围。"""
    from client.app.chat_evidence import select_session_history
    from client.infra import execution_evidence as evidence
    from client.services import chat_subtasks
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    session = f"history-{trace_id}"
    past = [{"role": "user", "content": f"历史 {index}"} for index in range(99)] + [
        {"role": "assistant", "content": "原始执行回复", "routing_text": "适合路由使用的摘要"},
        {"role": "assistant", "content": "失败回合原文", "execution_error": True},
        {"role": "tool", "content": "不进入对话的工具原文"},
        {"role": "user", "content": ""},
    ]
    consumed: list[dict[str, Any]] = []

    async def split(payload: dict[str, Any], *_args: Any, **_kwargs: Any) -> chat_subtasks.TurnPlanProposal:
        consumed.append(payload)
        return chat_subtasks.TurnPlanProposal.model_validate({"tasks": [
            {"kind": "direct", "question": "对照历史", "answer": "完成"},
        ]})

    monkeypatch.setattr(chat_subtasks, "_request", split)
    with evidence.execution("chat.web", trace_id=trace_id, session_id=session) as run:
        history = select_session_history(session, past)
        asyncio.run(chat_subtasks.plan_turn("对照历史", history, {}, [], session_id=session))

    events = storage.event_page(run.principal, trace_id, limit=35, after_seq=0)
    by_kind = {row["event_type"]: row for row in events}
    decision, selection = by_kind["context.history_decisions"], by_kind["context.history_selected"]
    assert decision["data"]["window_start"] == 3 and decision["data"]["history_limit"] == 100
    assert selection["data"]["source_payload_id"] == decision["payload_id"]
    rows = json.loads(storage.read_chunk(run.principal, trace_id, decision["payload_id"], 0)["text"])
    kept = json.loads(storage.read_chunk(run.principal, trace_id, selection["payload_id"], 0)["text"])
    assert len(rows) == 100 and len(kept) == 97 and kept == history
    assert rows[0]["message_index"] == 3 and kept[0] == {"role": "user", "content": "历史 3"}
    projected, failed, tool, empty = rows[-4:]
    assert projected["content_field"] == "routing_text" and projected["original_content"] == "原始执行回复"
    assert kept[projected["selected_index"]] == {"role": "assistant", "content": "适合路由使用的摘要"}
    assert (failed["reason"], failed["original_content"]) == ("failed_turn", "失败回合原文")
    assert (tool["reason"], tool["original_content"]) == ("non_conversational_role", "不进入对话的工具原文")
    assert empty["reason"] == "empty_message"
    assert consumed[0]["近期对话"] == kept[-6:]
    routing = by_kind["span.started"]["data"]
    assert routing["history_source"] == {"source_payload_id": selection["payload_id"]}
    assert (routing["history_seen"], routing["history_selected"], routing["history_start"]) == (97, 6, 91)


@pytest.mark.integration
def test_news_retry_and_validation_match_the_committed_articles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, trace_ids: list[str],
) -> None:
    """直连新闻精析回读逐次请求；只提交可解析且通过校验的文章。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage, news_analyzer as news

    origin = trace_ids[0]
    stock = "T" + origin[:16]
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        "model:\n  api_key: local-probe-key\n  base_url: http://127.0.0.1:80/v1\n  model_name: probe\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(news, "SETTINGS_PATH", settings)
    client = httpx.Client
    sent: list[bytes] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        if len(sent) == 1:
            raise httpx.ReadTimeout("回环超时", request=request)
        text = ('{"sentiment":"bullish","reason":"公告确认增长","summary":"研究结果"}'
                if len(sent) == 2 else "没有 JSON 正文")
        return httpx.Response(200, json={"choices": [
            {"message": {"content": text}, "finish_reason": "stop" if len(sent) == 2 else "length"},
        ]})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    execute_write(
        "INSERT INTO trade_stock_news (stock_code,news_type,title,source,created_at) VALUES "
        "(%s,'news','第一条测试新闻','Spec113',NOW()-INTERVAL 1 MINUTE),"
        "(%s,'news','第二条测试新闻','Spec113',NOW())", (stock, stock),
    )
    try:
        with evidence.execution("test", trace_id=origin):
            news.analyze_pending_for_stock(stock, origin_trace_id=origin)
        [run] = execute_query(
            "SELECT trace_id,outcome FROM agent_trace_run WHERE origin_trace_id=%s AND entrypoint='news.analyze'", (origin,),
        )
        assert run["outcome"] == "partial"
        trace_id = run["trace_id"]
        principal = evidence.default_principal()
        attempts = [row for row in storage.span_page(principal, trace_id, limit=100)
                    if row["kind"] == "model_attempt"]
        assert [(row["attempt_index"], row["response_presence"]) for row in attempts] == [
            (1, "not_received"), (2, "complete"), (1, "complete"),
        ]
        assert attempts[0]["logical_request_id"] == attempts[1]["logical_request_id"] != attempts[2]["logical_request_id"]
        captured = [storage.read_chunk(principal, trace_id, row["input_payload_id"], 0)["text"].encode("utf-8")
                    for row in attempts]
        assert captured == sent
        rows = execute_query(
            "SELECT id,summary,analyzed_at FROM trade_stock_news WHERE stock_code=%s ORDER BY created_at", (stock,),
        )
        assert rows[0]["summary"] == "研究结果" and rows[0]["analyzed_at"] is not None
        assert rows[1]["summary"] is None and rows[1]["analyzed_at"] is None
        events = storage.event_page(principal, trace_id, limit=100, after_seq=0)
        parse_error = next(row for row in events if row["event_type"] == "news.analysis.parse_failed")
        assert parse_error["data"]["source_payload_id"]
        receipt = next(row["payload_id"] for row in events if row["payload_label"] == "news_commit_receipt")
        assert json.loads(storage.read_chunk(principal, trace_id, receipt, 0)["text"]) == {
            "committed_row_ids": [rows[0]["id"]], "failed_row_ids": [rows[1]["id"]],
        }
    finally:
        execute_write("DELETE FROM trade_stock_news WHERE stock_code=%s", (stock,))
        execute_write("DELETE FROM agent_trace_run WHERE origin_trace_id=%s AND entrypoint='news.analyze'", (origin,))


@pytest.mark.integration
def test_direct_signal_review_links_validation_to_the_provider_body(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """评审使用实际 HTTPX 请求，分别核对正常结果和非法字段的业务校验。"""
    from client.app import agent
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage, signal_reviewer as review

    compatible = "plugins.ModelRequester.OpenAICompatible."
    monkeypatch.setattr(agent, "get_agent", lambda: SimpleNamespace(settings={
        compatible + "api_key": "local-signal-probe-key",
        compatible + "base_url": "http://127.0.0.1:80/v1",
        compatible + "model": "probe",
    }))
    client = httpx.Client
    sent: list[bytes] = []
    returned: list[bytes] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        raw = json.dumps({"verdict": "strong" if len(sent) == 1 else "invalid", "score": 81,
                          "evidence": ["RSI 真实输入 61.88"]}, ensure_ascii=False)
        response = httpx.Response(200, json={"choices": [{"message": {"content": raw}, "finish_reason": "stop"}]})
        returned.append(response.content)
        return response

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    signal = {"stock_code": "600519.SH", "strategy_key": "rsi-14", "signal": "buy", "date": "2026-11-17"}
    snapshot = {"factors": {"rsi": 61.88}, "percentiles": {"rsi": 80}}
    with evidence.execution("test", trace_id=trace_ids[0]):
        assert review.review_signal(signal, snapshot, edge={"vote": "neutral"})["score"] == 81
    with pytest.raises(ValueError, match="非法 verdict"):
        with evidence.execution("test", trace_id=trace_ids[1]):
            review.review_signal(signal, snapshot, edge={"vote": "neutral"})

    principal = evidence.default_principal()
    for index, trace_id in enumerate(trace_ids):
        spans = storage.span_page(principal, trace_id, limit=30)
        attempt = next(row for row in spans if row["kind"] == "model_attempt")
        assert storage.read_chunk(principal, trace_id, attempt["input_payload_id"], 0)["text"].encode("utf-8") == sent[index]
        assert storage.read_chunk(principal, trace_id, attempt["output_payload_id"], 0)["text"].encode("utf-8") == returned[index]
        events = storage.event_page(principal, trace_id, limit=40, after_seq=0)
        validation = next(row for row in events if row["event_type"] == "span.started"
                          and (row["data"] or {}).get("schema") == "signal_review.v1")
        assert validation["data"]["source_payload_id"]
        terminal = next(row for row in events if row["event_type"] == (
            "signal.review.delivered" if index == 0 else "signal.review.validation_failed"
        ))
        assert terminal["seq"] > validation["seq"]
        if index == 1:
            assert terminal["data"]["field"] == "verdict"
            assert not any(row["event_type"] == "signal.review.delivered" for row in events)


@pytest.mark.integration
@pytest.mark.parametrize("break_capture", [False, True])
def test_market_review_request_owns_the_supervisor_result_and_gates_consumption(
    monkeypatch: pytest.MonkeyPatch, break_capture: bool,
) -> None:
    """显式复盘入口携带执行根，汇总证据故障后禁止调用备用模型。"""
    from flask import Flask
    from client.app import supervisor
    from client.app.review_api import review_bp
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage, llm_client, market_review

    principal = uuid4().hex * 2
    monkeypatch.setattr(evidence, "default_principal", lambda: principal)
    used: list[tuple[str, str]] = []
    finished: list[str] = []
    provider_result = {"final_text": "  指数表现分化。  ", "decisions": []}

    async def run_supervisor(message: str, **_kwargs: object) -> dict[str, object]:
        run = evidence.current_run()
        assert run is not None
        used.append((run.trace_id, message))
        return provider_result

    def review(day: str, *, save: bool, narrate: bool) -> dict[str, object]:
        inputs = {"date": day, "tone": "分化", "indices": [{"change_pct": 0.25}]}
        assert not save
        assert narrate
        text = market_review.narrate_market(inputs)
        finished.append(text)
        return {**inputs, "narrative": text}

    def unexpected(*_args: object, **_kwargs: object) -> str:
        pytest.fail("观察故障后调用了备用模型")

    real_write = storage.write_event

    def write_event(*args: object, **kwargs: object) -> storage.Receipt:
        if break_capture and getattr(kwargs.get("payload"), "label", None) == "market_supervisor_result":
            raise OSError("汇总回执保存失败")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(supervisor, "run_supervisor", run_supervisor)
    monkeypatch.setattr(market_review, "review_market_day", review)
    monkeypatch.setattr(llm_client, "call_llm", unexpected)
    monkeypatch.setattr(storage, "write_event", write_event)
    app = Flask(__name__)
    app.register_blueprint(review_bp)
    try:
        response = app.test_client().post("/market/run?date=2026-11-17&narrate=1")
        [(trace_id, prompt)] = used
        assert '"change_pct": 0.25' in prompt
        if break_capture:
            assert not finished and response.status_code == 503
            assert response.get_json()["data"]["error_kind"] == evidence.PERSIST_FAILURE
            assert storage.read_trace(principal, trace_id)["evidence_state"] == "failed"
        else:
            assert response.status_code == 200 and response.headers["X-QTrader-Trace-Id"] == trace_id
            assert response.get_json()["data"]["narrative"] == "指数表现分化。"
            events = storage.event_page(principal, trace_id, limit=50, after_seq=0)
            bodies = {row["payload_label"]: row["payload_id"] for row in events if row["payload_id"]}
            raw = storage.read_chunk(principal, trace_id, bodies["market_supervisor_result"], 0)
            visible = storage.read_chunk(principal, trace_id, bodies["market_narrative_delivered"], 0)
            assert json.loads(raw["text"]) == provider_result and visible["text"] == "指数表现分化。"
    finally:
        execute_write("DELETE FROM agent_trace_run WHERE principal=%s", (principal,))


@pytest.mark.integration
def test_read_api_enforces_origin_owner_pagination_and_body_integrity(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """用 Flask 和独立 MySQL 查询核对只读证据的状态码、分块和主体权限。"""
    from flask import Flask
    from pymysql.err import OperationalError

    from client.app.observability_api import observability_bp
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    trace_id, other_trace = trace_ids
    session = "spec113-" + trace_id
    task_run_id = int(trace_id[:12], 16)
    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(payload_chunk_bytes=8))
    with evidence.execution("test", trace_id=trace_id, session_id=session, task_run_id=task_run_id):
        with evidence.span("tool", "first", inputs={"code": "600519.SH"}) as first:
            assert first is not None
            payload_id = first.finish("甲乙丙丁戊己", label="raw_result")
        with evidence.span("tool", "second", inputs={}) as second:
            assert second is not None
            second.finish({}, label="raw_result")
    assert payload_id
    with monkeypatch.context() as other:
        other.setattr(evidence, "default_principal", lambda: "a" * 64)
        with evidence.execution("test", trace_id=other_trace, session_id=session):
            pass

    app = Flask(__name__)
    app.config["EXECUTION_EVIDENCE_PORTS"] = (5858, 5173)
    app.register_blueprint(observability_bp, url_prefix="/api/local/observability")
    client = app.test_client()
    endpoint = "/api/local/observability/executions"
    trace_url = f"{endpoint}/{trace_id}"
    body_url = f"{trace_url}/payloads/{payload_id}"
    base = "http://127.0.0.1:5858"

    response = client.get(endpoint, base_url=base, query_string={"session_id": session},
                          headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 200
    assert [row["trace_id"] for row in response.get_json()["data"]["items"]] == [trace_id]
    assert response.cache_control.no_store
    assert "calls" not in response.get_json()["data"]["items"][0]
    detail = client.get(trace_url, base_url=base)
    assert detail.status_code == 200
    assert detail.get_json()["data"]["calls"] == {
        "model_requests": 0, "model_attempts": 0, "model_attempts_unconfirmed": 0,
        "tool_executions": 2, "tool_executions_unconfirmed": 0, "tool_consumptions": 0,
    }
    task_response = client.get(endpoint, base_url=base, query_string={"task_run_id": task_run_id})
    assert [row["trace_id"] for row in task_response.get_json()["data"]["items"]] == [trace_id]
    wrong_task = client.get(endpoint, base_url=base, query_string={"task_run_id": task_run_id + 1})
    assert wrong_task.get_json()["data"]["items"] == []
    assert client.get(f"{endpoint}/{other_trace}", base_url=base).status_code == 403
    assert client.get(body_url, base_url=base, headers={"Origin": "http://localhost:9000"}).status_code == 403
    assert client.get(body_url, base_url="http://remote.example:5858").status_code == 403
    assert client.get(body_url, base_url=base, environ_overrides={"REMOTE_ADDR": "192.0.2.5"}).status_code == 403
    assert client.get(f"{endpoint}/bad", base_url=base).status_code == 400
    assert client.get(f"{endpoint}/{uuid4().hex}", base_url=base).status_code == 404

    first_page = client.get(f"{trace_url}/spans?limit=1", base_url=base).get_json()["data"]
    second_page = client.get(f"{trace_url}/spans", base_url=base, query_string={
        "limit": 1, "cursor": first_page["next_cursor"],
    }).get_json()["data"]
    assert [first_page["items"][0]["name"], second_page["items"][0]["name"]] == ["first", "second"]
    first_events = client.get(f"{trace_url}/events?limit=2", base_url=base).get_json()["data"]
    second_events = client.get(f"{trace_url}/events", base_url=base, query_string={
        "limit": 2, "after_seq": first_events["next_after_seq"],
    }).get_json()["data"]
    assert first_events["items"][-1]["seq"] < second_events["items"][0]["seq"]
    selected_events = client.get(f"{trace_url}/events", base_url=base, query_string={
        "span_id": first.span_id,
    }).get_json()["data"]["items"]
    assert selected_events and {event["span_id"] for event in selected_events} == {first.span_id}
    first_body = client.get(body_url, base_url=base).get_json()["data"]
    assert first_body["text"] == "甲乙" and first_body["next_chunk"] == 1
    execute_write("DELETE FROM agent_trace_payload_chunk WHERE payload_id=%s AND chunk_index=1", (payload_id,))
    assert client.get(f"{body_url}?chunk=1", base_url=base).status_code == 500
    execute_write("UPDATE agent_trace_payload SET expired_at=UTC_TIMESTAMP(6) WHERE payload_id=%s", (payload_id,))
    assert client.get(body_url, base_url=base).status_code == 410

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise OperationalError(2003, "测试库连接中断")

    monkeypatch.setattr(storage, "get_conn", unavailable)
    assert client.get(trace_url, base_url=base).status_code == 503


@pytest.mark.integration
def test_clarification_links_show_only_confirmed_events_in_both_directions(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """按已提交的继续执行事件翻页，并核对主体和会话边界。"""
    from flask import Flask

    from client.app.observability_api import observability_bp
    from client.infra import execution_evidence as evidence

    origin, continuation = trace_ids
    second, rejected, foreign_session, foreign_principal, malformed_origin = (uuid4().hex for _ in range(5))
    session = f"clarification-{origin}"
    older_id, newer_id = uuid4().hex, uuid4().hex

    def record_turn(
        trace_id: str, clarification_id: str, *, current_session: str = session,
        event_type: str = "clarification.resumed", source_id: str = origin,
        task_id: int = 1,
    ) -> None:
        """持久化应用实际记录的关联事件，模拟历史已有行。"""
        with evidence.execution("chat.web", trace_id=trace_id, session_id=current_session):
            evidence.record(event_type, data={
                "origin_trace_id": source_id, "clarification_id": clarification_id, "task_id": task_id,
            })

    try:
        with evidence.execution("chat.web", trace_id=origin, session_id=session):
            pass
        record_turn(continuation, older_id)
        record_turn(second, newer_id, task_id=2)
        record_turn(rejected, older_id, event_type="clarification.rejected")
        record_turn(foreign_session, older_id, current_session=session.upper())
        record_turn(malformed_origin, older_id, source_id=origin + "\n")
        with monkeypatch.context() as other:
            other.setattr(evidence, "default_principal", lambda: "a" * 64)
            record_turn(foreign_principal, newer_id)

        app = Flask(__name__)
        app.config["EXECUTION_EVIDENCE_PORTS"] = (5858, 5173)
        app.register_blueprint(observability_bp, url_prefix="/api/local/observability")
        client = app.test_client()
        base = "http://127.0.0.1:5858"
        endpoint = "/api/local/observability/executions"

        first_response = client.get(f"{endpoint}/{origin}/clarifications?limit=1", base_url=base)
        assert first_response.status_code == 200 and first_response.cache_control.no_store
        first_page = first_response.get_json()["data"]
        [first] = first_page["items"]
        assert (first["peer_trace_id"], first["direction"], first["clarification_id"], first["task_id"]) == (
            continuation, "continuation", older_id, "1",
        )
        assert first_page["next_after_seq"] == first["seq"]

        second_page = client.get(f"{endpoint}/{origin}/clarifications", base_url=base, query_string={
            "limit": 1, "after_seq": first_page["next_after_seq"],
        }).get_json()["data"]
        [last] = second_page["items"]
        assert (last["peer_trace_id"], last["clarification_id"], last["task_id"]) == (second, newer_id, "2")
        assert second_page["next_after_seq"] is None

        [back] = client.get(f"{endpoint}/{continuation}/clarifications", base_url=base).get_json()["data"]["items"]
        assert (back["peer_trace_id"], back["direction"], back["seq"]) == (origin, "origin", first["seq"])
        for other_trace in (rejected, foreign_session, malformed_origin):
            empty = client.get(f"{endpoint}/{other_trace}/clarifications", base_url=base)
            assert empty.get_json()["data"] == {"items": [], "next_after_seq": None}
        assert client.get(f"{endpoint}/{foreign_principal}/clarifications", base_url=base).status_code == 403
        assert client.get(f"{endpoint}/{origin}/clarifications?after_seq=-1", base_url=base).status_code == 400
        assert client.get(f"{endpoint}/{uuid4().hex}/clarifications", base_url=base).status_code == 404
    finally:
        execute_write(
            "DELETE FROM agent_trace_run WHERE trace_id IN (%s,%s,%s,%s,%s)",
            (second, rejected, foreign_session, foreign_principal, malformed_origin),
        )


@pytest.mark.integration
def test_otlp_export_and_prometheus_have_independent_health(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    """真实 OTLP HTTP 拒收和恢复时，MySQL 终态、日志和指标各自可核对。"""
    import logging

    from flask import Flask
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    import prometheus_client
    from pymysql.err import OperationalError

    from client.app.observability_api import observability_bp
    from client.infra import execution_evidence as evidence, metrics, tracing
    from client.services import execution_evidence_storage as storage

    trace_id, other_trace = trace_ids
    received: list[bytes] = []

    class IngestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(400 if len(received) == 1 else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    app = Flask(__name__)
    app.config["EXECUTION_EVIDENCE_PORTS"] = (5858, 5173)
    app.register_blueprint(observability_bp, url_prefix="/api/local/observability")
    http = app.test_client()

    def health() -> dict[str, Any]:
        response = http.get("/api/local/observability/health", base_url="http://127.0.0.1:5858")
        assert response.status_code == 200
        return response.get_json()["data"]

    fresh = {"status": "waiting", "successful_batches": 0, "failed_batches": 0,
             "last_success_at": None, "last_failure_at": None}
    monkeypatch.setattr(tracing, "_export_health", fresh)
    assert metrics.setup_metrics()
    baseline = evidence.write_health()["write_failures"]
    server = ThreadingHTTPServer(("127.0.0.1", 0), IngestHandler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    provider = TracerProvider(shutdown_on_exit=False)
    try:
        exporter = tracing._monitor_otlp(f"http://127.0.0.1:{server.server_port}/v1/traces")
        provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=60000))
        tracer = provider.get_tracer("spec113-test")
        with caplog.at_level(logging.INFO, logger=evidence.__name__):
            with evidence.execution("test.export", trace_id=trace_id) as run:
                with tracer.start_as_current_span("test.export"):
                    run.link_otel_context()
                    evidence.record("test.request", {"text": "正文只存在受控存储"}, label="report_fixture")
        provider.force_flush()
        root = storage.read_trace(run.principal, trace_id)
        assert root["evidence_state"] == "complete"
        [batch] = received
        [exported] = ExportTraceServiceRequest.FromString(batch).resource_spans[0].scope_spans[0].spans
        assert (exported.trace_id.hex(), exported.span_id.hex()) == (root["otel_trace_id"], root["otel_span_id"])
        assert {entry.key: entry.value.string_value for entry in exported.attributes}["qtrader.trace_id"] == trace_id
        assert trace_id in caplog.text and "正文只存在受控存储" not in caplog.text
        assert "正文只存在受控存储".encode() not in batch
        failed = health()
        assert failed["external"]["otlp"]["status"] == "failed"
        assert failed["external"]["otlp"]["failed_batches"] == 1
        assert failed["storage"]["write_failures"] == baseline
        assert "test.export" in failed["storage"]["covered_entrypoints"]

        write_event = storage.write_event

        def fail_request(*args: object, **kwargs: object) -> storage.Receipt:
            if args[2] == "test.request":
                raise OperationalError(2013, "测试核心归档中断")
            return write_event(*args, **kwargs)

        monkeypatch.setattr(storage, "write_event", fail_request)
        with tracer.start_as_current_span("test.recovered"):
            with pytest.raises(evidence.EvidenceError):
                with evidence.execution("test.export", trace_id=other_trace):
                    evidence.record("test.request", "正文未写入", label="report_fixture")
        provider.force_flush()
        result = metrics.get_metrics_text()
        assert b"qtrader_evidence_write_failures_total" in result
        assert trace_id.encode() not in result and other_trace.encode() not in result
        recovered = health()
        assert recovered["external"]["otlp"]["status"] == "ok"
        assert recovered["external"]["otlp"]["successful_batches"] == 1
        assert recovered["external"]["prometheus"]["status"] == "ok"
        assert recovered["storage"]["write_failures"] == baseline + 1
        assert storage.read_trace(run.principal, other_trace)["evidence_state"] == "failed"

        def fail_scrape() -> bytes:
            raise ValueError("测试指标生成故障")

        monkeypatch.setattr(prometheus_client, "generate_latest", fail_scrape)
        with pytest.raises(ValueError, match="测试指标生成故障"):
            metrics.get_metrics_text()
        after_scrape_fault = health()
        assert after_scrape_fault["external"]["prometheus"]["status"] == "failed"
        assert after_scrape_fault["external"]["otlp"]["status"] == "ok"
        assert after_scrape_fault["storage"]["write_failures"] == baseline + 1
    finally:
        provider.shutdown()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


@pytest.mark.integration
def test_quota_is_atomic_across_traces_in_the_same_principal(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """两个并行执行竞争相同正文配额，只有已提交的一项获准。"""
    from client.infra import execution_evidence as evidence

    principal = uuid4().hex + uuid4().hex
    monkeypatch.setattr(evidence, "default_principal", lambda: principal)
    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(storage_budget_bytes=8))
    gate = Barrier(2)

    def record_one(trace_id: str) -> str:
        try:
            with evidence.execution("test", trace_id=trace_id):
                gate.wait(timeout=4)
                assert evidence.record("input", "abcdefgh", label="test_input")
        except evidence.EvidenceError as error:
            return error.reason
        return "committed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(record_one, trace_ids)) == ["committed", "storage_quota_exceeded"]
    assert execute_query(
        "SELECT stored_bytes FROM agent_trace_payload WHERE principal=%s", (principal,),
    ) == [{"stored_bytes": 8}]


@pytest.mark.integration
def test_retention_protects_live_reference_then_keeps_expiry_metadata(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """来源到期但引用有效时可回读，引用到期后只清理正文分块。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    principal = uuid4().hex + uuid4().hex
    monkeypatch.setattr(evidence, "default_principal", lambda: principal)
    with evidence.execution("test", trace_id=trace_ids[0]):
        original = evidence.record("output", "原始依据", label="raw_result")
    assert original is not None
    with evidence.execution("test", trace_id=trace_ids[1]) as target:
        ref = target.reference_payload(trace_ids[0], original, "consumed")
    execute_write("UPDATE agent_trace_payload SET retained_until=UTC_TIMESTAMP() WHERE payload_id=%s", (original,))
    assert storage.expire_payloads(principal, deadline=monotonic() + 3) == 0
    assert storage.read_chunk(principal, target.trace_id, ref, 0)["text"] == "原始依据"

    execute_write("UPDATE agent_trace_payload SET retained_until=UTC_TIMESTAMP() WHERE payload_id=%s", (ref,))
    assert storage.expire_payloads(principal, deadline=monotonic() + 3) == 2
    for trace_id, payload_id in zip(trace_ids, (original, ref)):
        with pytest.raises(storage.PayloadExpired):
            storage.read_chunk(principal, trace_id, payload_id, 0)
        assert storage.read_trace(principal, trace_id)["evidence_state"] == "expired"
        rows = storage.event_page(principal, trace_id, limit=50, after_seq=0)
        assert rows[-1]["event_type"] == "payload.expired"
    assert not execute_query(
        "SELECT payload_id FROM agent_trace_payload_chunk WHERE payload_id IN (%s,%s)", (original, ref),
    )


@pytest.mark.integration
def test_stale_heartbeat_does_not_interrupt_a_live_owner(trace_ids: list[str]) -> None:
    """使用实际子进程证明陈旧心跳与拥有者确认退出不是同一个状态。"""
    from client.infra import evidence_lifecycle, execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read(1)"], stdin=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        alive, token = evidence_lifecycle.inspect_process(process.pid)
        if alive is not True or token is None:
            pytest.skip("当前系统没有提供可核实的进程启动标记")
        run = evidence.Execution("test", trace_ids[0], session_id=None, origin_trace_id=None,
                                 index_run_id=None, task_run_id=None, plan_execution_id=None)
        execute_write(
            "UPDATE agent_trace_run SET process_instance=%s, process_id=%s, process_token=%s, "
            "heartbeat_at=UTC_TIMESTAMP(6)-INTERVAL 5 MINUTE WHERE trace_id=%s",
            (uuid4().hex, process.pid, token, run.trace_id),
        )
        evidence_lifecycle.reconcile_interrupted(timeout_ms=3000)
        assert storage.read_trace(run.principal, run.trace_id)["status"] == "running"
        process.communicate(b"x", timeout=10)
        assert process.returncode == 0
        evidence_lifecycle.reconcile_interrupted(timeout_ms=3000)
        state = storage.read_trace(run.principal, run.trace_id)
        assert (state["status"], state["outcome"], state["evidence_state"]) == ("interrupted", None, "partial")
        assert state["missing"] == [{"reason": "owning_process_exited", "delivery_state": "unknown"}]
    finally:
        if process.poll() is None:
            process.communicate(b"x", timeout=10)


@pytest.mark.integration
def test_process_exit_after_sse_intent_retains_body_and_unknown_delivery(trace_ids: list[str]) -> None:
    """子进程提交实际 SSE 帧后退出，恢复时保留正文与交付未知状态。"""
    from client.infra import evidence_lifecycle, execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    script = """
import os
import sys
from client.app.chat_evidence import observe_turn
from client.services.db_pool import execute_query

assert execute_query("SELECT DATABASE() AS db")[0]["db"].casefold() == "qtrader_test"
frame = 'event: chunk\\ndata: {"content":"已提交的消息"}\\n\\n'
stream = observe_turn(
    (value for value in (frame,)), entrypoint="test.sse_exit", trace_id=sys.argv[1],
    session_id="process-exit", origin_trace_id=None, inputs={"message": "异常退出验收"},
    cancel_work=lambda: False,
)
assert next(stream) == frame
os._exit(73)
"""
    process = subprocess.run(
        [sys.executable, "-c", script, trace_id], capture_output=True, text=True,
        timeout=25, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.returncode == 73, process.stderr

    principal = evidence.default_principal()
    events = storage.event_page(principal, trace_id, limit=30, after_seq=0)
    [intent] = [row for row in events if row["event_type"] == "sse.delivery.intent"]
    assert intent["data"]["delivery_state"] == "intent_committed"
    assert "已提交的消息" in storage.read_chunk(principal, trace_id, intent["payload_id"], 0)["text"]
    assert not any(row["event_type"] == "sse.delivery.handed_off" for row in events)

    evidence_lifecycle.reconcile_interrupted(timeout_ms=3000)
    state = storage.read_trace(principal, trace_id)
    assert (state["status"], state["outcome"], state["evidence_state"]) == ("interrupted", None, "partial")
    assert state["missing"] == [{"reason": "owning_process_exited", "delivery_state": "unknown"}]


@pytest.mark.integration
def test_repeated_event_keeps_first_receipt_and_missing_parent_is_explicit(trace_ids: list[str]) -> None:
    """重复投递不会覆盖事实，乱序时只使用明确父级标识。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    trace_id = trace_ids[0]
    stable_event, child, absent_parent = (uuid4().hex for _ in range(3))
    before = evidence.write_health()
    with evidence.execution("test", trace_id=trace_id) as run:
        original = evidence.record("model.parsed", "首个结果", label="parsed_response", event_id=stable_event)
        again = evidence.record("model.parsed", "重复投递", label="parsed_response", event_id=stable_event)
        assert original == again
        started = storage.utc_now()
        start = {
            "parent_span_id": absent_parent, "owner": "qtrader", "kind": "stage", "name": "test",
            "started_at": started,
        }
        storage.write_event(
            trace_id, run.principal, "span.started", event_id=uuid4().hex, occurred_at=started,
            span_id=child, start_span=start, deadline=monotonic() + 3,
        )
        assert storage.span_page(run.principal, trace_id, limit=5)[0]["parent_missing"] is True

    state = storage.read_trace(run.principal, trace_id)
    assert state["evidence_state"] == "partial"
    assert state["missing"] == [{"span_id": child, "parent_span_id": absent_parent, "reason": "missing_parent"}]
    rows = storage.event_page(run.principal, trace_id, limit=50, after_seq=0)
    assert sum(row["event_type"] == "model.parsed" for row in rows) == 1
    assert next(row["data"] for row in rows if row["event_type"] == "trace.association_missing") == {"missing_parents": 1}
    after = evidence.write_health()
    assert after["missing_parents"] == before["missing_parents"] + 1
    assert after["duplicate_events"] == before["duplicate_events"] + 1


@pytest.mark.integration
def test_response_limit_records_a_partial_capture_and_closes_dispatch(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """接收的正文超额后保留安全前缀，记录捕获缺失而非编造生产者状态。"""
    from client.infra import execution_evidence as evidence
    from client.infra.model_evidence import post_json
    from client.services import execution_evidence_storage as storage

    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(max_payload_bytes=64))
    actual = b"{" + b" " * 100 + b"}"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=actual, request=request))
    trace_id = trace_ids[0]
    with pytest.raises(evidence.EvidenceError) as failure:
        with evidence.execution("test", trace_id=trace_id) as run:
            with httpx.Client(transport=transport) as client:
                post_json(client, "http://localhost:80/", body={}, headers={}, name="test",
                          logical_request_id=uuid4().hex)
    assert failure.value.reason == "payload_too_large"
    [node] = storage.span_page(run.principal, trace_id, limit=10)
    body = storage.read_chunk(run.principal, trace_id, node["output_payload_id"], 0)
    assert node["response_presence"] == "complete"
    assert body["text"].encode() == actual[:64]
    assert body["capture_complete"] is False
    assert body["producer_complete"] is None
    assert storage.read_trace(run.principal, trace_id)["evidence_state"] == "failed"


@pytest.mark.integration
def test_database_bytes_are_redacted_before_chunking(
    monkeypatch: pytest.MonkeyPatch, trace_ids: list[str],
) -> None:
    """原始文本、转义的凭据和结构化敏感字段均在实际落盘前脱敏。"""
    from client.infra import execution_evidence as evidence
    from client.services import execution_evidence_storage as storage

    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(payload_chunk_bytes=8))
    known = "secret-value-spec113"
    encoded = r"\u0073ecret-value-spec113"
    identifier = "88df10379f4148d0a19982501497ff20"
    with evidence.execution("test", trace_id=trace_ids[0]) as run:
        run.add_credentials(known)
        structured = evidence.record("external.response", {
            "password": {"part": "password-material"}, "reasoning_content": "protected-thought",
            "code": "600519.SH", "amount": 17112345678, "trace_id": identifier,
        }, label="controlled")
        malformed = evidence.record("external.response", ('{"original":"' + encoded + '",').encode(),
                                    label="malformed_json", format="json")
        evidence.record("evidence.links", data={"input_payload_ids": [identifier], "source_span_id": identifier})
    assert structured and malformed

    def read_bytes(payload_id: str) -> bytes:
        rows = execute_query(
            "SELECT body FROM agent_trace_payload_chunk WHERE payload_id=%s ORDER BY chunk_index", (payload_id,),
        )
        return b"".join(row["body"] for row in rows)

    clean = read_bytes(structured)
    assert all(fragment not in clean for fragment in (b"password-material", b"protected-thought"))
    assert all(fragment in clean for fragment in (b"17112345678", b"600519.SH", identifier.encode()))
    invalid_raw = read_bytes(malformed)
    assert b"secret-value" not in invalid_raw and b"<redacted>" in invalid_raw
    assert storage.read_chunk(run.principal, trace_ids[0], malformed, 0)["redacted"] is True
    links = next(row["data"] for row in storage.event_page(run.principal, trace_ids[0], limit=30, after_seq=0)
                 if row["event_type"] == "evidence.links")
    assert links == {"input_payload_ids": [identifier], "source_span_id": identifier}
