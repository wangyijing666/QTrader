"""Spec 113 正文入库前的脱敏、编码与完整性清单。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
import re
from typing import Any, Iterator
from urllib.parse import quote, quote_plus
from uuid import uuid4

from pydantic import BaseModel

from client.infra.log_redaction import REDACTED, SENSITIVE_KEYS, sanitize_text
from client.services.execution_evidence_storage import Payload, json_text


class PayloadTooLarge(ValueError):
    """单份必需正文超过允许保存的大小。"""


@dataclass(frozen=True, slots=True)
class RedactedStreamBody:
    """已按流内上下文脱敏的 SSE 正文和对应的实际接收范围。"""

    body: bytes
    source_bytes: int
    redacted: bool


def _key(value: str) -> str:
    return value.strip().casefold().replace("_", "").replace("-", "")


_PRIVATE_KEYS = frozenset(_key(key) for key in {
    *SENSITIVE_KEYS, "proxy-authorization", "x-api-key", "cookie", "set-cookie",
    "phone", "email", "mobile", "id_card", "id_number", "reasoning_content",
    "reasoning_details", "reasoning_text", "encrypted_content", "thinking", "signature",
})
_PRIVATE_CONTENT_TYPES = {"thinking", "redacted_thinking", "reasoning"}
_ID_KEYS = {
    "trace_id", "origin_trace_id", "session_id", "source_session", "source_session_id", "origin_session_id",
    "clarification_id", "run_id",
    "root_run_id", "parent_run_id", "execution_id", "span_id", "parent_span_id",
    "payload_id", "source_payload_id", "reference_payload_id", "source_trace_id", "event_id", "otel_trace_id", "otel_span_id",
    "document_hash", "indexed_document_hash", "content_hash", "text_sha256", "snapshot_sha256", "embedding_sha256", "sha256",
    "logical_request_id", "attempt_id", "retrieval_id", "input_payload_id", "context_payload_id",
    "query_vector_payload_id", "source_span_id", "context_span_id", "last_payload_id",
    "document_payload_id", "vectors_payload_id", "manifest_sha256",
    "source_bytes_sha256", "background_trace_id",
    "framework_payload_id", "raw_tool_payload_id", "consumed_payload_id", "tool_budget_payload_id",
    "raw_tool_span_id", "consumption_span_id",
    "accepted_payload_id", "request_payload_id", "answer_payload_id", "action_call_id",
    "plan_execution_id", "interrupt_id", "evidence_trace_id", "evidence_payload_id",
    "framework_request_id", "framework_response_id", "framework_run_id", "replaces_logical_request_id",
}
_ID_LIST_KEYS = {"input_payload_ids", "source_trace_ids", "session_ids", "in_flight", "consumed_clarification_ids"}
_SYSTEM_ID = re.compile(r"(?:[0-9a-f]{16}|[0-9a-f]{32}|[0-9a-f]{64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\Z", re.I)
_TEXT_FIELDS = re.compile(r'(?<![\w-])([\w-]+|"(?:[^"\\]|\\.)+")\s*[:=]\s*')
_FIELD_VALUE = re.compile(r'''"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;&}\]]+''')
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_THINK_BLOCK = re.compile(r"<think>.*?(?:</think>|\Z)", re.I | re.S)


def text_for_storage(value: str, secrets: tuple[str, ...] = ()) -> str:
    """保护自由文本及不合法 JSON 中仍能定位的敏感字段。"""
    for secret in secrets:
        for representation in {secret, quote(secret, safe=""), quote_plus(secret)}:
            if len(representation) < 8:
                value = re.sub(r"(?<![\w-])" + re.escape(representation) + r"(?![\w-])", REDACTED, value)
            else:
                value = value.replace(representation, REDACTED)
    value = _THINK_BLOCK.sub(REDACTED, value)
    result: list[str] = []
    offset = 0
    for match in _TEXT_FIELDS.finditer(value):
        if match.start() < offset:
            continue
        field = match[1]
        if field.startswith('"'):
            try:
                field = json.loads(field)
            except ValueError:
                field = field[1:-1]
        if _key(field) not in _PRIVATE_KEYS:
            continue
        result.append(value[offset:match.end()])
        result.append(REDACTED)
        value_match = _FIELD_VALUE.match(value, match.end())
        if (value_match is None or value[value_match.start()] in "{["
                or (value_match[0][0] in {"\"", "'"} and (len(value_match[0]) == 1 or value_match[0][-1] != value_match[0][0]))
                or (field.casefold() in {"authorization", "proxy-authorization", "cookie", "set-cookie"}
                    and not value_match[0].startswith(('"', "'")))):
            # 值的边界无法证明时，只保留已判定安全的前缀和脱敏标记。
            offset = len(value)
            break
        offset = value_match.end()
    result.append(value[offset:])
    return sanitize_text("".join(result))


def _normalize(value: Any) -> Any:
    """把项目常用值投影为可序列化结构，保留精确小数和时间。"""
    if isinstance(value, BaseModel):
        return _normalize(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(key): _normalize(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(child) for child in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _clean(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        private_block = isinstance(value.get("type"), str) and value["type"] in _PRIVATE_CONTENT_TYPES
        cleaned: dict[str, Any] = {}
        for name, child in value.items():
            key = text_for_storage(name, secrets)
            if _key(name) in _PRIVATE_KEYS or (private_block and name in {"content", "text", "data", "summary"}):
                cleaned[key] = REDACTED
            elif name in _ID_KEYS and isinstance(child, str) and _SYSTEM_ID.fullmatch(child):
                cleaned[key] = child
            elif name == "action_call_id" and isinstance(child, str) and re.fullmatch(r"act_call_[0-9a-f]{32}", child):
                cleaned[key] = child
            elif name in _ID_LIST_KEYS and isinstance(child, list):
                cleaned[key] = [
                    item if isinstance(item, str) and _SYSTEM_ID.fullmatch(item) else _clean(item, secrets)
                    for item in child
                ]
            else:
                cleaned[key] = _clean(child, secrets)
        return cleaned
    if isinstance(value, list):
        return [_clean(item, secrets) for item in value]
    if isinstance(value, str):
        return text_for_storage(value, secrets)
    return value


def event_data(value: dict[str, Any], secrets: tuple[str, ...]) -> dict[str, Any]:
    """在元数据写入前应用与正文相同的敏感信息规则。"""
    return _clean(_normalize(value), secrets)


def configured_secrets(value: Any) -> tuple[str, ...]:
    """选取已知鉴权设置的实际值，仅供内存中的正文脱敏。"""
    def visit(item: Any) -> Iterator[str]:
        if isinstance(item, dict):
            for name, child in item.items():
                if _key(str(name)) in _PRIVATE_KEYS and isinstance(child, str) and child:
                    yield child
                else:
                    yield from visit(child)
        elif isinstance(item, list):
            for child in item:
                yield from visit(child)

    return tuple(sorted(set(visit(value)), key=lambda secret: (-len(secret), secret)))


def _decode_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("原始 JSON 有重复字段，按文本规则保护")
        seen[key] = value
    return seen


def load_http_json(content: bytes | str) -> Any:
    """读取 UTF-8 请求或响应的 JSON，并拒绝含义不确定的重复字段。"""
    source = content.decode("utf-8") if isinstance(content, bytes) else content
    return json.loads(source, object_pairs_hook=_decode_json_object)


def _http_body(original: bytes, fmt: str, secrets: tuple[str, ...]) -> bytes:
    source = original.decode("utf-8")
    if fmt != "json":
        return text_for_storage(source, secrets).encode("utf-8")
    try:
        parsed = load_http_json(source)
    except ValueError:
        # 语法失败时保留实际文本。对能独立解码的字符串检查转义后的明文。
        def clean_token(match: re.Match[str]) -> str:
            raw = match[0]
            try:
                value = json.loads(raw)
            except ValueError:
                return raw
            cleaned_value = text_for_storage(value, secrets)
            return raw if cleaned_value == value else json_text(cleaned_value)

        return text_for_storage(_JSON_STRING.sub(clean_token, source), secrets).encode("utf-8")
    cleaned = _clean(parsed, secrets)
    if cleaned == parsed:
        return original
    return json_text(cleaned).encode("utf-8")


def _utf8_chunks(data: bytes, limit: int) -> tuple[bytes, ...]:
    if not data:
        return (b"",)
    chunks = []
    start = 0
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        chunks.append(data[start:end])
        start = end
    return tuple(chunks)


def prepare_payload(
    value: Any, *, label: str, format: str | None, chunk_bytes: int, max_bytes: int,
    retained_until: datetime | None, secrets: tuple[str, ...],
    producer_complete: bool | None = None, capture_complete: bool = True,
) -> Payload:
    """只有脱敏完成、字节数和分块可校验的正文能进入存储。"""
    if not 4 <= chunk_bytes <= 262144:
        raise ValueError("正文分块大小必须介于 4 和 262144 字节之间")
    if isinstance(value, RedactedStreamBody):
        fmt = "sse"
        original = None
        original_bytes = value.source_bytes
        cleaned = value.body
        cleaned.decode("utf-8")
        redacted = value.redacted
    elif isinstance(value, bytes):
        fmt = format or "text"
        original = value
        if len(original) > max_bytes:
            raise PayloadTooLarge("实际正文超出单份证据上限")
        cleaned = _http_body(original, fmt, secrets)
    elif isinstance(value, str):
        fmt = format or "text"
        original = value.encode("utf-8")
        if len(original) > max_bytes:
            raise PayloadTooLarge("文本超出单份证据上限")
        cleaned = _http_body(original, fmt, secrets)
    else:
        fmt = format or "json"
        normalized = _normalize(value)
        original = json_text(normalized).encode("utf-8")
        if len(original) > max_bytes:
            raise PayloadTooLarge("结构正文超出单份证据上限")
        structured = _clean(normalized, secrets)
        if label == "sse_manifest" and isinstance(normalized, dict):
            # 这个字段是宿主对已脱敏流正文计算的摘要，连续数字不表示个人标识。
            checksum = normalized.get("stored_body_sha256")
            if isinstance(checksum, str) and re.fullmatch(r"[0-9a-f]{64}", checksum):
                structured["stored_body_sha256"] = checksum
        cleaned = json_text(structured).encode("utf-8")
    if original is not None:
        original_bytes = len(original)
        redacted = cleaned != original
    if len(cleaned) > max_bytes:
        raise PayloadTooLarge("脱敏正文超出单份证据上限")
    chunks = _utf8_chunks(cleaned, chunk_bytes)
    manifest = json_text([(len(part), sha256(part).hexdigest()) for part in chunks])
    content_sha = sha256(cleaned).hexdigest()
    return Payload(
        payload_id=uuid4().hex, label=label, format=fmt, chunks=chunks,
        original_bytes=original_bytes, stored_bytes=len(cleaned), redacted=redacted,
        capture_complete=capture_complete, producer_complete=producer_complete, sha256=content_sha,
        manifest=manifest, manifest_sha256=sha256(f"{content_sha}\n{manifest}".encode("utf-8")).hexdigest(),
        retained_until=retained_until,
    )
