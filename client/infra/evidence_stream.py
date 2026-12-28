"""OpenAI 兼容 SSE 的原始帧、片段范围及跨事件脱敏。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import json
import re
from typing import Any
from urllib.parse import quote, quote_plus

from client.infra.evidence_payload import (
    RedactedStreamBody,
    _clean,
    _decode_json_object,
    _FIELD_VALUE,
    _http_body,
    _key,
    _PRIVATE_KEYS,
    _TEXT_FIELDS,
    text_for_storage,
)
from client.infra.log_redaction import REDACTED
from client.services.execution_evidence_storage import json_text

_FRAME_END = re.compile(rb"(?:\r\n|\r(?!\n)|\n)(?:\r\n|\r(?!\n)|\n)")
_LINE_END = re.compile(r"\r\n|\r|\n")
_UNFINISHED_TOKEN = re.compile(r"""(?<![\w+@.%/\\'"<>:=\-])[\w+@.%/\\'"<>:=\-]+\Z""", re.ASCII)
_BEARER_START = re.compile(r"(?i)(?<![\w-])bearer(?:\s+[a-z0-9_.\-]*)?\Z")
_KEY_START = re.compile(r"""(?<![\w-])("(?:[^"\\]|\\.)*"|[a-zA-Z_\-]+)\s*(?::\s*)?\Z""")
_TEXT_FIELDS_IN_DELTA = frozenset({"content", "text", "arguments", "partial_json", "refusal"})
_MAX_TAIL = 16384
_MARKED = object()


@dataclass(slots=True)
class _Frame:
    raw: bytes
    begin: int
    end: int
    prefixes: list[str] = field(default_factory=list)
    values: str | None = None
    parsed: dict[str, Any] | None = None
    cleaned: dict[str, Any] | None = None
    unknown: str | None = None


@dataclass(frozen=True, slots=True)
class StreamBatch:
    """本次收到的范围、已可读取的帧与独立的结构化投影。"""

    body: RedactedStreamBody
    metadata: dict[str, Any]
    parsed_frames: tuple[dict[str, Any], ...]
    completed_arguments: tuple[dict[str, Any], ...]
    saw_done: bool


def _private_field(field: str) -> bool:
    if field.startswith('"'):
        try:
            field = json.loads(field)
        except ValueError:
            return False
    return _key(field) in _PRIVATE_KEYS


def _tail_start(text: str, secrets: tuple[str, ...]) -> int:
    """找出后续分片还可能补全的敏感尾部，暂不保存该尾部明文。"""
    start = len(text)
    for matcher in (_UNFINISHED_TOKEN, _BEARER_START):
        match = matcher.search(text)
        if match:
            start = min(start, match.start())
    name = _KEY_START.search(text)
    if name and _private_field(name[1]):
        start = min(start, name.start())
    for item in _TEXT_FIELDS.finditer(text):
        if _private_field(item[1]):
            remainder = text[item.end():]
            value = _FIELD_VALUE.match(remainder)
            if (not value or value.end() == len(remainder) or remainder.startswith(("{", "["))
                    or (remainder.startswith(('"', "'")) and not value[0][1:].endswith(remainder[0]))):
                start = min(start, item.start())
    lower = text.casefold()
    think = lower.rfind("<think>")
    if think > lower.rfind("</think>"):
        start = min(start, think)
    # 配置的令牌可包含空格或其他分隔符。这里只检查可能跨越当前边界的前缀。
    for secret in secrets:
        for pattern in {secret, quote(secret, safe=""), quote_plus(secret)}:
            for size in range(min(len(text), len(pattern) - 1, _MAX_TAIL), 0, -1):
                if size <= len(text) - start:
                    break
                if text.endswith(pattern[:size]):
                    start = len(text) - size
                    break
    return start


def _parse_frame(raw: bytes, begin: int, secrets: tuple[str, ...]) -> _Frame:
    frame = _Frame(raw=raw, begin=begin, end=begin + len(raw))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return frame
    data: list[str] = []
    for line in _LINE_END.split(text.rstrip("\r\n")):
        field, separator, value = line.partition(":")
        if field.lstrip("\ufeff") == "data":
            data.append(value.removeprefix(" ") if separator else "")
        else:
            frame.prefixes.append(line)
    if not data:
        frame.values = ""
        return frame
    frame.values = "\n".join(data)
    if frame.values.strip() == "[DONE]":
        return frame
    try:
        decoded = json.loads(frame.values, object_pairs_hook=_decode_json_object)
    except (ValueError, RecursionError):
        frame.unknown = frame.values
        return frame
    if isinstance(decoded, dict):
        frame.parsed = decoded
        frame.cleaned = _clean(decoded, secrets)
    else:
        frame.unknown = frame.values
    return frame


_Slot = tuple[dict[str, Any], str, str]


def _collect_slots(
    node: Any, cleaned: Any, path: tuple[Any, ...], groups: dict[tuple[Any, ...], list[_Slot]],
) -> None:
    if isinstance(node, dict) and isinstance(cleaned, dict):
        for name, item in node.items():
            safe = cleaned.get(name)
            if isinstance(item, str) and name in _TEXT_FIELDS_IN_DELTA and isinstance(safe, str):
                groups[path + (name,)].append((cleaned, name, item))
            elif isinstance(item, (dict, list)):
                _collect_slots(item, safe, path + (name,), groups)
    elif isinstance(node, list) and isinstance(cleaned, list):
        for index, (item, safe) in enumerate(zip(node, cleaned)):
            identity = item.get("index") if isinstance(item, dict) else None
            _collect_slots(item, safe, path + (identity if type(identity) is int else index,), groups)


def _render(frame: _Frame, secrets: tuple[str, ...]) -> bytes:
    prefixes = [text_for_storage(line, secrets) for line in frame.prefixes]
    if frame.values is None:
        return b""
    if frame.parsed is not None:
        value = frame.values if frame.cleaned == frame.parsed else json_text(frame.cleaned)
    elif frame.unknown is not None:
        value = _http_body(frame.unknown.encode("utf-8"), "json", secrets).decode("utf-8")
        # 不可解析的 SSE 正文无法证明与其他增量的独立性。
        value = value if not value or _tail_start(value, secrets) == len(value) else REDACTED
    else:
        value = frame.values
    if prefixes == frame.prefixes and value == frame.values:
        return frame.raw
    clean_lines = [*prefixes, *(f"data: {line}" for line in value.split("\n"))]
    return ("\n".join(clean_lines) + "\n\n").encode("utf-8")


class SseArchive:
    """按实际 SSE 边界解析脱敏所需字段，应用消费仍使用原始字节。"""

    def __init__(self) -> None:
        self.received = 0
        self._framed = 0
        self._unframed = bytearray()
        self._tails: dict[tuple[Any, ...], str | object] = {}
        self._argument_text: dict[tuple[Any, ...], str] = {}
        self._arguments_complete: set[tuple[Any, ...]] = set()

    def _protect_text(
        self, path: tuple[Any, ...], slots: list[_Slot], secrets: tuple[str, ...], *, terminal: bool,
    ) -> None:
        before = self._tails.get(path, "")
        added = "".join(item[2] for item in slots)
        if before is _MARKED:
            for owner, key, _ in slots:
                owner[key] = REDACTED
            return
        assert isinstance(before, str)
        actual = before + added
        tail = _tail_start(actual, secrets) if not terminal else len(actual)
        whole_redaction = text_for_storage(actual, secrets) != actual
        offset = len(before)
        for owner, key, original in slots:
            if whole_redaction:
                owner[key] = REDACTED
            elif owner[key] == original and offset + len(original) > tail:
                owner[key] = original[:max(0, tail - offset)] + REDACTED
            offset += len(original)
        tail_size = len(actual) - tail
        if tail_size:
            self._tails[path] = actual[tail:] if tail_size <= _MAX_TAIL else _MARKED
        else:
            self._tails.pop(path, None)

    def _protect_arguments(
        self, path: tuple[Any, ...], slots: list[_Slot], secrets: tuple[str, ...],
    ) -> dict[str, Any] | None:
        actual = self._argument_text.get(path, "") + "".join(item[2] for item in slots)
        self._argument_text[path] = actual
        clean: bytes | None = None
        if path not in self._arguments_complete:
            try:
                value = json.loads(actual, object_pairs_hook=_decode_json_object)
                if isinstance(value, dict):
                    clean = _http_body(actual.encode("utf-8"), "json", secrets)
            except (ValueError, RecursionError):
                pass
        if clean is None or clean.decode("utf-8") != actual:
            for owner, key, _ in slots:
                owner[key] = REDACTED
        if clean is not None:
            self._arguments_complete.add(path)
            self._argument_text.pop(path, None)
            return {"field": list(path), "arguments": json.loads(clean), "actual_argument_bytes": len(actual.encode("utf-8"))}
        return None

    def append(self, body: bytes, secrets: tuple[str, ...], *, terminal: bool = False) -> StreamBatch:
        """归档可识别的完整帧，并为尚未闭合的字节保留准确的接收范围。"""
        batch_begin = self.received
        self.received += len(body)
        search_at = max(0, len(self._unframed) - 3)
        self._unframed.extend(body)
        frames: list[_Frame] = []
        offset = 0
        for match in _FRAME_END.finditer(self._unframed, search_at):
            end = match.end()
            frames.append(_parse_frame(bytes(self._unframed[offset:end]), self._framed + offset, secrets))
            offset = end
        frame_begin = self._framed
        self._framed += offset
        if offset:
            del self._unframed[:offset]
        saw_done = any(frame.values is not None and frame.values.strip() == "[DONE]" for frame in frames)
        groups: dict[tuple[Any, ...], list[_Slot]] = defaultdict(list)
        for frame in frames:
            if frame.parsed is not None and frame.cleaned is not None:
                _collect_slots(frame.parsed, frame.cleaned, (), groups)
        projections = []
        for path, slots in groups.items():
            if path[-1] in {"arguments", "partial_json"}:
                projection = self._protect_arguments(path, slots, secrets)
                if projection is not None:
                    projections.append(projection)
            else:
                self._protect_text(path, slots, secrets, terminal=terminal or saw_done)
        redactions = []
        unreadable = []
        readable = []
        for frame in frames:
            saved = _render(frame, secrets)
            if saved != frame.raw:
                redactions.append([frame.begin, frame.end])
            if frame.values is None:
                unreadable.append([frame.begin, frame.end])
            readable.append(saved)
        pending = self.received - self._framed
        source_bytes = offset if frames else len(body)
        return StreamBatch(
            RedactedStreamBody(b"".join(readable), source_bytes=source_bytes, redacted=bool(redactions or pending)),
            {
                "received_from": batch_begin, "received_to": self.received,
                "classified_from": frame_begin, "classified_to": self._framed,
                "unclassified_tail_bytes": pending, "redacted_frames": redactions,
                "invalid_utf8_frames": unreadable,
            },
            tuple(frame.parsed for frame in frames if frame.parsed is not None),
            tuple(projections), saw_done,
        )
