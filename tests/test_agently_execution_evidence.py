"""以真实 Agently 请求、回环 HTTP 服务和隔离 MySQL 验证模型采集。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Generator, Iterator
from contextlib import aclosing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from hashlib import sha256
import os
from pathlib import Path
import socket
import struct
from threading import Barrier, Event, Lock, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import agently
import httpx
from pydantic import BaseModel
import pytest

from client.infra import execution_evidence as evidence
from client.infra import agent_observability as metrics
from client.infra import agently_evidence
from client.infra.agently_evidence import register_capture_requester
from client.infra.evidence_payload import _http_body
from client.infra.evidence_stream import SseArchive
from client.infra.model_evidence import ModelAttempt
from client.services.db_pool import execute_query, execute_write
from client.services import execution_evidence_storage as storage

pytestmark = pytest.mark.integration


@pytest.fixture
def quote_clock(monkeypatch: pytest.MonkeyPatch) -> str:
    """固定报价用例的真实交易段语义，隔离当前运行日期。"""
    from client.services.market_quote_time import BEIJING
    from client.services.trading_calendar import TradingCalendar, VERIFIED_SOURCE, VerifiedTradingDays

    stamp = datetime(2026, 11, 17, 15, 0, 0, tzinfo=BEIJING)
    days = (date(2026, 11, 16), stamp.date(), date(2026, 11, 18))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda self: VerifiedTradingDays(VERIFIED_SOURCE, days))
    monkeypatch.setattr("client.tools.query_freshness.now_beijing", lambda: stamp)
    return stamp.isoformat()


@pytest.fixture
def trace_id() -> Iterator[str]:
    """只清理该用例创建的执行。"""
    identifier = uuid4().hex
    yield identifier
    for table in ("agent_llm_call", "agent_tool_call", "agent_conversation"):
        execute_write(f"DELETE FROM {table} WHERE trace_id=%s", (identifier,))
    execute_write("DELETE FROM agent_trace_run WHERE trace_id=%s", (identifier,))


@contextmanager
def _upstream(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def _agent(base_url: str, *, stream: bool) -> Any:
    agent = agently.Agent()
    register_capture_requester(agent)
    prefix = "plugins.ModelRequester.OpenAICompatible"
    model_settings: dict[str, Any] = {
        "base_url": base_url, "api_key": "spec113-test-credential", "model": "proof-local",
        "stream": stream, "client_options": {"trust_env": False},
    }
    for key, value in model_settings.items():
        agent.settings.set(f"{prefix}.{key}", value)
    agent.activate_model("openai")
    return agent


def _sse(content: str | None = None, *, reason: str | None = None, **provider_fields: str) -> bytes:
    chunk = {
        "id": "sse-proof", "object": "chat.completion.chunk", "model": "proof-local", "created": 1,
        **provider_fields,
        "choices": [{"index": 0, "delta": {} if content is None else {"content": content}, "finish_reason": reason}],
    }
    return ("data: " + json.dumps(chunk, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode()


def _structured_reply(handler: BaseHTTPRequestHandler, wire: dict[str, Any], value: dict[str, Any]) -> None:
    """验证完整结构化请求使用的传输口径，再返回协议中对应的 JSON 实体。"""
    assert wire["stream"] is False and "stream_options" not in wire
    response = {"id": "proof-route", "model": "proof-local", "object": "chat.completion", "created": 1,
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant",
                             "content": json.dumps(value, ensure_ascii=False)}}]}
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.end_headers()
    handler.wfile.write(json.dumps(response, ensure_ascii=False).encode())


async def _text_stream(agent: Any) -> AsyncIterator[str]:
    execution = agent.create_execution()
    execution.input("直接回答")
    async for item in execution.get_async_generator(type="instant"):
        delta = item[1] if isinstance(item, tuple) and len(item) == 2 else item
        if getattr(delta, "path", None) == "model.delta":
            yield str(delta.value)


def _payload(principal: str, trace_id: str, payload_id: str) -> str:
    pages = []
    index: int | None = 0
    while index is not None:
        page = storage.read_chunk(principal, trace_id, payload_id, index)
        pages.append(page["text"])
        index = page["next_chunk"]
    return "".join(pages)


def test_real_agently_sse_retry_cadence_and_split_credential(
    trace_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次断连与第二次成功共用逻辑 ID，每段先提交且秘密前后片段均不落盘。"""
    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(
        stream_flush_ms=70, stream_chunk_bytes=112,
    ))
    monkeypatch.setattr(metrics, "_config", {"enabled": True, "jsonl": False, "default_model": "proof-local"})
    assert metrics.install()
    principal = evidence.default_principal()
    first_seen = Event()
    requests: list[tuple[bytes, bytes]] = []
    first_text, last_text = "证券 600519.SH。sk-abcdefg", "hijklmnop，完成。"
    first, last = _sse(first_text, model_version="provider-revision-7", system_fingerprint="fp_sse_fixture"), _sse(last_text)
    terminal = _sse(reason="length") + b"data: [DONE]\n\n"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            actual = self.rfile.read(int(self.headers["Content-Length"]))
            rows = execute_query(
                "SELECT e.payload_id FROM agent_trace_event e JOIN agent_trace_payload p ON p.payload_id=e.payload_id "
                "WHERE e.trace_id=%s AND p.label='actual_http_request' ORDER BY e.seq DESC LIMIT 1", (trace_id,),
            )
            requests.append((actual, _payload(principal, trace_id, rows[0]["payload_id"]).encode()))
            if len(requests) == 1:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(first)
            self.wfile.flush()
            if first_seen.wait(7):
                self.wfile.write(last + terminal)
                self.wfile.flush()

    async def consume(base_url: str) -> str:
        parts = []
        async for part in _text_stream(_agent(base_url, stream=True)):
            events = storage.event_page(principal, trace_id, limit=200, after_seq=0)
            assert any(row["event_type"] == "model.stream.chunk" for row in events)
            parts.append(part)
            if first_text in "".join(parts):
                first_seen.set()
        return "".join(parts)

    with _upstream(Handler) as base_url, evidence.execution("test", trace_id=trace_id):
        assert asyncio.run(asyncio.wait_for(consume(base_url), timeout=15)) == first_text + last_text
    assert first_seen.is_set()
    assert len(requests) == 2 and all(actual == saved for actual, saved in requests)
    attempts = [span for span in storage.span_page(principal, trace_id, limit=20) if span["kind"] == "model_attempt"]
    assert [row["attempt_index"] for row in attempts] == [1, 2]
    assert attempts[0]["logical_request_id"] == attempts[1]["logical_request_id"]
    assert attempts[0]["response_presence"] == "not_received" and attempts[0]["output_payload_id"] is None
    assert attempts[1]["response_id"] == "sse-proof" and attempts[1]["response_presence"] == "complete"
    terminal_events = {
        row["span_id"]: row["data"] for row in storage.event_page(principal, trace_id, limit=200, after_seq=0)
        if row["event_type"] == "span.finished"
    }
    assert terminal_events[attempts[0]["span_id"]]["response_model_version"] is None
    assert terminal_events[attempts[1]["span_id"]]["response_model_version"] == "provider-revision-7"
    assert terminal_events[attempts[1]["span_id"]]["system_fingerprint"] == "fp_sse_fixture"
    events = [row for row in storage.event_page(principal, trace_id, limit=200, after_seq=0)
              if row["event_type"] == "model.stream.chunk"]
    assert any(row["data"]["unclassified_tail_bytes"] > 0 for row in events)
    archived = "".join(_payload(principal, trace_id, row["payload_id"]) for row in events)
    assert "600519.SH" in archived and "[DONE]" in archived
    assert not any(fragment in archived for fragment in ("sk-abcdefg", "hijklmnop"))
    manifest = json.loads(_payload(principal, trace_id, attempts[1]["output_payload_id"]))
    assert manifest["received_bytes"] == manifest["committed_bytes"] == len(first + last + terminal)
    assert manifest["done_marker"] is True and manifest["chunk_count"] == len(events)
    page = storage.read_chunk(principal, trace_id, attempts[1]["output_payload_id"], 0)
    assert page["producer_complete"] is False and page["capture_complete"] is True
    totals = storage.read_trace(principal, trace_id)["calls"]
    assert (totals["model_requests"], totals["model_attempts"], totals["model_attempts_unconfirmed"]) == (1, 2, 0)
    model_starts = {
        row["span_id"]: row["data"]["framework_response_id"]
        for row in storage.event_page(principal, trace_id, limit=200, after_seq=0)
        if row["event_type"] == "span.started" and row["span_id"] in {attempt["span_id"] for attempt in attempts}
    }
    assert len({attempt["span_id"] for attempt in attempts}) == 2
    assert len(set(model_starts.values())) == 1
    [metric] = execute_query("SELECT call_key FROM agent_llm_call WHERE trace_id=%s", (trace_id,))
    assert set(model_starts.values()) == {metric["call_key"]}


def test_real_agently_cancel_preserves_received_sse(trace_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 HTTP 流在收到一段时取消，保留部分证据并关闭源连接。"""
    monkeypatch.setattr(evidence, "capture_config", lambda: evidence.CaptureConfig(stream_flush_ms=40))
    release = Event()
    content = _sse("已经收到。")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(content)
            self.wfile.flush()
            release.wait(8)

    async def cancel(base_url: str) -> None:
        first_seen = asyncio.Event()

        async def consume() -> None:
            async for part in _text_stream(_agent(base_url, stream=True)):
                assert part == "已经收到。"
                first_seen.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(first_seen.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        with _upstream(Handler) as base_url, evidence.execution("test", trace_id=trace_id) as run:
            asyncio.run(asyncio.wait_for(cancel(base_url), timeout=10))
            run.finish(status="cancelled", outcome="partial")
    finally:
        release.set()
    [attempt] = storage.span_page(run.principal, trace_id, limit=20)
    assert attempt["response_presence"] == "partial" and attempt["status"] == "cancelled"
    manifest = json.loads(_payload(run.principal, trace_id, attempt["output_payload_id"]))
    assert manifest["received_bytes"] == manifest["committed_bytes"] == len(content)
    assert manifest["done_marker"] is False and manifest["transport_eof"] is False


class _Result(BaseModel):
    answer: int


@pytest.mark.parametrize("invalid", ["not JSON", '{"answer":{"invalid":true}}'], ids=["parse", "schema"])
def test_real_agently_format_repair_uses_separate_logical_requests(trace_id: str, invalid: str) -> None:
    """实际 SDK 格式修复保留第一份原始失败回包与新逻辑请求。"""
    requests: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({
                "id": f"reply-{len(requests)}", "object": "chat.completion", "model": "proof-local", "created": 1,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": invalid if len(requests) == 1 else '{"answer":7}'}}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def receive(base_url: str) -> _Result | None:
        request = _agent(base_url, stream=False).create_request(
            name="spec113-format-repair", inherit_agent_prompt=False, inherit_extension_handlers=False,
        ).input("给出结构化回答").output(_Result, format="json")
        return await request.get_result().async_get_data_object(max_retries=1)

    with _upstream(Handler) as base_url, evidence.execution("test", trace_id=trace_id) as run:
        result = asyncio.run(asyncio.wait_for(receive(base_url), timeout=10))
        assert result is not None and result.answer == 7
    assert len(requests) == 2
    attempts = storage.span_page(run.principal, trace_id, limit=20)
    assert len(attempts) == 2 and all(row["attempt_index"] == 1 for row in attempts)
    assert attempts[0]["logical_request_id"] != attempts[1]["logical_request_id"]
    first_response = json.loads(_payload(run.principal, trace_id, attempts[0]["output_payload_id"]))
    assert first_response["choices"][0]["message"]["content"] == invalid
    events = storage.event_page(run.principal, trace_id, limit=30, after_seq=0)
    second = next(row for row in events if row["span_id"] == attempts[1]["span_id"] and row["event_type"] == "span.started")
    assert second["data"]["replaces_logical_request_id"] == attempts[0]["logical_request_id"]
    starts = [row["data"]["request_snapshot"] for row in events if row["event_type"] == "span.started"]
    assert [item["sha256"] for item in starts] == [sha256(item).hexdigest() for item in requests]
    assert starts[0]["messages"]["sha256"] != starts[1]["messages"]["sha256"]


def test_same_named_concurrent_agently_requests_keep_their_wire_bodies(trace_id: str) -> None:
    """同一 Trace 的同名请求并发到达，按实际请求版本关联响应。"""
    principal = evidence.default_principal()
    prompts = ("校验甲请求", "校验乙请求")
    exchanges: dict[str, tuple[bytes, bytes]] = {}

    def confirm_overlap() -> None:
        attempts = storage.span_page(principal, trace_id, limit=10)
        assert len(attempts) == 2
        assert {attempt["status"] for attempt in attempts} == {"running"}
        assert all(attempt["input_payload_id"] is not None for attempt in attempts)

    ready = Barrier(len(prompts), action=confirm_overlap, timeout=8)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            request = self.rfile.read(int(self.headers["Content-Length"]))
            [prompt] = [item for item in prompts if item.encode() in request]
            answer = 40 + prompts.index(prompt)
            response = json.dumps({
                "id": "provider-id-shared-by-both", "object": "chat.completion",
                "model": "proof-local", "created": 1, "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps({"answer": answer})},
                }],
            }).encode()
            exchanges[prompt] = (request, response)
            ready.wait()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    async def receive_together(base_url: str) -> list[_Result]:
        agent = _agent(base_url, stream=False)

        async def receive(prompt: str) -> _Result:
            request = agent.create_request(
                name="spec113-same-name", inherit_agent_prompt=False, inherit_extension_handlers=False,
            ).input(prompt).output(_Result, format="json")
            result = await request.get_result().async_get_data_object(max_retries=0)
            assert isinstance(result, _Result)
            return result

        return await asyncio.gather(*(receive(prompt) for prompt in prompts))

    with _upstream(Handler) as base_url, evidence.execution("test", trace_id=trace_id):
        assert [result.answer for result in asyncio.run(asyncio.wait_for(receive_together(base_url), 15))] == [40, 41]
    attempts = storage.span_page(principal, trace_id, limit=10)
    assert len({attempt["logical_request_id"] for attempt in attempts}) == 2
    assert len({attempt["span_id"] for attempt in attempts}) == 2
    assert {attempt["response_id"] for attempt in attempts} == {"provider-id-shared-by-both"}
    actual = {
        (_payload(principal, trace_id, attempt["input_payload_id"]).encode(),
         _payload(principal, trace_id, attempt["output_payload_id"]).encode())
        for attempt in attempts
    }
    assert actual == set(exchanges.values())


@pytest.mark.parametrize("answer", [
    {"status": "answered", "findings": [{"text": "已完成比较。", "claim_type": "comparison", "evidence_ids": ["E1"]}]},
    {"status": "insufficient", "findings": [], "limitations": ["缺少可比资料。"],
     "follow_up_reads": [{"kind": "market"}]},
])
def test_analysis_model_contract_keeps_optional_nested_fields(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any],
) -> None:
    """用真实解析器验证带分析证据计划的复合路由及可选答复字段。"""
    from client.app import agent
    from client.services.chat_analysis import AnalysisAnswer
    from client.services.chat_subtasks import TurnPlan, TurnPlanProposal, _request

    responses = iter([{"tasks": [
        {"kind": "quote", "question": "查价格", "stock": "600519.SH"},
        {"kind": "analysis", "question": "解释走势", "holdings": "selected", "analysis": {
            "stocks": ["600519.SH"], "holdings": "selected", "period": "1d", "count": 5,
            "reads": [{"kind": "quote"}, {"kind": "news", "count": 3}],
        }},
        {"kind": "bar_math", "question": "算指定日的最高价减最低价", "stock": "600519.SH",
         "bar_math": {"trade_date": "2026-11-16", "left": "high", "right": "low"}},
    ]}, answer])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            _structured_reply(self, json.loads(self.rfile.read(int(self.headers["Content-Length"]))), next(responses))

    async def run() -> None:
        proposal = await _request({}, "拆解本轮问题", TurnPlanProposal, session_id="analysis-contract")
        plan = TurnPlan.model_validate(proposal.model_dump())
        assert plan.tasks[0].analysis is None and plan.tasks[1].analysis.reads[0].kind == "quote"
        assert plan.tasks[1].count == 5 and plan.tasks[1].analysis.holdings == "selected"
        assert plan.tasks[0].bar_math is None and plan.tasks[2].bar_math.left == "high"
        result = await _request({}, "依据已有证据回答问题", AnalysisAnswer, session_id="analysis-contract")
        assert isinstance(result, AnalysisAnswer) and result.status == answer["status"]

    with _upstream(Handler) as base_url:
        model = _agent(base_url, stream=True)
        monkeypatch.setattr(agent, "get_agent", lambda: model)
        asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.parametrize("surface", ["web", "feishu"])
def test_chat_route_links_real_split_model_to_one_tool_execution_and_sse(
    trace_id: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, surface: str, quote_clock: str,
) -> None:
    """核对 Web 派发、归档及 SSE，并验证旧飞书请求在模型调用前结束。"""
    from flask import Flask

    from client.app import agent, chat_api
    from client.services import chat_subtasks
    from client.tools import manager

    question = "查 600519 的价格，也查涨跌幅。如果上涨再看新闻。"
    proposal = {
        "tasks": [
            {"kind": "quote", "question": "查价格", "stock": "600519"},
            {"kind": "quote", "question": "查涨跌幅", "stock": "600519"},
            {"kind": "news", "question": "如果上涨再看新闻", "depends_on": [1], "if_up": "latest"},
        ],
    }
    model_requests = []
    quotes = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            model_requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            _structured_reply(self, json.loads(model_requests[-1]), proposal)

    from tests import stock_indicator_fixtures as indicator_fixtures
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", indicator_fixtures.arguments)

    def quote(requests: list[dict[str, Any]], **_kwargs: Any) -> dict[str, Any]:
        group = requests[0]
        code = group["symbols"][0]
        quotes.append(code)
        rows = execute_query(
            "SELECT status FROM agent_trace_span WHERE trace_id=%s AND kind='tool' AND name='fin_base_stock_indicator_query'",
            (trace_id,),
        )
        assert rows == [{"status": "running"}]
        return indicator_fixtures.result("quote", group, {"data": {"code": code, "last_price": 1500.1, "change_pct": -0.4, "as_of": quote_clock,
                         "status": "market_closed"}})

    def no_news(**_kw: Any) -> dict[str, Any]:
        pytest.fail("条件不满足时不得查询新闻")

    monkeypatch.setattr(chat_api, "uuid4", lambda: SimpleNamespace(hex=trace_id))
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_auto_archive_enabled", lambda: False)
    monkeypatch.setattr(metrics, "_config", {"enabled": True, "jsonl": False, "default_model": "proof-local"})
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    monkeypatch.setattr(chat_api, "_init_chat_session", lambda *_args: ("spec113-chat", {}, "验证", True))
    monkeypatch.setattr(chat_subtasks, "parse_stock_mentions", lambda text: (
        [{"matched": "600519", "code": "600519.SH"}] if "600519" in text else []
    ))
    monkeypatch.setattr(manager._actions["fin_base_stock_indicator_query"], "func", quote)
    monkeypatch.setattr(manager._actions["get_stock_news"], "func", no_news)

    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    with _upstream(Handler) as base_url:
        model_agent = _agent(base_url, stream=True)
        monkeypatch.setattr(agent, "get_agent", lambda: model_agent)
        if surface == "web":
            response = app.test_client().post("/api/agent/chat-stream", json={"message": question}, buffered=False)
            assert evidence.current_run() is None
            text = response.get_data(as_text=True)
            response.close()
            assert "event: error" not in text and '"status": "condition_unmet"' in text
        else:
            from werkzeug.serving import make_server

            from client.app.chat_access import install
            from client.feishu.ai_bridge import call_chat_stream

            install(app)
            with make_server("127.0.0.1", 0, app, threaded=True) as server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()

                async def receive() -> list[tuple[str, dict[str, Any]]]:
                    """运行真实飞书 HTTP 桥接，验证解析后的事件。"""
                    return [(event.type, event.data) async for event in call_chat_stream(
                        "spec113-chat", question, base_url=f"http://127.0.0.1:{server.server_port}", timeout=10,
                        app_id="test-app", user="test-user", private=True,
                    )]

                try:
                    with pytest.raises(httpx.HTTPStatusError) as result:
                        asyncio.run(receive())
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
            assert result.value.response.status_code == 410
            assert quotes == [] and model_requests == []
            return

    assert quotes == ["600519.SH"]
    assert len(model_requests) == 1 and question.encode() in model_requests[0]
    principal = evidence.default_principal()
    root = storage.read_trace(principal, trace_id)
    assert (root["entrypoint"], root["status"], root["evidence_state"]) == (f"chat.{surface}", "succeeded", "complete")
    assert (root["calls"]["tool_executions"], root["calls"]["tool_consumptions"]) == (1, 2)
    rows = storage.span_page(principal, trace_id, limit=100)
    assert sum(row["kind"] == "model_attempt" for row in rows) == 1
    [actual_tool] = [row for row in rows if row["kind"] == "tool"]
    assert sum(row["kind"] == "tool_consumption" for row in rows) == 2
    assert execute_query("SELECT evidence_span_id FROM agent_tool_call WHERE trace_id=%s", (trace_id,)) == [
        {"evidence_span_id": actual_tool["span_id"]},
    ]
    events = storage.event_page(principal, trace_id, limit=200, after_seq=0)
    by_kind = {row["event_type"]: row for row in events}
    for event in ("chat.input", "model.parsed", "model.validation", "routing.candidates", "routing.dispatch_plan",
                  "condition.evaluated", "payload.referenced", "sse.delivery.intent", "sse.delivery.handed_off"):
        assert event in by_kind
    condition = by_kind["condition.evaluated"]
    assert condition["data"]["result"] == "condition_unmet"
    assert condition["data"]["source_span_id"] in {row["span_id"] for row in rows if row["kind"] == "subtask"}
    delivery = by_kind["sse.delivery.handed_off"]["data"]
    assert delivery["boundary"] == "wsgi" and delivery["to"] > 0
    assert delivery["to"] == len(text.encode("utf-8"))


def test_same_named_native_actions_link_two_executions_and_three_consumptions(
    trace_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实框架并行执行同名工具，命中复用的第三个命令不重复写指标。"""
    from client.app.role_agents import _ensure_framework_patches
    from client.tools import manager
    from client.tools.turn_calls import TurnCalls, current_turn_calls

    _ensure_framework_patches()
    monkeypatch.setattr(metrics, "_config", {"enabled": True, "jsonl": False, "default_model": "proof-local"})
    assert metrics.install()
    barrier = Barrier(2, timeout=5)
    calls: list[str] = []
    started_commands: dict[str, str] = {}
    linked_commands: dict[str, str] = {}

    def observe_event(
        event: Any, event_type: str, payload: dict[str, Any], *, extra: dict[str, Any] | None = None,
    ) -> None:
        """记录同一命令的真实框架运行标识与已关联的执行标识。"""
        if event_type == "action.started" and payload["action_name"] == "fin_base_stock_indicator_query":
            started_commands[event.run.run_id] = payload["command"]["action_input"]["requests"][0]["symbols"][0]
        if event_type == "action.completed" and extra and extra.get("evidence_span_id"):
            linked_commands[extra["evidence_span_id"]] = started_commands[event.run.run_id]

    monkeypatch.setattr(metrics, "_write_event", observe_event)

    def fin_base_stock_indicator_query(requests: list[dict[str, Any]], **_kwargs: Any) -> dict[str, Any]:
        """用不同的输入区分两次实际执行。"""
        code = requests[0]["symbols"][0]
        calls.append(code)
        barrier.wait()
        return {"data": {"code": code}}

    monkeypatch.setattr(manager._actions["fin_base_stock_indicator_query"], "func", fin_base_stock_indicator_query)
    agent = agently.Agent()
    register_capture_requester(agent)
    agent.action_func(manager.get_turn_action_func("fin_base_stock_indicator_query"))
    codes = ["600519.SH", "000001.SZ", "600519.SH"]

    async def dispatch() -> list[dict[str, Any]]:
        """显式绑定同一轮的并行命令与复用预算。"""
        token = current_turn_calls.set(TurnCalls())
        try:
            return await agent.action._async_execute_action_calls(
                action_calls=[{
                    "action_id": "fin_base_stock_indicator_query", "action_input": {"requests": [{"symbols": [code], "metrics": ["last_price"]}]}, "purpose": purpose,
                } for code, purpose in zip(codes, ("查价格", "查另一标的价格", "查涨跌幅"))],
                settings=agent.settings, concurrency=3, timeout=10,
            )
        finally:
            current_turn_calls.reset(token)

    with evidence.execution("test.native_actions", trace_id=trace_id) as run:
        results = asyncio.run(dispatch())
    assert len(results) == 3 and all(result["success"] for result in results)
    assert sorted(calls) == sorted(set(codes))
    spans = storage.span_page(run.principal, trace_id, limit=30)
    physical = {span["span_id"]: span for span in spans if span["kind"] == "tool"}
    rows = execute_query(
        "SELECT evidence_span_id FROM agent_tool_call WHERE trace_id=%s", (trace_id,),
    )
    assert len(rows) == 2 and {row["evidence_span_id"] for row in rows} == set(physical)
    for row in rows:
        span = physical[row["evidence_span_id"]]
        args = json.loads(_payload(run.principal, trace_id, span["input_payload_id"]))
        assert linked_commands[span["span_id"]] == args["requests"][0]["symbols"][0]
    totals = storage.read_trace(run.principal, trace_id)["calls"]
    assert (totals["tool_executions"], totals["tool_consumptions"]) == (2, 3)
    delivered = [event for event in storage.event_page(run.principal, trace_id, limit=100, after_seq=0)
                 if event["event_type"] == "tool.framework.delivery"]
    assert len(delivered) == 3 and len({event["data"]["action_call_id"] for event in delivered}) == 3
    [reused] = [event["data"] for event in delivered if event["data"]["reused"]]
    [origin] = [
        event["data"] for event in delivered
        if not event["data"]["reused"] and linked_commands[event["data"]["raw_tool_span_id"]] == "600519.SH"
    ]
    assert reused["raw_tool_span_id"] == origin["raw_tool_span_id"]
    assert reused["raw_tool_payload_id"] == origin["raw_tool_payload_id"]
    assert reused["consumption_span_id"] != origin["consumption_span_id"]
    assert reused["consumed_payload_id"] != origin["consumed_payload_id"]
    page = storage.read_chunk(run.principal, trace_id, reused["consumed_payload_id"], 0)
    assert page["source_payload_id"] == origin["consumed_payload_id"]


def test_tool_carrier_budget_links_raw_framework_and_actual_model_input(
    trace_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用实际框架命令核对完整预览、结构裁剪、预览省略和跨分块原文。"""
    from client.app import supervisor
    from client.app.chat_budget import ENV_ROUNDS
    from client.app.role_agents import _ensure_framework_patches
    from client.tools import manager

    _ensure_framework_patches()
    monkeypatch.setenv(ENV_ROUNDS, "11")
    large_code, small_code, structured_code = "600519.SH", "000001.SZ", "300750.SZ"
    full_text = "逐条原文" * 23_000 + "归档末尾验收"
    small_text = "简短现价验收"
    columns = {f"字段{i:02d}": i for i in range(44)}
    series = list(range(45))
    requests: list[bytes] = []
    pre_send: list[int] = []

    def get_intraday_data(code: str) -> dict[str, Any]:
        """用实际注册边界返回两种大小的隔离样本。"""
        if code == structured_code:
            return {"data": {"code": code, "列": columns, "序列": series}}
        return {"data": {"code": code, "text": full_text if code == large_code else small_text}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            if len(requests) == 1:
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": f"proof-call-{index}", "type": "function", "function": {
                        "name": "get_intraday_data", "arguments": json.dumps({"code": code}),
                    }} for index, code in enumerate((large_code, small_code, structured_code))
                ]}
                reason = "tool_calls"
            else:
                events = storage.event_page(run.principal, trace_id, after_seq=0, limit=120)
                pre_send.append(sum("tool_input" in (event["data"] or {}) for event in events))
                message = {"role": "assistant", "content": "已读取样本。"}
                reason = "stop"
            body = json.dumps({
                "id": f"tool-carrier-{len(requests)}", "model": "proof-local", "created": 1,
                "object": "chat.completion", "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            }, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setattr(manager._actions["get_intraday_data"], "func", get_intraday_data)
    with _upstream(Handler) as base, evidence.execution("test.action_carrier", trace_id=trace_id) as run:
        agent = _agent(base, stream=False)
        agent.settings.set("action.protocol", "native_tool_calls")
        agent.action_func(manager.get_turn_action_func("get_intraday_data"))
        answer = asyncio.run(supervisor._run_role_once(agent, "查询三条数据。", role="工具验收", timeout=15))
    assert answer == "已读取样本。" and len(requests) == 2 and pre_send == [1]
    events = storage.event_page(run.principal, trace_id, limit=120, after_seq=0)
    [loop] = [event["data"]["tool_rounds_budget"] for event in events
              if "tool_rounds_budget" in (event["data"] or {})]
    assert loop == {"limit": 11, "unit": "rounds", "source": "env", "setting": ENV_ROUNDS}
    assert b"'max_rounds': 11" in requests[1]
    [model_input] = [event for event in events if "tool_input" in (event["data"] or {})]
    data = model_input["data"]["tool_input"]
    assert data["inspection_complete"] is True and not data["unmatched"]
    spans = storage.span_page(run.principal, trace_id, limit=120)
    [attempt] = [span for span in spans if span["span_id"] == model_input["span_id"]]
    assert attempt["kind"] == "model_attempt" and attempt["logical_request_id"]
    assert attempt["input_payload_id"] == model_input["payload_id"]
    saved_request = _payload(run.principal, trace_id, model_input["payload_id"]).encode()
    allowed_request = _http_body(requests[1], "json", run.credential_values())
    assert sha256(saved_request).digest() == sha256(allowed_request).digest()
    assert len(data["observed"]) == 6
    assert sum(".done_plans[" in item["location"] for item in data["observed"]) == 3
    assert sum(".last_round_result[" in item["location"] for item in data["observed"]) == 3
    rows = {item["action_call_id"]: item for item in data["observed"]}
    deliveries = [event for event in events if event["event_type"] == "tool.framework.delivery"]
    assert len(deliveries) == len(rows) == 3
    for event in deliveries:
        info = event["data"]
        observed = rows[info["action_call_id"]]
        assert observed["framework_payload_id"] == event["payload_id"]
        assert observed["raw_tool_payload_id"] == info["raw_tool_payload_id"]
        raw = json.loads(_payload(run.principal, trace_id, info["raw_tool_payload_id"]))["data"]
        archived = json.loads(_payload(run.principal, trace_id, event["payload_id"]))
        framework, projection = archived["record"], archived["initial_preview_projection"]
        assert framework["action_call_id"] == info["action_call_id"]
        assert info["budgets"]["utf8_json_bytes"]["action_carrier"] == 32000
        assert info["budgets"]["preview_collection_limits"]["items_per_list"] == 40
        assert observed["tool"] == "get_intraday_data"
        assert projection["original_utf8_json_bytes"] >= projection["preview_utf8_json_bytes"]
        if raw["code"] == large_code:
            assert raw["text"] == full_text and observed["preview_omitted"] is True
            assert observed["sdk_preview_meta"]["original_size"] > 262144
            assert "归档末尾验收".encode() not in requests[1]
            assert {"path": ["data", "text"], "omitted_char_range": [32000, len(full_text)]} in projection["changes"]
            page = storage.read_chunk(run.principal, trace_id, info["raw_tool_payload_id"], 0)
            assert page["chunk_count"] > 1
        elif raw["code"] == small_code:
            assert raw == {"code": small_code, "text": small_text}
            assert framework["result"]["result_preview"]["data"] == raw
            assert observed["sdk_preview_meta"]["truncated"] is False
            assert observed["matches_initial_preview"] is True and projection["changes"] == []
            assert small_text.encode() in requests[1]
        else:
            assert raw == {"code": structured_code, "列": columns, "序列": series}
            assert projection["changes"] == [
                {"path": ["data", "列"], "omitted_keys": [f"字段{i:02d}" for i in range(40, 44)]},
                {"path": ["data", "序列"], "omitted_item_range": [40, 45]},
            ]
            visible = framework["result"]["result_preview"]["data"]
            assert visible["序列"] == series[:40] + ["... 5 more items"]
            assert list(visible["列"]) == list(columns)[:40] + ["..."]
            assert observed["matches_initial_preview"] is True


def test_preview_path_keys_use_archive_redaction() -> None:
    """字段名作为路径段交给脱敏器，含斜杠和波浪号的凭据也能逐值清理。"""
    from client.infra.agently_tool_evidence import _preview_changes
    from client.infra.evidence_payload import REDACTED, prepare_payload

    secret = "fixture-secret/mixed~1234"
    rows = list(range(45))
    changes = list(_preview_changes({secret: rows}, {secret: rows[:40] + ["... 5 more items"]}))
    payload = prepare_payload(
        changes, label="工具预览裁剪路径", format="json", max_bytes=4096, chunk_bytes=1024,
        retained_until=None, secrets=(secret,),
    )
    text = b"".join(payload.chunks).decode("utf-8")
    assert payload.redacted and secret not in text
    assert json.loads(text) == [{"path": [REDACTED], "omitted_item_range": [40, 45]}]



@pytest.mark.parametrize("label", ["sse_manifest", "actual_tool_result"])
def test_stored_stream_checksum_preserves_only_the_manifest_digest(label: str) -> None:
    """真实流摘要中的连续数字须可复算，自由文本和非清单字段仍按常规脱敏。"""
    from client.infra.evidence_payload import prepare_payload
    from client.infra.log_redaction import sanitize_text

    checksum = sha256(b"sample-173").hexdigest()
    masked = sanitize_text(checksum)
    assert masked != checksum
    data = {"stored_body_sha256": checksum, "message": checksum}
    payload = prepare_payload(data, label=label, format="json", max_bytes=4096, chunk_bytes=1024,
                              retained_until=None, secrets=())
    actual = json.loads(b"".join(payload.chunks))
    assert actual["stored_body_sha256"] == (checksum if label == "sse_manifest" else masked)
    assert actual["message"] == masked


def test_disconnected_consumer_keeps_business_result_and_unknown_delivery(trace_id: str) -> None:
    """生成器被关闭后继续既有业务收尾，但其后帧不计为已交付。"""
    from client.app.chat_api import sse_event
    from client.app.chat_evidence import observe_turn

    completed = []

    def frames() -> Generator[str, None, None]:
        yield sse_event("chunk", {"content": "第一个片段。"})
        completed.append(True)
        yield sse_event("done", {"reason": "stop"})

    stream = observe_turn(
        frames(), entrypoint="test", trace_id=trace_id, session_id="disconnected",
        origin_trace_id=None, inputs={"message": "请求"}, cancel_work=lambda: False,
    )
    offered = next(stream)
    assert evidence.current_run() is None
    stream.close()
    assert completed == [True]
    principal = evidence.default_principal()
    root = storage.read_trace(principal, trace_id)
    assert (root["status"], root["outcome"]) == ("succeeded", "completed")
    events = storage.event_page(principal, trace_id, limit=50, after_seq=0)
    closed = next(row for row in events if row["event_type"] == "sse.delivery.closed")["data"]
    assert closed["last_confirmed_handoff_to"] == 0 and closed["offered_to"] == len(offered.encode("utf-8"))
    assert closed["delivery_state"] == "unknown"
    assert not any(row["event_type"] == "sse.delivery.handed_off" for row in events)


_MULTITURN_PROVIDER = "opencode.ai/deepseek-v4.1-flash"
_MULTITURN_BASE_URL = "https://opencode.ai/zen/go/v1"
_MULTITURN_MAX_REQUESTS = 6
_MULTITURN_ATTEMPT_KEY = "spec113_observed_attempt"


@dataclass(slots=True)
class _ObservedAttempt:
    """只在进程内保留用于独立对账的实际请求与响应。"""

    trace_id: str
    span_id: str
    request_body: bytes = field(repr=False)
    response_body: bytearray = field(default_factory=bytearray, repr=False)
    response_received: bool = False


def _observe_multiturn_http(
    monkeypatch: pytest.MonkeyPatch, base_url: str, model: str, *, limit: int = _MULTITURN_MAX_REQUESTS,
) -> list[_ObservedAttempt]:
    """在每次实际发送前限制目标和次数，并对照实际读取的响应实体。"""
    assert 1 <= limit <= _MULTITURN_MAX_REQUESTS
    endpoint = httpx.URL(base_url.rstrip("/") + "/chat/completions")
    attempts: list[_ObservedAttempt] = []
    lock = Lock()
    original_send = httpx.AsyncClient._send_single_request
    original_start = agently_evidence.start_http_attempt

    def tag_attempt(request: httpx.Request, **options: Any) -> ModelAttempt | None:
        attempt = original_start(request, **options)
        if attempt is not None:
            request.extensions[_MULTITURN_ATTEMPT_KEY] = (attempt.span.run.trace_id, attempt.span.span_id)
        return attempt

    async def observe_send(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url == endpoint, "多轮验收请求超出目标范围"
        body = await request.aread()
        assert json.loads(body)["model"] == model, "多轮验收请求使用了未选定的模型"
        identity = request.extensions.get(_MULTITURN_ATTEMPT_KEY)
        assert identity is not None, "模型实际发送未关联证据"
        trace_id, span_id = identity
        trial = _ObservedAttempt(trace_id, span_id, body)
        with lock:
            assert len(attempts) < limit, "多轮验收已达到实际请求上限"
            attempts.append(trial)
        response = await original_send(client, request)
        trial.response_received = True
        if response.is_stream_consumed:
            trial.response_body.extend(response.content)
        else:
            original_bytes = response.aiter_bytes

            async def observe_bytes(chunk_size: int | None = None) -> AsyncIterator[bytes]:
                source = cast(AsyncGenerator[bytes, None], original_bytes(chunk_size))
                async with aclosing(source):
                    async for piece in source:
                        trial.response_body.extend(piece)
                        yield piece

            response.aiter_bytes = observe_bytes  # type: ignore[method-assign]
        return response

    monkeypatch.setattr(agently_evidence, "start_http_attempt", tag_attempt)
    monkeypatch.setattr(httpx.AsyncClient, "_send_single_request", observe_send)
    return attempts


def _assert_sse_round_trip(
    principal: str, trace: str, events: list[dict[str, Any]], wire: bytes | bytearray,
    secrets: tuple[str, ...], *, eof: bool = False,
) -> str:
    """用观测到的协议帧生成允许保存的正文，核对每批偏移、内容和摘要。"""
    projection = SseArchive()
    digest = sha256()
    for index, event in enumerate(events):
        meta = event["data"]
        assert projection.received == meta["received_from"] < meta["received_to"] <= len(wire)
        piece = bytes(wire[meta["received_from"]:meta["received_to"]])
        terminal = piece.startswith(b"event: done\n") or (eof and index == len(events) - 1)
        expected = projection.append(piece, secrets, terminal=terminal)
        body = _payload(principal, trace, event["payload_id"]).encode()
        assert sha256(body).digest() == sha256(expected.body.body).digest()
        assert meta["redacted_frames"] == expected.metadata["redacted_frames"]
        digest.update(body)
    assert projection.received == len(wire)
    return digest.hexdigest()


def _assert_multiturn_archive(
    principal: str, trace_ids: list[str], observed: list[_ObservedAttempt], secrets: tuple[str, ...],
) -> dict[str, _ObservedAttempt]:
    """逐次核对归属、实际请求、响应实体和流式清单。"""
    attempts = {(trace_id, row["span_id"]): row for trace_id in trace_ids
                for row in storage.span_page(principal, trace_id, limit=300) if row["kind"] == "model_attempt"}
    assert set(attempts) == {(trial.trace_id, trial.span_id) for trial in observed}
    by_request: dict[str, _ObservedAttempt] = {}
    for trial in observed:
        attempt = attempts[trial.trace_id, trial.span_id]
        request_id = attempt["input_payload_id"]
        by_request[request_id] = trial
        expected_request = _http_body(trial.request_body, "json", secrets)
        assert sha256(_payload(principal, trial.trace_id, request_id).encode()).digest() == sha256(expected_request).digest()
        output_id = attempt["output_payload_id"]
        if not trial.response_received:
            assert attempt["response_presence"] == "not_received" and output_id is None
            continue
        assert output_id is not None
        response = storage.read_chunk(principal, trial.trace_id, output_id, 0)
        assert response["capture_complete"]
        if response["label"] == "sse_manifest":
            manifest = json.loads(_payload(principal, trial.trace_id, output_id))
            events = storage.event_page(principal, trial.trace_id, limit=500, after_seq=0, span_id=trial.span_id)
            chunks = [row for row in events if row["event_type"] == "model.stream.chunk"]
            assert len(chunks) == manifest["chunk_count"]
            assert manifest["received_bytes"] == manifest["committed_bytes"] == len(trial.response_body)
            digest = _assert_sse_round_trip(
                principal, trial.trace_id, chunks, trial.response_body, secrets, eof=manifest["transport_eof"],
            )
            assert manifest["stored_body_sha256"] == digest
        else:
            assert response["label"] == "raw_http_response"
            expected_body = _http_body(bytes(trial.response_body), "json", secrets)
            assert sha256(_payload(principal, trial.trace_id, output_id).encode()).digest() == sha256(expected_body).digest()
    return by_request


def test_explicit_role_outputs_link_to_the_actual_summary_request(trace_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """用两次角色请求和一次真实框架汇总验证产出引用与实际采用顺序。"""
    from client.app.supervisor import run_supervisor

    texts = {"charles-data": "样本成交额为二十。", "zoe-analysis": "样本成交量为三十。"}
    conclusion = "已汇总两份样本。"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            request = self.rfile.read(int(self.headers["Content-Length"]))
            text = next((text for role, text in texts.items() if f"职责：{role}".encode() in request), conclusion)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse(text) + _sse(reason="stop") + b"data: [DONE]\n\n")

    with _upstream(Handler) as base, evidence.execution("test.supervisor_summary", trace_id=trace_id) as run:
        trials = _observe_multiturn_http(monkeypatch, base, "proof-local")
        agents = {role: _agent(base, stream=True) for role in texts}
        for role, agent in agents.items():
            agent.set_agent_prompt("system", f"职责：{role}")
        result = asyncio.run(run_supervisor(
            "汇总两份样本。", role_agents=agents, supervisor_agent=_agent(base, stream=True), force_roles=list(texts),
        ))

    assert result["final_text"] == conclusion
    assert result["results"] == [{"role": role, "text": text, "error": None} for role, text in texts.items()]
    assert len(trials) == 3
    requests = _assert_multiturn_archive(run.principal, [trace_id], trials, ("spec113-test-credential",))
    events = storage.event_page(run.principal, trace_id, limit=150, after_seq=0)
    [summary] = [row for row in events if row["payload_label"] == "summary_context"]
    sources = summary["data"]["role_output_sources"]
    assert [(source["role"], source["block_index"]) for source in sources] == list(zip(texts, range(2)))
    delivered = {row["span_id"]: row["payload_id"] for row in events if row["payload_label"] == "role_delivered_text"}
    for source in sources:
        payload_id = delivered[source["source_span_id"]]
        assert payload_id == source["source_payload_id"]
        assert _payload(run.principal, trace_id, payload_id) == texts[source["role"]]
    [attempt] = [row for row in events if row["payload_label"] == "actual_http_request"
                 and row["data"]["context_payload_id"] == summary["payload_id"]]
    request = requests[attempt["payload_id"]].request_body
    first, second = texts.values()
    assert request.index(first.encode()) < request.index(second.encode())
    [answer] = [row for row in events if row["payload_label"] == "summary_output"]
    assert json.loads(_payload(run.principal, trace_id, answer["payload_id"]))["delivered_text"] == conclusion


@pytest.mark.parametrize("limit", [5, 6])
def test_multiturn_transport_rejects_unapproved_targets_and_excess_requests(
    monkeypatch: pytest.MonkeyPatch, limit: int,
) -> None:
    """使用本地进程内传输验证重定向目标、错误模型及超额发送均被拦截。"""
    base = "http://127.0.0.1:18571/v1"
    attempts = _observe_multiturn_http(monkeypatch, base, "proof-local", limit=limit)
    dispatched: list[bool] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        dispatched.append(True)
        return httpx.Response(200, json={"proof": True})

    async def send() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            async def request(path: str, model: str) -> httpx.Response:
                return await client.post(
                    base + path, json={"model": model}, extensions={_MULTITURN_ATTEMPT_KEY: ("trace", "span")},
                )

            with pytest.raises(AssertionError, match="目标范围"):
                await request("/redirected", "proof-local")
            with pytest.raises(AssertionError, match="未选定的模型"):
                await request("/chat/completions", "other")
            for _ in range(limit):
                assert (await request("/chat/completions", "proof-local")).status_code == 200
            with pytest.raises(AssertionError, match="请求上限"):
                await request("/chat/completions", "proof-local")

    asyncio.run(send())
    assert len(dispatched) == len(attempts) == limit


@pytest.mark.parametrize(("explicit_reply", "configured_provider"), [
    pytest.param(True, False, id="targeted-clarification"),
    pytest.param(False, False, id="natural-reply"),
    pytest.param(True, True, id="configured-provider", marks=pytest.mark.skipif(
        os.environ.get("QTRADER_SPEC113_LIVE_TARGET") != _MULTITURN_PROVIDER,
        reason="指定供应商试次需单独授权并显式启用",
    )),
])
def test_main_app_multiturn_links_clarification_memory_research_and_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_reply: bool, configured_provider: bool, quote_clock: str,
) -> None:
    """通过主应用、真实 Agently 和测试库，对照三轮请求与实际采用的资料。"""
    from client.app import agent, chat_api, role_agents
    from client.app.server import create_app
    from client.infra import agent_observability, tracing
    from client.services import agent_memory, chat_prompts, chat_subtasks
    from client.services.local_db import get_db
    from client.services.rag import embedding, reranker, retriever
    from client.services.rag.chunker import Chunk
    from client.services.rag.vector_store import Hit, MySQLVectorStore
    from client.tools import manager
    from tests.eval.runner import _parse_sse

    first_question = "先查股票报价，标的稍后给你。另外解释一下股息率。"
    second_question = "600519"
    query = "玄鹭产线验证试验"
    third_question = f"刚才查的股票，请检索本地研报验证{query}的产出，按我的引用偏好给我来源。"
    confirmation = f"对，刚才查的是 600519.SH。请继续检索本地研报验证{query}的产出，按我的引用偏好给我来源。"
    expected_history = [first_question, second_question]
    principal = evidence.default_principal()
    tag = uuid4().hex
    resume_path: Path | None = None
    resume_contents = ""
    trace_ids: list[str] = []
    resume_file = os.environ.get("QTRADER_SPEC113_LIVE_RESUME_SESSION") if configured_provider else None
    if resume_file:
        resume_path = Path(resume_file).resolve()
        assert resume_path.is_relative_to(tmp_path.parent.parent.resolve()) and resume_path.suffix == ".jsonl"
        assert UUID(resume_path.stem).hex == resume_path.stem
        resume_contents = resume_path.read_text(encoding="utf-8")
        meta, *messages = map(json.loads, resume_contents.splitlines())
        expected_history.append(third_question)
        assert meta["key"] == resume_path.stem
        assert [row["content"] for row in messages if row["role"] == "user"] == expected_history
        trace_ids = [row["trace_id"] for row in messages if row["role"] == "assistant"]
        roots = storage.list_traces(principal, session_id=resume_path.stem, entrypoint="chat.web", limit=4)
        assert [row["trace_id"] for row in reversed(roots)] == trace_ids
        assert [row["outcome"] for row in reversed(roots)] == ["needs_clarification", "completed", "needs_clarification"]
        [pending] = meta["pending_tasks"]
        assert pending["origin_trace_id"] == trace_ids[-1]
        previous_events = storage.event_page(principal, trace_ids[-1], limit=500, after_seq=0)
        [event] = [row for row in previous_events if row["event_type"] == "memory.retrieval.candidates"]
        [memory] = json.loads(_payload(principal, trace_ids[-1], event["payload_id"]))
        source_session = memory["memory"]["source_session"]
        assert source_session.startswith("spec113-")
        tag = UUID(source_session.removeprefix("spec113-")).hex
    rule = f"虚构验收偏好 {tag[:8]}，研报摘要须带可核验来源。"
    source = f"{query}，试验记录为 27 箱，材料为验收用虚构研报。"
    # 用短路径段保留唯一性，避免随机编号误命中手机号码脱敏规则。
    report_path = "-".join(tag[index:index + 8] for index in range(0, len(tag), 8))
    url = f"https://example.test/report/{report_path}"
    version = sha256(source.encode()).hexdigest()
    quotes: list[str] = []
    model_trials: list[_ObservedAttempt] = []
    served = 0
    model = "proof-local"
    config: dict[str, Any] = {}
    request_limit = _MULTITURN_MAX_REQUESTS
    plan_effort: str | None = None
    if configured_provider:
        configured = role_agents._load_model_config()
        assert configured is not None, "缺少配置供应商的运行参数"
        config = configured
        assert config["provider"] == "openai"
        assert config["base_url"].rstrip("/") == _MULTITURN_BASE_URL, "配置供应商的地址已变更"
        model = _MULTITURN_PROVIDER.partition("/")[2]
        assert config["model_name"] == model, "配置供应商的模型已变更"
        request_limit = int(os.environ.get("QTRADER_SPEC113_LIVE_REQUEST_LIMIT", str(_MULTITURN_MAX_REQUESTS)))
        plan_effort = os.environ.get("QTRADER_SPEC113_LIVE_PLAN_EFFORT")
        assert plan_effort is None or plan_effort in {"none", "low", "high", "max"}
    proposals = [
        {"tasks": [{"kind": "quote", "question": "查股票报价"},
                   {"kind": "direct", "question": "解释股息率", "answer": "股息率表示股息与股价的比率。"}]},
        {"tasks": [{"kind": "role", "role": "charles-data", "stock": "600519",
                   "report_evidence": "content", "memory_request": "按我的引用偏好",
                   "question": f"查询 600519 的{query}本地研报，按我的引用偏好附来源。"}]},
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            nonlocal served
            wire = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = served
            served += 1
            reason = "stop"
            if index < len(proposals):
                if not wire.get("stream"):
                    _structured_reply(self, wire, proposals[index])
                    return
                stream = _sse(json.dumps(proposals[index], ensure_ascii=False))
            elif index == len(proposals):
                reason = "tool_calls"
                call = {"index": 0, "id": "spec113_research", "type": "function", "function": {
                    "name": "search_research_kb",
                    "arguments": json.dumps({"query": query, "stock_code": "600519.SH", "top_k": 1}, ensure_ascii=False),
                }}
                chunk = {"id": "proof-role", "model": "proof-local", "object": "chat.completion.chunk", "created": 1,
                         "choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": None}]}
                stream = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
            else:
                stream = _sse(f"验收研报记录 27 箱。[原始研报]({url})。")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(stream + _sse(reason=reason) + b"data: [DONE]\n\n")

    class LocalVectors:
        """固定夹具向量使用独立维度，模型和检索仍从真实入口执行。"""

        name = "local-evidence-fixture"
        dim = 257
        vector = [1.0] + [0.0] * (dim - 1)

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [self.vector.copy() for _ in texts]

    from tests import stock_indicator_fixtures as indicator_fixtures
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", indicator_fixtures.arguments)

    def quote(requests: list[dict[str, Any]], **_kwargs: Any) -> dict[str, Any]:
        group = requests[0]
        code = group["symbols"][0]
        assert code == "600519.SH", "本次验收只读取虚构行情的标的"
        quotes.append(code)
        return indicator_fixtures.result("quote", group, {"data": {"code": code, "last_price": 100.0, "change_pct": 0.4, "as_of": quote_clock,
                         "status": "market_closed"}})

    provider = LocalVectors()
    db = get_db("live")
    assert db.execute("SELECT DATABASE() AS name")[0]["name"].casefold() == "qtrader_test"
    assert not db.execute("SELECT id FROM agent_knowledge WHERE embedding_dim=%s LIMIT 1", (provider.dim,))
    vector_store = MySQLVectorStore(db)
    original_keyword = retriever.bm25_search
    original_vector = vector_store.search
    original_tool = chat_subtasks.call_tool

    def keyword(db: Any, query: str, top_k: int, filters: dict | None = None) -> tuple[list[Hit], str]:
        hits, mode = original_keyword(db, query, top_k, filters)
        return [hit for hit in hits if hit.doc_id == doc_id], mode

    def vector(query: list[float], top_k: int = 50, filters: dict | None = None) -> list[Hit]:
        return [hit for hit in original_vector(query, top_k, filters) if hit.doc_id == doc_id]

    def scoped_tool(name: str, **kwargs: Any) -> Any:
        assert name == "fin_base_stock_indicator_query", "本次验收只读取准备好的报价"
        return original_tool(name, **kwargs)

    def reject_plan(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("本次验收不生成交易计划")

    monkeypatch.setenv("QTRADER_DISABLE_MCP", "1")
    session_dir = tmp_path / "sessions"
    if resume_path is not None:
        session_dir.mkdir()
        (session_dir / resume_path.name).write_text(resume_contents, encoding="utf-8")
    monkeypatch.setattr(chat_api, "_SESSION_DIR", session_dir)
    monkeypatch.setattr(chat_api, "_auto_archive_enabled", lambda: False)
    monkeypatch.setattr(chat_api, "_memory_inject_config", lambda: {"enabled": True, "top_k": 1, "min_similarity": 0.9})
    monkeypatch.setattr(agent_observability, "_load_config", lambda: {
        "enabled": True, "jsonl": True, "dir": str(tmp_path / "telemetry"),
    })
    monkeypatch.setattr(tracing, "setup_tracing", lambda **_options: None)
    monkeypatch.setattr(embedding, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(retriever, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(retriever, "get_vector_store", lambda: vector_store)
    monkeypatch.setattr(retriever, "bm25_search", keyword)
    monkeypatch.setattr(vector_store, "search", vector)
    monkeypatch.setattr(reranker, "get_reranker", reranker.NoOpReranker)
    monkeypatch.setattr(chat_subtasks, "call_tool", scoped_tool)
    monkeypatch.setattr(chat_subtasks, "prepare_plan_confirmation", reject_plan)
    monkeypatch.setattr(role_agents, "role_tool_names", lambda _role: ["search_research_kb"])
    monkeypatch.setattr(manager._actions["fin_base_stock_indicator_query"], "func", quote)

    memory_id = agent_memory.save_knowledge("rule", rule, source_session=f"spec113-{tag}")
    doc_id = 0
    try:
        execute_write("UPDATE agent_knowledge SET embedding=%s, embedding_model=%s, embedding_dim=%s WHERE id=%s",
                      (struct.pack(f"<{provider.dim}f", *provider.vector), provider.name, provider.dim, memory_id))
        agent_memory.clear_matrix_cache()
        doc_id = db.execute_insert(
            "INSERT INTO kb_document (source_type,source_id,stock_code,title,text,url,content_hash,char_len) "
            "VALUES ('report',%s,'600519.SH',%s,%s,%s,%s,%s)",
            (tag, query, source, url, version, len(source)),
        )
        vector_store.upsert(doc_id, [Chunk(0, source, len(source), "", 0, len(source), version, 1, None)],
                            provider.embed([source]), model=provider.name, dim=provider.dim)
        upstream = nullcontext(_MULTITURN_BASE_URL) if configured_provider else _upstream(Handler)
        with upstream as base:
            model_trials = _observe_multiturn_http(monkeypatch, base, model, limit=request_limit)
            if not configured_provider:
                config = {"provider": "openai", "base_url": base, "model_name": model, "api_key": "spec113-test"}
                model_file = tmp_path / "model.yaml"
                model_file.write_text(json.dumps({"model": config}), encoding="utf-8")
                monkeypatch.setattr(agent, "SETTINGS_PATH", model_file)
                # 本地供应商的路由阶段也使用本用例的模型，实际 HTTP 守卫仍逐请求校验。
                monkeypatch.setattr(chat_prompts, "checked_section", lambda name: {
                    "model_stages": {"task_plan": {"model_name": model}},
                })
                chat_prompts.chat_prompt_snapshot.cache_clear()
                monkeypatch.setenv("LLM_API_KEY", "spec113-test")
            monkeypatch.setattr(agent, "_agent", None)
            if plan_effort is not None:
                main_agent: Any = agent.get_agent()
                assert main_agent is not None
                main_agent.settings.set("qtrader.task_plan_reasoning_effort", plan_effort)
            api_key = config["api_key"]
            secrets = (f"Bearer {api_key}", api_key)
            role_agent = role_agents.build_role_agent(
                "charles-data", model_cfg=config, required_tool="search_research_kb",
            )

            def research_role(role: str, *, required_tool: str | None = None) -> Any:
                assert (role, required_tool) == ("charles-data", "search_research_kb"), "正文核验只授予研报检索工具"
                return role_agent

            monkeypatch.setattr(role_agents, "get_role_agent", research_role)
            application = create_app()
            http = application.test_client()
            requests: dict[str, _ObservedAttempt] = {}

            def turn(message: str, **data: str) -> dict[str, Any]:
                start = monotonic()
                response = http.post("/api/agent/chat-stream", json={"message": message, **data})
                assert response.status_code == 200
                body = response.get_data()
                result = _parse_sse(body.splitlines(), started=start)
                trace = result["trace_id"]
                assert trace, "缺少本次普通会话的 Trace"
                trace_ids.append(trace)
                events = storage.event_page(principal, trace, limit=500, after_seq=0)
                delivery = [row for row in events if row["event_type"] == "sse.delivery.intent"]
                _assert_sse_round_trip(principal, trace, delivery, body, secrets)
                handed_off = [row["data"] for row in events if row["event_type"] == "sse.delivery.handed_off"]
                assert [row["payload_id"] for row in handed_off] == [row["payload_id"] for row in delivery]
                assert handed_off[-1]["to"] == len(body) and handed_off[-1]["boundary"] == "wsgi"
                trials = [trial for trial in model_trials if trial.trace_id == trace]
                requests.update(_assert_multiturn_archive(principal, [trace], trials, secrets))
                assert not result["execution_error"]
                return result

            if resume_path is not None:
                session = resume_path.stem
                final = turn(confirmation, session_id=session)
            else:
                first = turn(first_question)
                session = first["session_id"]
                saved = http.get(f"/api/agent/sessions/{session}/messages").get_json()
                [card] = saved["clarifications"]
                assert [(task["kind"], task["status"]) for task in first["outcomes"]] == [
                    ("quote", "waiting_clarification"), ("direct", "completed"),
                ]
                if explicit_reply:
                    second = turn(second_question, session_id=session, clarification_id=card["id"])
                else:
                    proposals.insert(1, {"tasks": [{
                        "kind": "quote", "stock": "600519", "question": "补充报价标的", "resume_id": card["id"],
                    }]})
                    second = turn(second_question, session_id=session)
                assert [(task["kind"], task["status"]) for task in second["outcomes"]] == [("quote", "completed")]
                final = turn(third_question, session_id=session)
                if configured_provider and [(task["kind"], task["status"]) for task in final["outcomes"]] == [
                    ("clarify", "waiting_clarification"),
                ]:
                    expected_history.append(third_question)
                    final = turn(confirmation, session_id=session)
            assert [(task["kind"], task["status"]) for task in final["outcomes"]] == [("role", "completed")]
            assert "27" in final["final_text"] and url in final["final_text"]
            port = application.config["EXECUTION_EVIDENCE_PORTS"][0]
            first_trace, second_trace = trace_ids[:2]
            relations = []
            for origin, peer, direction in ((first_trace, second_trace, "continuation"), (second_trace, first_trace, "origin")):
                linked = http.get(f"/api/local/observability/executions/{origin}/clarifications",
                                  base_url=f"http://127.0.0.1:{port}")
                assert linked.status_code == 200
                [relation] = linked.get_json()["data"]["items"]
                assert (relation["peer_trace_id"], relation["direction"]) == (peer, direction)
                relations.append(relation["clarification_id"])
            assert relations[0] == relations[1]
        assert quotes == ([] if resume_path is not None else ["600519.SH"])
        if not configured_provider:
            assert served == len(model_trials) == len(proposals) + 2
        research_declared = False
        for trial in model_trials:
            functions = [tool["function"] for tool in json.loads(trial.request_body).get("tools", [])
                         if tool["type"] == "function"]
            names = [function["name"] for function in functions]
            assert len(names) == len(set(names)), "实际请求重复声明同名工具"
            for function in functions:
                if function["name"] == "search_research_kb":
                    assert function["parameters"] == manager.get_info("search_research_kb")["args"]
                    research_declared = True
        assert research_declared
        assert all(storage.read_trace(principal, identifier)["evidence_state"] == "complete" for identifier in trace_ids)
        assert storage.read_trace(principal, trace_ids[1])["origin_trace_id"] == (trace_ids[0] if explicit_reply else None)
        final_trace = trace_ids[-1]
        final_events = storage.event_page(principal, final_trace, limit=500, after_seq=0)
        row_by_kind = {row["event_type"]: row for row in final_events}
        selected = row_by_kind["context.history_selected"]
        assert selected["data"]["source_trace_ids"] == trace_ids[:-1]
        history_reference = {"source_payload_id": selected["payload_id"]}
        for label in ("task_split_input", "role_context"):
            [stage] = [row for row in final_events if row["event_type"] == "span.started" and row["payload_label"] == label]
            assert stage["data"]["history_source"] == history_reference
            if label == "task_split_input":
                assert rule not in _payload(principal, final_trace, stage["payload_id"])
        assert [turn["content"] for turn in json.loads(_payload(principal, final_trace, selected["payload_id"]))
                if turn["role"] == "user"] == expected_history
        assert rule in _payload(principal, final_trace, row_by_kind["memory.context.built"]["payload_id"])
        assert any(rule.encode() in trial.request_body for trial in model_trials if trial.trace_id == final_trace)
        [retrieval] = [row for row in final_events if row["event_type"] == "span.started"
                       and row["payload_label"] == "retrieval_request"]
        retrieval_args = json.loads(_payload(principal, final_trace, retrieval["payload_id"]))
        assert query in "".join(retrieval_args["query"].split())
        assert (retrieval_args["stock_code"], retrieval_args["source_type"]) == ("600519.SH", "report")
        [passed] = json.loads(_payload(principal, final_trace, row_by_kind["rag.model.input"]["payload_id"]))
        assert passed["text"] == source and passed["source"]["url"] == url
        assert passed["text_sha256"] == version
        consumer = requests[passed["request_payload_id"]]
        assert consumer.trace_id == final_trace and source.encode() in consumer.request_body
        assert not json.loads(consumer.request_body).get("tools")
        [citation] = json.loads(_payload(principal, final_trace, row_by_kind["rag.answer.citations"]["payload_id"]))
        assert citation["status"] == "matched_chunk" and citation["sources"][0]["chunk_id"] == passed["chunk_id"]
        assert row_by_kind["sse.delivery.handed_off"]["data"]["boundary"] == "wsgi"
    finally:
        if configured_provider:
            identifiers = list(dict.fromkeys([*trace_ids, *(trial.trace_id for trial in model_trials)]))
            print(f"113 供应商试次 {tag}，Trace {','.join(identifiers)}，实际请求 {len(model_trials)}")
        else:
            chat_prompts.chat_prompt_snapshot.cache_clear()
            for identifier in trace_ids:
                execute_write("DELETE FROM agent_trace_run WHERE trace_id=%s", (identifier,))
        if doc_id:
            execute_write("DELETE FROM kb_chunk WHERE doc_id=%s", (doc_id,))
            execute_write("DELETE FROM kb_document WHERE id=%s", (doc_id,))
        execute_write("DELETE FROM agent_knowledge WHERE id=%s", (memory_id,))
        agent_memory.clear_matrix_cache()


def test_split_bearer_with_newline_is_protected() -> None:
    """SSE 两帧间的换行不能解除令牌前缀的保护。"""
    from client.infra.evidence_stream import SseArchive

    archive = SseArchive()
    front = archive.append(_sse("Authorization: Bearer\n"), ())
    back = archive.append(_sse("tokenvalue123456789") + b"data: [DONE]\n\n", ())
    assert front.body.redacted and back.body.redacted
    assert b"tokenvalue" not in front.body.body + back.body.body


def test_real_agently_capture_fault_does_not_retry_or_reach_parser(
    trace_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原始片段提交失败后，真实调用只有一次，片段未交给解析器。"""
    requests: list[bytes] = []
    parsed: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse("不能交付这个片段。") + b"data: [DONE]\n\n")

    original = storage.write_event

    def interrupted(identifier: str, principal: str, event_type: str, **fields: Any) -> storage.Receipt:
        if event_type == "model.stream.chunk":
            raise OSError("隔离库故障注入")
        return original(identifier, principal, event_type, **fields)

    monkeypatch.setattr(storage, "write_event", interrupted)

    async def consume(base_url: str) -> None:
        async for part in _text_stream(_agent(base_url, stream=True)):
            parsed.append(part)

    with _upstream(Handler) as base_url, pytest.raises(evidence.EvidenceError):
        with evidence.execution("test", trace_id=trace_id) as run:
            asyncio.run(asyncio.wait_for(consume(base_url), timeout=10))

    assert len(requests) == 1 and not parsed
    root = storage.read_trace(run.principal, trace_id)
    assert root["evidence_state"] == "failed"
    [attempt] = storage.span_page(run.principal, trace_id, limit=20)
    assert attempt["input_payload_id"] is not None and attempt["response_presence"] == "complete"
    assert attempt["output_payload_id"] is None and attempt["error_code"] == evidence.PERSIST_FAILURE


def test_automatic_memory_preserves_embedding_candidates_and_cache(trace_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 MySQL 记忆、线程查询和矩阵排序证明确切采用的内容与过滤原因。"""
    from client.app import chat_api
    from client.services import agent_memory
    from client.services.rag import embedding

    dimension = 113
    chosen_text = "用户确认的长期交易规则"
    removed_text = "相似度低的历史笔记"
    first = agent_memory.save_knowledge("rule", chosen_text, source_session="spec113-source")
    second = agent_memory.save_knowledge("lesson", removed_text, source_session="spec113-source")
    query_vector = [1.0] + [0.0] * (dimension - 1)
    other_vector = [0.0, 1.0] + [0.0] * (dimension - 2)
    vectors = ((first, query_vector), (second, other_vector))
    for memory_id, values in vectors:
        execute_write("UPDATE agent_knowledge SET embedding=%s, embedding_model=%s, embedding_dim=%s WHERE id=%s",
                      (struct.pack(f"<{dimension}f", *values), "proof-memory", dimension, memory_id))

    class Provider:
        name = "proof-memory"
        model = "proof-memory"

        def embed(self, texts: list[str]) -> list[list[float]]:
            active = evidence.current_run()
            assert active is not None and active.trace_id == trace_id
            assert texts == ["应采用哪条交易规则"]
            return [query_vector.copy()]

    monkeypatch.setattr(embedding, "get_embedding_provider", Provider)
    monkeypatch.setattr(chat_api, "_memory_inject_config", lambda: {"enabled": True, "top_k": 1, "min_similarity": 0.5})
    agent_memory.clear_matrix_cache()
    try:
        with evidence.execution("test", trace_id=trace_id) as run:
            for _ in range(2):
                result = chat_api._build_memory_context_if_enabled("应采用哪条交易规则")
                assert chosen_text in result and removed_text not in result
        events = storage.event_page(run.principal, trace_id, limit=100, after_seq=0)
        types = [row["event_type"] for row in events]
        assert types.count("memory.matrix.loaded") == types.count("memory.matrix.cache_hit") == 1
        assert types.count("memory.embedding.provider") == types.count("memory.context.built") == 2
        archived = next(row for row in events if row["event_type"] == "memory.retrieval.candidates")
        by_id = {item["memory"]["id"]: item for item in json.loads(_payload(run.principal, trace_id, archived["payload_id"]))}
        assert by_id[first]["decision"] == "adopted" and by_id[first]["memory"]["content"] == chosen_text
        assert by_id[second]["decision"] == "threshold" and by_id[second]["memory"]["content"] == removed_text
        assert by_id[first]["memory"]["source_session"] == "spec113-source"
    finally:
        execute_write("DELETE FROM agent_knowledge WHERE id IN (%s,%s)", (first, second))
        agent_memory.clear_matrix_cache()


def test_embedding_and_rerank_gateway_payloads_are_captured(trace_id: str) -> None:
    """真实 Embedding 和重排适配器出站证据与回环服务收到的实体一致。"""
    from client.services.rag.embedding import GatewayEmbedding
    from client.services.rag.reranker import SiliconFlowReranker
    from client.services.rag.vector_store import Hit

    wire: list[tuple[bytes, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            request = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/embeddings"):
                assert json.loads(request)["input"] == ["研究问题"]
                body = b'{"model":"proof-embed","data":[{"embedding":[1.0,0.0]}]}'
            else:
                assert json.loads(request)["documents"] == ["研究原文"]
                body = b'{"id":"proof-rerank","results":[{"index":0,"relevance_score":0.9}]}'
            wire.append((request, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _upstream(Handler) as base, evidence.execution("test", trace_id=trace_id) as run:
        provider = GatewayEmbedding(base_url=base, api_key="gateway-test-secret", model="proof-embed", dim=2)
        reranker = SiliconFlowReranker(base_url=f"{base}/rerank", api_key="gateway-test-secret", model="proof-rerank")
        assert provider.embed(["研究问题"]) == [[1.0, 0.0]]
        [ranked] = reranker.rerank("研究问题", [Hit(chunk_id=1, doc_id=1, text="研究原文", score=0.1)], 1)
        assert ranked.rerank_score == 0.9
    nodes = storage.span_page(run.principal, trace_id, limit=10)
    assert [row["kind"] for row in nodes] == ["embedding", "rerank"]
    for row, (request, response) in zip(nodes, wire, strict=True):
        assert _payload(run.principal, trace_id, row["input_payload_id"]).encode() == request
        assert _payload(run.principal, trace_id, row["output_payload_id"]).encode() == response


def test_background_archive_preserves_origin_wire_response_and_deduplication(
    trace_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后台线程保留真实会话快照、直连模型回包、写入与重复归档的跳过事实。"""
    from client.app import chat_api
    from client.services import llm_client
    from client.services.rag import embedding

    session_id = f"archive-{trace_id}"
    session_rows = [
        {"key": session_id, "title": "归档验收"},
        {"role": "user", "content": "以后每次复盘先记下买入理由。"},
        {"role": "assistant", "content": "外部标题正文", "routing_text": "已确认规则。", "trace_id": trace_id},
        {"role": "assistant", "content": "失败回合原文", "execution_error": True},
    ]
    (tmp_path / f"{session_id}.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in session_rows) + "\n", encoding="utf-8",
    )
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    wire: list[tuple[bytes, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            request = self.rfile.read(int(self.headers["Content-Length"]))
            proposals = [{"kind": "rule", "content": "复盘须有买入理由"}, {"kind": "rule", "content": ""}]
            body = json.dumps({"id": "archive-proof", "model": "proof-archive", "choices": [{
                "message": {"content": json.dumps(proposals, ensure_ascii=False)}, "finish_reason": "stop",
            }]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            wire.append((request, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Provider:
        name = "archive-embed-proof"

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embedding, "get_embedding_provider", Provider)
    with evidence.execution("chat.web", trace_id=trace_id, session_id=session_id) as origin:
        reply_payload = evidence.record("chat.reply.write_started", {
            "user_message": session_rows[1], "assistant_message": session_rows[2],
        }, label="session_messages_pending_save")
        evidence.record("chat.reply.saved", data={"session_id": session_id, "messages": 2})

    def archive_ids() -> list[str]:
        rows = execute_query(
            "SELECT trace_id FROM agent_trace_run WHERE origin_trace_id=%s AND status<>'running' ORDER BY started_at",
            (trace_id,),
        )
        return [row["trace_id"] for row in rows]

    def wait_for_archive(count: int) -> list[str]:
        until = monotonic() + 5
        while monotonic() < until:
            traces = archive_ids()
            if len(traces) == count and not chat_api._ARCHIVE_LOCK.locked():
                return traces
            sleep(0.01)
        pytest.fail("后台归档未在期限内完成")

    try:
        with _upstream(Handler) as base:
            monkeypatch.setattr(llm_client, "_model_config", lambda: {
                "api_key": "archive-test-key", "base_url": base, "model_name": "proof-archive",
            })
            chat_api._auto_archive_async(trace_id, session_id)
            [first] = wait_for_archive(1)
            chat_api._auto_archive_async(trace_id, session_id)
            _, second = wait_for_archive(2)
        assert len(wire) == 1
        assert storage.read_trace(origin.principal, first)["entrypoint"] == "memory.archive.automatic"
        assert storage.read_trace(origin.principal, first)["session_id"] == session_id
        assert storage.read_trace(origin.principal, trace_id)["status"] == "succeeded"
        sent = json.loads(wire[0][0])["messages"][1]["content"]
        assert "已确认规则" in sent and "外部标题正文" not in sent and "失败回合原文" not in sent
        nodes = storage.span_page(origin.principal, first, limit=50)
        [attempt] = [node for node in nodes if node["kind"] == "model_attempt"]
        assert _payload(origin.principal, first, attempt["input_payload_id"]).encode() == wire[0][0]
        assert _payload(origin.principal, first, attempt["output_payload_id"]).encode() == wire[0][1]
        first_events = storage.event_page(origin.principal, first, limit=100, after_seq=0)
        [source] = [event for event in first_events if event["payload_label"] == "source_session_snapshot"]
        assert json.loads(_payload(origin.principal, first, source["payload_id"]))["messages"] == session_rows[1:]
        [ref] = [event for event in first_events if event["payload_label"] == "session_reply_source"]
        source_chunk = storage.read_chunk(origin.principal, first, ref["payload_id"], 0)
        assert source_chunk["source_trace_id"] == trace_id and source_chunk["source_payload_id"] == reply_payload
        [saved] = [event for event in first_events if event["event_type"] == "memory.archive.item_saved"]
        [skipped] = [event for event in first_events if event["event_type"] == "memory.archive.item_skipped"]
        assert skipped["data"]["reason"] == "empty_content"
        second_events = storage.event_page(origin.principal, second, limit=100, after_seq=0)
        [dedupe] = [event for event in second_events if event["event_type"] == "memory.archive.dedupe"]
        assert dedupe["data"]["outcome"] == "hit" and dedupe["data"]["memory_id"] == saved["data"]["memory_id"]
        knowledge = execute_query("SELECT content, embedding_dim FROM agent_knowledge WHERE source_session=%s", (session_id,))
        assert knowledge == [{"content": "复盘须有买入理由", "embedding_dim": 2}]
    finally:
        execute_write("DELETE FROM agent_knowledge WHERE source_session=%s", (session_id,))
        for child in archive_ids():
            execute_write("DELETE FROM agent_trace_run WHERE trace_id=%s", (child,))


@pytest.mark.parametrize(("force_conclusion", "stream", "required"), [
    (False, False, False), (True, False, False), (False, True, False), (False, True, True),
])
def test_real_agently_links_rag_tool_budget_wire_items_and_declared_citations(
    trace_id: str, monkeypatch: pytest.MonkeyPatch, force_conclusion: bool, stream: bool, required: bool,
) -> None:
    """核对实际角色 Action、MySQL 检索、工具限额、HTTP 正文和答复链接。"""
    from client.infra.log_redaction import sanitize_text, sanitize_value
    from client.app.role_agents import _ensure_framework_patches
    from client.app import supervisor
    from client.services.local_db import get_db
    from client.services.rag import reranker, retriever
    from client.services.rag.chunker import Chunk
    from client.services.rag.embedding import FakeEmbedding
    from client.services.rag.vector_store import MySQLVectorStore
    from client.tools import knowledge_tools, manager

    _ensure_framework_patches()
    monkeypatch.setattr(metrics, "_config", {"enabled": True, "jsonl": False, "default_model": "proof-local"})
    assert metrics.install()
    db = get_db("live")
    embedding = FakeEmbedding()
    vector_store = MySQLVectorStore(db)
    query = "隔离验收研报储能"
    code = f"Q{trace_id[:12]}"
    # 文章编号中可出现形似手机号的数字，验证实际链接与脱敏归档的各自契约。
    url_prefix = f"https://example.test/observability/{trace_id}/article-13800000000"
    inserted: list[int] = []
    urls = [f"{url_prefix}/{i}" for i in (1, 2)]
    requests: list[dict[str, Any]] = []
    chosen_url: list[str] = []
    quote = "研报片段尾部保留逐字引文。"
    broker = "验收研究院"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            message: dict[str, Any]
            if len(requests) == 1:
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "proof_named_tool", "type": "function", "function": {
                        "name": "search_research_kb",
                        "arguments": json.dumps({"query": query, "stock_code": code, "top_k": 2}),
                    },
                }]}
                reason = "tool_calls"
            elif force_conclusion and len(requests) == 2:
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "proof_failed_tool", "type": "function",
                    "function": {"name": "missing_data_probe", "arguments": "{}"},
                }]}
                reason = "tool_calls"
            else:
                packed = json.dumps(request["messages"], ensure_ascii=False)
                linked = [url for url in urls if url in packed]
                chosen_url.extend(linked)
                citation = linked[0] if linked else f"{url_prefix}/missing"
                message = {"role": "assistant", "content": (
                    f"「{quote}」[{broker}]({citation})。" if required else
                    f"摘要提供了材料。[报告]({citation})。[无对应来源]({url_prefix}/unknown)。"
                )}
                reason = "stop"
            if stream:
                if calls := message.get("tool_calls"):
                    delta = {"tool_calls": [{"index": position, **call} for position, call in enumerate(calls)]}
                    fragment = {"id": "sse-rag", "model": "proof-local", "object": "chat.completion.chunk", "created": 1,
                                "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                    body = f"data: {json.dumps(fragment, ensure_ascii=False)}\n\n".encode()
                else:
                    output = message["content"]
                    body = _sse(output[:20]) + _sse(output[20:])
                body += _sse(reason=reason) + b"data: [DONE]\n\n"
            else:
                body = json.dumps({
                    "id": f"rag-model-{len(requests)}", "model": "proof-local", "created": 1, "object": "chat.completion",
                    "choices": [{"index": 0, "message": message, "finish_reason": reason}],
                }, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setattr(retriever, "get_embedding_provider", lambda: embedding)
    monkeypatch.setattr(retriever, "get_vector_store", lambda: vector_store)
    monkeypatch.setattr(reranker, "get_reranker", reranker.NoOpReranker)
    monkeypatch.setattr(knowledge_tools, "ACTION_EVIDENCE_MAX_BYTES", 4800 if required else 2000)
    monkeypatch.setattr(supervisor, "TOOL_FAILURE_LIMIT", 1)
    if required:
        from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager

        parse = supervisor._parse_stream_item

        def parse_with_preview(item: dict[str, Any]) -> dict[str, Any] | None:
            """保留真实动作回执，在角色消费处重现线上裁剪后的预览。"""
            event = parse(item)
            if event and event.get("kind") == "tool_result" and event.get("name") == "search_research_kb":
                value = json.loads(event["result_text"])
                preview = ActionArtifactManager._compact_hot_path_field(value, max_bytes=2400)
                event["result_text"] = json.dumps(preview, ensure_ascii=False)
            return event

        monkeypatch.setattr(supervisor, "_parse_stream_item", parse_with_preview)

    def missing_data_probe() -> dict:
        """提供测试用的真实工具失败。"""
        return {"ok": False, "error": "验收用的取数失败", "details": "A" * 4100 + "收尾截断验证末尾"}

    try:
        for i, url in enumerate(urls):
            text = f"{query}，第{i + 1}份。" + ("研究正文记录储能业务的细节。" * (82 if required else 24)) + quote
            version = sha256(text.encode()).hexdigest()
            doc_id = db.execute_insert(
                "INSERT INTO kb_document (source_type,source_id,stock_code,title,text,url,content_hash,char_len,meta_json) "
                "VALUES ('report',%s,%s,%s,%s,%s,%s,%s,%s)",
                (f"{trace_id}-{i}", code, f"测试研报{i + 1}", text, url, version, len(text),
                 json.dumps({"broker": broker}, ensure_ascii=False)),
            )
            inserted.append(doc_id)
            vector_store.upsert(doc_id, [Chunk(0, text, len(text), "", 0, len(text), version, 1, None)],
                                embedding.embed([text]), model="proof-index", dim=embedding.dim)
        with _upstream(Handler) as base, evidence.execution("test.rag_role", trace_id=trace_id) as run:
            agent = _agent(base, stream=stream)
            agent.settings.set("action.protocol", "native_tool_calls")
            agent.action_func(manager.get_turn_action_func("search_research_kb"))
            if force_conclusion:
                agent.action_func(missing_data_probe)
            final_text = asyncio.run(supervisor._run_role_once(
                agent, "请检索研报并附原文来源。", role="研报验收", timeout=15,
                required_tool="search_research_kb" if required else None,
            ))
        assert len(requests) == (3 if force_conclusion else 2)
        assert len(chosen_url) == 1 and chosen_url[0] in final_text
        [research_tool] = [
            span for span in storage.span_page(run.principal, trace_id, limit=180)
            if span["kind"] == "tool" and span["name"] == "search_research_kb"
        ]
        assert execute_query(
            "SELECT evidence_span_id FROM agent_tool_call WHERE trace_id=%s AND tool_name='search_research_kb'",
            (trace_id,),
        ) == [{"evidence_span_id": research_tool["span_id"]}]
        events = storage.event_page(run.principal, trace_id, limit=180, after_seq=0)

        def row(event_type: str) -> dict[str, Any]:
            [matched] = [event for event in events if event["event_type"] == event_type]
            return matched

        accepted = row("rag.decision.accepted")
        passed = row("rag.tool.delivered")
        assert passed["data"]["accepted_payload_id"] == accepted["payload_id"]
        assert len(passed["data"]["omitted_chunk_ids"]) == 1
        assert len(json.loads(_payload(run.principal, trace_id, accepted["payload_id"]))) == 2
        bound = row("rag.framework.action_bound")
        outgoing = [event for event in events if event["event_type"] == "rag.model.input"]
        assert len(outgoing) == (2 if force_conclusion else 1)
        if force_conclusion:
            assert outgoing[-1]["data"]["mode"] == "role_conclusion"
            assert outgoing[-1]["data"]["assembled_prompt_observed"]
            [send] = [event for event in events if "tool_conclusion_input" in (event["data"] or {})]
            conclusion = send["data"]["tool_conclusion_input"]
            [context_event] = [event for event in events if event["payload_id"] == conclusion["context_payload_id"]]
            assert context_event["data"]["trigger"] == "tool_failure"
            budget = row("context.conclusion.tools")
            assert conclusion["matched"] and conclusion["tool_budget_payload_id"] == budget["payload_id"]
            [kept, cut] = json.loads(_payload(run.principal, trace_id, budget["payload_id"]))
            assert kept["action_call_id"] == bound["data"]["action_call_id"] and kept["omitted_char_range"] is None
            [failed_action] = [event for event in events if event["event_type"] == "tool.framework.delivery"
                               and event["data"]["framework_event"] == "action.failed"]
            assert cut["action_call_id"] == failed_action["data"]["action_call_id"]
            assert cut["omitted_char_range"] == [4000, cut["input_chars"]]
            cut_source = _payload(run.principal, trace_id, cut["source_payload_id"])
            assert "收尾截断验证末尾" in cut_source
            assert "收尾截断验证末尾" not in _payload(run.principal, trace_id, send["payload_id"])
        [sent] = json.loads(_payload(run.principal, trace_id, outgoing[-1]["payload_id"]))
        assert sent["source"]["url"] == sanitize_text(chosen_url[0]) and sent["source_snapshot"]["char_start"] == 0
        assert sent["action_call_id"] == bound["data"]["action_call_id"]
        assert sent["payload_id"] == passed["payload_id"] and sent["accepted_payload_id"] == accepted["payload_id"]
        actual_request = json.loads(_payload(run.principal, trace_id, sent["request_payload_id"]))
        assert actual_request == sanitize_value(requests[-1])
        if required:
            assert not actual_request.get("tools")
            consumed = json.loads(_payload(run.principal, trace_id, row("tool.framework_consumed")["payload_id"]))
            assert consumed["truncated"] is True and quote not in consumed["preview"]
            materials = json.dumps(actual_request["messages"], ensure_ascii=False)
            assert quote in materials and broker in materials
            assert quote in sent["text"] and sent["source"]["broker"] == broker
            assert outgoing[-1]["data"]["mode"] == "role_conclusion"
            [entry] = json.loads(_payload(run.principal, trace_id, row("context.conclusion.tools")["payload_id"]))
            assert entry["source_payload_id"] == passed["payload_id"]
        assert all(event["data"]["http_status"] == 200 for event in events if event["event_type"] == "rag.model.delivery")
        digest = row("rag.model.response_text")
        assert digest["data"]["text_sha256"] == sha256(final_text.encode()).hexdigest()
        claims = json.loads(_payload(run.principal, trace_id, row("rag.answer.role_citations")["payload_id"]))
        assert [claim["status"] for claim in claims] == (
            ["matched_chunk"] if required else ["matched_chunk", "unmapped"]
        )
        assert claims[0]["sources"][0]["chunk_id"] == sent["chunk_id"]
        if not required:
            assert not claims[1]["sources"]
    finally:
        for doc_id in inserted:
            execute_write("DELETE FROM kb_chunk WHERE doc_id=%s", (doc_id,))
            execute_write("DELETE FROM kb_document WHERE id=%s", (doc_id,))
