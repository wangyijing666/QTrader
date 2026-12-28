"""Agently 实际请求边界与 Spec 113 的同步提交接入。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from hashlib import sha256
import json
from threading import Lock
from time import monotonic
from typing import Any, cast

from agently.builtins.plugins.ModelRequester.OpenAICompatible import OpenAICompatible
from agently.core.runtime import get_current_model_run_context, get_current_request_run_context
import httpx

from client.infra import execution_evidence as evidence
from client.infra.agently_tool_evidence import (
    action_budgets, action_result_facts, conclusion_input_facts, install_tool_preview_observer,
    read_wire_actions, wire_action_facts,
)
from client.infra.evidence_payload import PayloadTooLarge
from client.infra.evidence_stream import SseArchive
from client.infra.model_evidence import ModelAttempt, completed_response_metadata, model_response_metadata, start_http_attempt
from client.services.chat_limits import limit_body

_hook_lock = Lock()
_hook_ready = False
_ACTION_RESULT_EVENTS = ("action.completed", "action.failed", "action.approval_required", "action.blocked")
_FRAMEWORK_STAGE_EVENTS = [
    "model.parse_failed", "model.validation_failed", "model.validation_error", "model.retrying", *_ACTION_RESULT_EVENTS,
]


@dataclass(frozen=True, slots=True)
class _StreamEnd:
    error: BaseException | None


def _assistant_content(value: Any, field: str) -> str:
    """提取 Chat Completions 第一候选实际生成的可见文本。"""
    choices = value.get("choices") if isinstance(value, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    choice = choices[0].get(field)
    content = choice.get("content") if isinstance(choice, dict) else None
    return content if isinstance(content, str) else ""


class _RecordedSse:
    """保持解码后的实际输入，分批提交后向框架交付原样字节。"""

    def __init__(self, response: httpx.Response, attempt: ModelAttempt, *, track_rag: bool = False) -> None:
        self._response = response
        self._attempt = attempt
        self._archive = SseArchive()
        self._config = attempt.span.run.config
        self._original_bytes = response.aiter_bytes
        self._original_close = response.aclose
        self._mailbox: asyncio.Queue[bytes | _StreamEnd] = asyncio.Queue(maxsize=1)
        self._demand = asyncio.Event()
        self._reader: asyncio.Task[None] | None = None
        self._requested = False
        self._pending = bytearray()
        self._started_at: float | None = None
        self._received = 0
        self._too_large = False
        self._done_marker = False
        self._terminal = False
        self._capture_failed = False
        self._chunk_index = 0
        self._classified_to = 0
        self._invalid_utf8_count = 0
        self._stored_hash = sha256()
        self._provider: dict[str, Any] = {}
        self._finish_reasons: set[str] = set()
        self._answer_parts: list[str] | None = [] if track_rag else None

    async def _read_once_requested(self) -> None:
        # 保持整个 HTTPX 迭代器在同一个任务。定时提交只停止等待队列，不中断 socket。
        source = cast(AsyncGenerator[bytes, None], self._original_bytes())
        try:
            while True:
                await self._demand.wait()
                self._demand.clear()
                try:
                    item = await anext(source)
                except StopAsyncIteration:
                    self._mailbox.put_nowait(_StreamEnd(None))
                    return
                except Exception as error:
                    self._mailbox.put_nowait(_StreamEnd(error))
                    return
                self._mailbox.put_nowait(item)
        finally:
            await source.aclose()

    def _accept(self, piece: bytes) -> None:
        if not self._pending and piece:
            self._started_at = monotonic()
        room = max(0, self._config.max_payload_bytes - self._received)
        self._received += len(piece)
        self._pending.extend(piece[:room])
        self._too_large |= len(piece) > room

    def _flush(self, *, source_finished: bool = False) -> bytes:
        stop = min(len(self._pending), self._config.stream_chunk_bytes)
        piece = bytes(self._pending[:stop])
        del self._pending[:stop]
        if not piece:
            return piece
        span = self._attempt.span
        self._started_at = monotonic() if self._pending else None
        try:
            batch = self._archive.append(
                piece, span.run.credential_values(), terminal=source_finished and not self._pending,
            )
        except Exception as error:
            self._capture_failed = True
            span.run.reject_capture("model.stream.classify", span.span_id, error)
        self._done_marker |= batch.saw_done
        self._classified_to = batch.metadata["classified_to"]
        self._invalid_utf8_count += len(batch.metadata["invalid_utf8_frames"])
        for frame in batch.parsed_frames:
            metadata = model_response_metadata(frame)
            self._finish_reasons.update(metadata.pop("finish_reasons", []))
            self._provider.update(metadata)
            if self._answer_parts is not None:
                self._answer_parts.append(_assistant_content(frame, "delta"))
        self._stored_hash.update(batch.body.body)
        try:
            span.record(
                "model.stream.chunk", batch.body, label="raw_sse_chunk", settle=True,
                capture_complete=not batch.metadata["invalid_utf8_frames"],
                data={**batch.metadata, "chunk_index": self._chunk_index,
                      "observed_total": self._received, "committed_to": self._archive.received},
            )
            for arguments in batch.completed_arguments:
                span.record("model.stream.arguments", arguments, label="assembled_tool_arguments",
                            data={"source_chunk_index": self._chunk_index}, settle=True)
        except evidence.EvidenceError as failure:
            self._capture_failed = True
            self._attempt.capture_fault(
                failure, presence="complete" if self._done_marker else "partial", observed_bytes=self._received,
            )
        self._chunk_index += 1
        return piece

    def _finish(self, end: _StreamEnd, *, cancelled: bool = False, eof: bool = False) -> None:
        if self._terminal:
            return
        while self._pending:
            self._flush(source_finished=eof and not self._too_large)
        self._terminal = True
        span = self._attempt.span
        transport_complete = eof or self._done_marker
        producer = self._provider.pop("producer_complete", None)
        if self._finish_reasons & {"length", "incomplete"}:
            producer = False
        self._attempt.producer_complete = producer
        unclassified = self._archive.received - self._classified_to
        error_code = "payload_too_large" if self._too_large else (
            "stream_cancelled" if cancelled else type(end.error).__name__ if end.error else
            f"http_{self._response.status_code}" if self._response.is_error else None
        )
        presence = "complete" if transport_complete else "partial" if self._received else "not_received"
        status = "failed" if (end.error is not None or self._response.is_error or self._too_large) else (
            "cancelled" if cancelled else "succeeded"
        )
        manifest = {
            "chunk_count": self._chunk_index, "received_bytes": self._received,
            "committed_bytes": self._archive.received, "classified_bytes": self._classified_to,
            "unclassified_tail_bytes": unclassified, "stored_body_sha256": self._stored_hash.hexdigest(),
            "done_marker": self._done_marker, "transport_eof": eof, "invalid_utf8_frames": self._invalid_utf8_count,
        }
        self._attempt.settle(self._provider)
        self._attempt.raw_payload_id = span.finish(
            manifest, label="sse_manifest", status=status, error_code=error_code,
            response_presence=presence, response_id=self._provider.pop("response_id", None),
            producer_complete=producer, capture_complete=not self._too_large and unclassified == 0 and self._invalid_utf8_count == 0,
            data=completed_response_metadata({
                **self._provider, "finish_reasons": sorted(self._finish_reasons),
                "boundary": "application_http_decoded_entity", "http_status": self._response.status_code,
                "network_ms": round((monotonic() - self._attempt.input_known_at) * 1000, 3),
            }),
        )
        if status == "succeeded" and self._answer_parts is not None and transport_complete:
            span.run.rag.response_text(span, "".join(self._answer_parts), self._attempt.raw_payload_id)
        if self._too_large:
            span.run.reject_capture("model.response.limit", span.span_id, PayloadTooLarge("SSE 响应超出单份证据上限"))

    async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        """交付字节前完成该批的原始帧持久化。"""
        if self._reader is not None:
            raise httpx.StreamConsumed()
        self._reader = asyncio.create_task(self._read_once_requested())
        try:
            while not self._terminal:
                if self._too_large:
                    self._finish(_StreamEnd(None))
                if len(self._pending) >= self._config.stream_chunk_bytes or b"[DONE]" in self._pending:
                    piece = self._flush()
                    if self._done_marker:
                        self._finish(_StreamEnd(None))
                    self._attempt.span.run.ensure_open()
                    if piece:
                        # 同一个物理读取可能包含终止帧后已经收到的字节，一并归档但框架照旧按协议结束。
                        yield piece
                    continue
                delay = None
                if self._started_at is not None:
                    delay = max(0.0, self._started_at + self._config.stream_flush_ms / 1000 - monotonic())
                if not self._requested:
                    self._demand.set()
                    self._requested = True
                try:
                    if self._mailbox.empty() and delay is not None:
                        item = await asyncio.wait_for(self._mailbox.get(), timeout=delay)
                    else:
                        item = await self._mailbox.get()
                except TimeoutError:
                    piece = self._flush()
                    if self._done_marker:
                        self._finish(_StreamEnd(None))
                    self._attempt.span.run.ensure_open()
                    if piece:
                        yield piece
                    continue
                self._requested = False
                if isinstance(item, bytes):
                    self._accept(item)
                    continue
                eof = item.error is None
                # 终止时也先提交最后一批原始字节与完整清单。
                tail: list[bytes] = []
                while self._pending:
                    tail.append(self._flush(source_finished=eof))
                self._finish(item, eof=eof)
                self._attempt.span.run.ensure_open()
                for piece in tail:
                    if piece:
                        yield piece
                if item.error is not None:
                    raise item.error
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        """停止实际读取并保存已收到的部分。HTTPX 内部正常收尾由读取任务自己执行。"""
        if asyncio.current_task() is self._reader:
            await self._original_close()
            return
        try:
            if self._reader is not None:
                self._reader.cancel()
                await asyncio.gather(self._reader, return_exceptions=True)
            if not self._terminal and not self._capture_failed:
                item = self._mailbox.get_nowait() if not self._mailbox.empty() else None
                if isinstance(item, bytes):
                    self._accept(item)
                if isinstance(item, _StreamEnd):
                    self._finish(item, eof=item.error is None)
                else:
                    self._finish(_StreamEnd(None), cancelled=True)
        finally:
            await self._original_close()


async def _record_buffered_response(response: httpx.Response, attempt: ModelAttempt) -> None:
    """对普通或错误回包保持 HTTPX 原始解码与响应对象语义。"""
    incoming = bytearray()
    max_bytes = attempt.span.run.config.max_payload_bytes
    original = response.aiter_bytes
    buffered = response.is_stream_consumed

    async def bounded_bytes(chunk_size: int | None = None) -> AsyncIterator[bytes]:
        async for piece in original(chunk_size):
            allowed = max_bytes - len(incoming)
            incoming.extend(piece[:allowed])
            if len(piece) > allowed:
                raise PayloadTooLarge("模型响应超出证据正文上限")
            yield piece

    try:
        if buffered:
            incoming.extend(response.content[:max_bytes])
            if len(response.content) > max_bytes:
                raise PayloadTooLarge("模型响应超出证据正文上限")
        else:
            response.aiter_bytes = bounded_bytes  # type: ignore[method-assign]
            await response.aread()
    except PayloadTooLarge as error:
        attempt.response_received(response, bytes(incoming), error=error, capture_complete=False, transport_finished=buffered)
        attempt.span.run.reject_capture("model.response.limit", attempt.span.span_id, error)
    except BaseException as error:
        attempt.response_received(response, bytes(incoming), error=error)
        raise
    finally:
        response.aiter_bytes = original  # type: ignore[method-assign]
        await response.aclose()
    attempt.response_received(response, response.content)


class _EvidenceClient(httpx.AsyncClient):
    """在 HTTPX 单次实际发送处区分 SDK 重试、重定向与逻辑请求。"""

    def build_request(self, method: str, url: Any, **kwargs: Any) -> httpx.Request:
        """为实际聊天报文写入输出上限，包括 SDK 重试发送的同一版本。"""
        if isinstance(kwargs.get("json"), dict):
            body = limit_body(kwargs["json"], getattr(evidence.current_run(), "chat_limits", None))
            if body.get("stream") is False and "stream_options" in body:
                body = {k: v for k, v in body.items() if k != "stream_options"}
            kwargs["json"] = body
        return super().build_request(method, url, **kwargs)

    async def _send_single_request(self, request: httpx.Request) -> httpx.Response:
        run = evidence.current_run()
        if run is None:
            return await super()._send_single_request(request)
        request_context = get_current_request_run_context()
        model_context = get_current_model_run_context()
        if request_context is None or model_context is None or model_context.response_id is None:
            run.reject_capture("model.request.identity", None, ValueError("Agently 请求缺少运行标识"))
        actual_content = await request.aread()
        logical_id, previous_id = run.request_version(request_context.run_id, model_context.response_id, actual_content)
        stage = evidence.current_span()
        stage_id = stage.span_id if stage else None
        deliveries = run.framework_deliveries(stage_id)
        wire = read_wire_actions(actual_content) if deliveries else None
        tool_input = {"tool_input": wire_action_facts(wire, deliveries)} if wire is not None else {}
        if stage is not None and stage.tool_conclusion is not None:
            tool_input["tool_conclusion_input"] = conclusion_input_facts(actual_content, stage.tool_conclusion)
        attempt = start_http_attempt(
            request, name="openai_compatible", logical_request_id=logical_id, owner="agently",
            data={
                "framework_request_id": request_context.run_id, "framework_response_id": model_context.response_id,
                "replaces_logical_request_id": previous_id, "adapter": "OpenAICompatible", **tool_input,
            },
        )
        assert attempt is not None
        view = run.rag.prepare_wire(attempt.span, actual_content, stage_id, wire)
        try:
            response = await super()._send_single_request(request)
        except BaseException as error:
            attempt.transport_failed(error)
            raise
        if view is not None:
            try:
                run.rag.confirm_request(attempt.span, view, response.status_code)
            except evidence.EvidenceError as error:
                await response.aclose()
                attempt.capture_fault(error, presence="partial", observed_bytes=0)
        if response.headers.get("content-type", "").partition(";")[0].strip().lower() == "text/event-stream":
            stream = _RecordedSse(response, attempt, track_rag=view is not None and response.is_success)
            response.aiter_bytes = stream.aiter_bytes  # type: ignore[method-assign]
            response.aclose = stream.aclose  # type: ignore[method-assign]
            if response.is_error or response.has_redirect_location:
                await response.aread()
        else:
            await _record_buffered_response(response, attempt)
            if view is not None and response.is_success:
                try:
                    body = json.loads(response.content)
                except (ValueError, UnicodeError, RecursionError):
                    body = None
                run.rag.response_text(attempt.span, _assistant_content(body, "message"), attempt.raw_payload_id)
        return response


class EvidenceOpenAICompatible(OpenAICompatible):
    """保留 Agently 的提供方名称、参数、解析和重试行为。"""

    def _create_async_client(self, **client_options: Any) -> httpx.AsyncClient:
        return _EvidenceClient(**client_options)


async def _observe_framework_stage(event: Any) -> None:
    """记录框架真实拒绝和修复原因，完整候选正文由原始响应和业务消费各自负责。"""
    run = evidence.current_run()
    if run is None or run.failed:
        return
    payload = event.payload if isinstance(event.payload, dict) else {}
    runtime = event.run
    if event.event_type in _ACTION_RESULT_EVENTS:
        record = payload.get("record")
        phase_id = getattr(runtime, "run_id", None)
        if not isinstance(phase_id, str) or not isinstance(record, dict):
            return
        action_id = record.get("action_call_id")
        if not isinstance(action_id, str) or not action_id:
            return
        stage = evidence.current_span()
        stage_id = stage.span_id if stage else None
        run.record_framework_delivery(stage_id, phase_id, action_id, record, {
            "framework_event": event.event_type, "tool": payload.get("action_name"),
            "status": record.get("status"), "budgets": action_budgets(),
            **action_result_facts(action_id, record.get("result"), "result" in record),
        })
        if event.event_type == "action.completed" and payload.get("action_name") == "search_research_kb":
            fact = run.rag.bind_action(phase_id, action_id, stage_id)
            if fact is not None:
                evidence.record("rag.framework.action_bound", data=fact)
        return
    evidence.record("agently." + event.event_type, data={
        "framework_response_id": payload.get("response_id") or getattr(runtime, "response_id", None),
        "framework_run_id": getattr(runtime, "run_id", None),
        "source": event.source,
        **{
            key: payload[key] for key in (
                "format", "from_output_format", "to_output_format", "retry_reason", "auto_degradation_reason",
                "retry_count", "attempt_index", "next_attempt_index", "validator_name", "ensure_keys",
                "strict_output", "validation_stop", "validation_no_retry",
            ) if key in payload
        },
    })


def register_capture_requester(agent: Any) -> None:
    """在 Agent 实例写入模型设置前注册原始 HTTP 采集适配器。"""
    from agently.base import event_center

    global _hook_ready
    with _hook_lock:
        if not _hook_ready:
            install_tool_preview_observer()
            event_center.register_hook(_observe_framework_stage, event_types=_FRAMEWORK_STAGE_EVENTS,
                                       hook_name="qtrader_model_evidence")
            _hook_ready = True
    agent.plugin_manager.register("ModelRequester", EvidenceOpenAICompatible)
