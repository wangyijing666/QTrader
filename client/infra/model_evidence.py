"""Spec 113 模型 HTTP 发送与接收边界的证据记录。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
import json
from time import monotonic
from typing import Any, NoReturn
from uuid import uuid4

import httpx

from client.infra import execution_evidence as evidence
from client.infra.evidence_payload import PayloadTooLarge, load_http_json
from client.services.execution_evidence_storage import Payload
from client.services.chat_limits import BudgetCharge, ChatLimitError, limit_body


_RESPONSE_MODEL_IDENTITY = {
    "response_model": "model",
    "response_model_version": "model_version",
    "system_fingerprint": "system_fingerprint",
}


@dataclass(slots=True)
class ModelAttempt:
    """同一次真实发送的许可、返回正文引用与网络测量。"""

    span: evidence.Span
    input_known_at: float = field(default_factory=monotonic)
    raw_payload_id: str | None = None
    producer_complete: bool | None = None
    charge: BudgetCharge | None = None

    def settle(self, metadata: dict[str, Any]) -> None:
        """供应商有完整用量时结算，缺失时继续保留预留额。"""
        if self.charge is not None:
            self.charge.settle(metadata.get("usage") or {})

    def response_received(
        self, response: httpx.Response, body: bytes, *, error: BaseException | None = None,
        capture_complete: bool = True, transport_finished: bool = False,
    ) -> None:
        """原始实体在调用方读取或解析响应前提交。"""
        output = completed_response_metadata(_response_metadata(body) if error is None else {})
        candidate_id = output.pop("response_id", None)
        failed = error is not None or response.is_error
        reason: str | None
        if isinstance(error, PayloadTooLarge):
            reason = "payload_too_large"
        else:
            reason = type(error).__name__ if error else (f"http_{response.status_code}" if failed else None)
        self.producer_complete = output.get("producer_complete") if error is None else None
        self.settle(output)
        # 流中断时仍保留能够安全分块的实际 UTF-8 前缀。
        if error is not None:
            try:
                body.decode("utf-8")
            except UnicodeDecodeError as decode_error:
                if decode_error.reason != "unexpected end of data":
                    self.span.run.reject_capture("model.response", self.span.span_id, decode_error)
                body = body[:decode_error.start]
                capture_complete = False
        timing = (monotonic() - self.input_known_at) * 1000
        data = {
            "boundary": "application_http_decoded_entity", "http_status": response.status_code,
            "network_ms": round(timing, 3), **output,
        }
        presence = "complete" if error is None or transport_finished else ("partial" if body else "not_received")
        output_options = {
            "status": "cancelled" if error is not None and not isinstance(error, Exception) else ("failed" if failed else "succeeded"),
            "error_code": reason,
            "response_presence": presence,
            "producer_complete": self.producer_complete,
            "capture_complete": capture_complete, "response_id": candidate_id, "data": data,
        }
        try:
            if body or error is None:
                self.raw_payload_id = self.span.finish(body, label="raw_http_response", format="json", **output_options)
            else:
                self.span.finish(**output_options)
        except evidence.EvidenceError as failure:
            self.capture_fault(failure, presence=presence, observed_bytes=len(body))

    def capture_fault(self, error: evidence.EvidenceError, *, presence: str, observed_bytes: int) -> NoReturn:
        """保存已知响应事实，无论必需正文是否能提交都保持原故障。"""
        if not self.span.terminal:
            try:
                self.span.finish(
                    status="failed", error_code=evidence.PERSIST_FAILURE, response_presence=presence,
                    capture_complete=False, data={"observed_bytes": observed_bytes, "raw_body_committed": False},
                )
            except evidence.EvidenceError:
                # 正文没有重试；辅助状态暂不可写时，执行根仍记录归档失败。
                pass
        raise error

    def transport_failed(self, error: BaseException) -> None:
        """连接阶段没有可取得的响应，记录错误事实而不创建空正文。"""
        self.span.finish(
            status="failed" if isinstance(error, Exception) else "cancelled",
            error_code=type(error).__name__, response_presence="not_received",
            data=completed_response_metadata({
                "boundary": "application_http", "network_ms": round((monotonic() - self.input_known_at) * 1000, 3),
            }),
        )


def _response_metadata(body: bytes) -> dict[str, Any]:
    # 仅抽取传输证据字段。业务解析器仍只能读取完成提交后的原始响应。
    try:
        decoded = json.loads(body)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return model_response_metadata(decoded)


def model_response_metadata(decoded: object) -> dict[str, Any]:
    """返回上游真实提供的响应标识、用量和结束原因。"""
    if not isinstance(decoded, dict):
        return {}
    meta: dict[str, Any] = {
        field: decoded[key] for field, key in {"response_id": "id", **_RESPONSE_MODEL_IDENTITY}.items()
        if isinstance(decoded.get(key), str) and 0 < len(decoded[key]) <= 160
    }
    usage = decoded.get("usage")
    if isinstance(usage, dict):
        counters = {
            name: usage[name] for name in ("prompt_tokens", "completion_tokens", "total_tokens",
                                           "input_tokens", "output_tokens", "cached_tokens")
            if type(usage.get(name)) is int and usage[name] >= 0
        }
        if counters:
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") if isinstance(usage.get("prompt_tokens_details"), dict) else None
            if cached is None:
                cached = usage.get("prompt_cache_hit_tokens")
            if type(cached) is int and cached >= 0:
                counters["cached_tokens"] = cached
            meta["usage"] = counters
    choices = decoded.get("choices")
    if isinstance(choices, list):
        reasons = [choice["finish_reason"] for choice in choices
                   if isinstance(choice, dict) and isinstance(choice.get("finish_reason"), str)]
        if reasons:
            meta["finish_reasons"] = reasons
            meta["producer_complete"] = all(reason not in {"length", "incomplete"} for reason in reasons)
    if decoded.get("status") == "incomplete":
        meta["producer_complete"] = False
    return meta


def completed_response_metadata(observed: dict[str, Any]) -> dict[str, Any]:
    """在终态明确标出供应商没有返回的身份信息。"""
    return {**dict.fromkeys(_RESPONSE_MODEL_IDENTITY), **observed}


def _fingerprint(value: Any) -> str:
    """按稳定键顺序计算 JSON 指纹，数组保持实际顺序。"""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def _request_snapshot(payload: Payload) -> dict[str, Any]:
    """从即将提交的脱敏正文获取本次请求的版本摘要。"""
    try:
        decoded = load_http_json(b"".join(payload.chunks))
    except (ValueError, RecursionError):
        decoded = None
    body = decoded if isinstance(decoded, dict) else {}
    raw_messages = body.get("messages")
    messages = raw_messages if isinstance(raw_messages, list) else None
    instructions = [
        row for row in (messages or [])
        if isinstance(row, dict) and row.get("role") in ("system", "developer")
    ]
    raw_format = body.get("response_format")
    response_format = raw_format if isinstance(raw_format, dict) else {}
    format_type = response_format.get("type")
    output_schema = response_format.get("json_schema")
    tools = {key: body[key] for key in ("tools", "functions") if isinstance(body.get(key), list)}
    model = body.get("model")
    return {"request_snapshot": {
        "sha256": payload.sha256,
        "model": model if isinstance(model, str) and 0 < len(model) <= 160 else None,
        "messages": {"count": len(messages), "sha256": _fingerprint(messages)} if messages is not None else None,
        "system_instructions": {"count": len(instructions), "sha256": _fingerprint(instructions)} if instructions else None,
        "response_format": format_type if isinstance(format_type, str) and 0 < len(format_type) <= 64 else None,
        "response_schema": {"sha256": _fingerprint(output_schema)} if isinstance(output_schema, dict) else None,
        "tool_definitions": {"sha256": _fingerprint(tools)} if tools else None,
    }}


def start_http_attempt(
    request: httpx.Request, *, name: str, logical_request_id: str, owner: str,
    kind: str = "model_attempt", data: dict[str, Any] | None = None,
) -> ModelAttempt | None:
    """用 HTTPX 最终序列化的请求实体作为唯一输入证据。"""
    run = evidence.current_run()
    if run is None:
        return None
    # 认证和会话头本身不入库，值仅供内存中的脱敏器识别意外回显。
    credentials = [
        request.headers.get(name, "") for name in ("x-api-key", "api-key", "cookie", "proxy-authorization")
    ]
    authorization = request.headers.get("authorization", "")
    if authorization:
        credentials.extend([authorization, authorization.partition(" ")[2]])
    run.add_credentials(*credentials)
    parent = evidence.current_span()
    if kind == "model_attempt" and len(request.content) > run.config.max_payload_bytes:
        from client.services.chat_attachment import current_images

        if current_images.get() is not None:
            reason = "原图与本次对话文字合计超过模型请求大小上限，请减少图片或裁剪后提问。"
            if parent is not None and run.chat_limits is not None:
                with run.chat_limits.lock:
                    run.chat_limits.denials[parent.span_id] = reason
            evidence.record("model.input.size_limit", data={"bytes": len(request.content), "limit": run.config.max_payload_bytes})
            raise ChatLimitError(reason)
    node = evidence.start_span(
        kind, name, inputs=request.content, label="actual_http_request", format="json",
        logical_request_id=logical_request_id, attempt_index=run.next_attempt(logical_request_id), owner=owner,
        summarize_input=_request_snapshot,
        data={
            "boundary": "application_http", "method": request.method,
            "host": request.url.host, "path": request.url.path,
            "context_span_id": parent.span_id if parent else None,
            "context_payload_id": parent.input_payload_id if parent else None, **(data or {}),
        },
    )
    assert node is not None
    limits = getattr(run, "chat_limits", None)
    charge = None
    if limits is not None and kind in {"model_attempt", "embedding", "rerank"}:
        try:
            charge = limits.reserve(node.span_id, json.loads(request.content), kind=kind)
        except Exception as error:
            node.finish(status="failed", error_code="budget_denied", data={"dispatched": False})
            if isinstance(error, ChatLimitError):
                if parent is not None:
                    with limits.lock:
                        limits.denials[parent.span_id] = str(error)
                evidence.record("model.budget_denied", data={"reason": str(error)})
            raise
    return ModelAttempt(node, charge=charge)


def post_json(
    client: httpx.Client, url: str, *, body: dict[str, Any], headers: dict[str, str],
    name: str, logical_request_id: str, kind: str = "model_attempt",
    on_attempt: Callable[[str], None] | None = None,
) -> tuple[httpx.Response, ModelAttempt | None]:
    """保存直连模型请求与原始回包，再将标准 Response 交给原调用方。"""
    run = evidence.current_run()
    request = client.build_request("POST", url, json=limit_body(body, getattr(run, "chat_limits", None)), headers=headers)
    attempt = start_http_attempt(request, name=name, logical_request_id=logical_request_id, owner="httpx", kind=kind)
    if attempt is None:
        return client.send(request), None
    if on_attempt is not None:
        on_attempt(attempt.span.span_id)
    try:
        response = client.send(request, stream=True)
    except BaseException as error:
        attempt.transport_failed(error)
        raise

    received = bytearray()
    original_iter = response.iter_bytes
    limit = attempt.span.run.config.max_payload_bytes
    fully_buffered = response.is_stream_consumed

    def bounded_bytes(chunk_size: int | None = None) -> Iterator[bytes]:
        for part in original_iter(chunk_size):
            allowed = limit - len(received)
            received.extend(part[:allowed])
            if len(part) > allowed:
                raise PayloadTooLarge("接收中的模型响应已超出单份证据上限")
            yield part

    try:
        if fully_buffered:
            received.extend(response.content[:limit])
            if len(response.content) > limit:
                raise PayloadTooLarge("接收的模型响应已超出单份证据上限")
        else:
            # 只限制该 Response 的读取，保留 HTTPX 原有自动解压和响应对象语义。
            response.iter_bytes = bounded_bytes  # type: ignore[method-assign]
            response.read()
    except PayloadTooLarge as error:
        attempt.response_received(
            response, bytes(received), error=error, capture_complete=False,
            transport_finished=fully_buffered,
        )
        attempt.span.run.reject_capture("model.response.limit", attempt.span.span_id, error)
    except Exception as error:
        attempt.response_received(response, bytes(received), error=error)
        raise
    finally:
        response.iter_bytes = original_iter  # type: ignore[method-assign]
        response.close()
    attempt.response_received(response, response.content)
    return response, attempt


def post_provider_json(
    url: str, *, headers: dict[str, str], body: dict[str, Any], timeout: float,
    name: str, kind: str,
) -> httpx.Response:
    """在受控的业务执行期间向 Embedding 或重排供应商发送并捕获实际载荷。"""
    if evidence.current_run() is None:
        return httpx.post(url, headers=headers, json=body, timeout=timeout)
    with httpx.Client(timeout=timeout) as client:
        response, _ = post_json(client, url, headers=headers, body=body, name=name,
                                kind=kind, logical_request_id=uuid4().hex)
        return response


def parse_chat_payload(
    response: httpx.Response, attempt: ModelAttempt, node: evidence.Span,
) -> tuple[Any, str | None]:
    """原始响应已提交后，保存应用实际解析的协议对象或 JSON 错误位置。"""
    source = {"source_span_id": attempt.span.span_id, "source_payload_id": attempt.raw_payload_id}
    try:
        parsed = response.json()
    except (ValueError, RecursionError) as error:
        node.record("model.parse.failed", data={
            **source, "parser": "httpx.Response.json", "error": type(error).__name__,
            "line": getattr(error, "lineno", None), "column": getattr(error, "colno", None),
        })
        raise
    payload_id = node.record("model.parsed", parsed, label="parsed_response",
                             data={**source, "parser": "httpx.Response.json"})
    return parsed, payload_id


def take_chat_message(
    payload: Any, node: evidence.Span, payload_id: str | None,
) -> tuple[dict[str, Any], str | None]:
    """核对应用随后实际访问的第一条 Chat Completions 消息。"""
    schema = "chat_completions.message.v1"
    try:
        message = payload["choices"][0]["message"]
        if not isinstance(message, dict):
            raise TypeError("模型消息必须是对象")
    except (TypeError, IndexError, KeyError):
        node.record("model.validation.failed", data={
            "source_payload_id": payload_id, "schema": schema, "field": "choices[0].message",
        })
        raise
    validated = node.record("model.validated", message, label="validated_message",
                            data={"source_payload_id": payload_id, "schema": schema})
    return message, validated


@contextmanager
def direct_chat_json(
    client: httpx.Client, url: str, *, body: dict[str, Any], headers: dict[str, str],
    name: str, logical_request_id: str | None = None,
    on_attempt: Callable[[str], None] | None = None,
) -> Iterator[tuple[Any, evidence.Span, str | None]]:
    """为已有直连消费者提供协议对象，业务解析继续在当前执行内完成。"""
    existing = evidence.current_run()
    scope = nullcontext(existing) if existing is not None else evidence.execution(name)
    logical_id = logical_request_id or uuid4().hex
    with scope, evidence.span("model_request", name, logical_request_id=logical_id):
        response, attempt = post_json(client, url, body=body, headers=headers,
                                      name=name, logical_request_id=logical_id, on_attempt=on_attempt)
        response.raise_for_status()
        assert attempt is not None
        with evidence.span("model_processing", name, data={
            "source_span_id": attempt.span.span_id, "source_payload_id": attempt.raw_payload_id,
        }) as node:
            assert node is not None
            payload, payload_id = parse_chat_payload(response, attempt, node)
            yield payload, node, payload_id
