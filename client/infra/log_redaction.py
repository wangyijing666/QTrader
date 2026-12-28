"""日志脱敏（spec 93 §7.3）

**统一出口原则**：脱敏只在落盘函数里做一次，不依赖各调用点自觉——
只要漏一个出口，前面所有努力都白费。

处理三类内容：

1. **凭据**：`sk-` / `Bearer` / 敏感键名的值 → `<redacted>`，绝不落盘；
2. **个人标识**：手机号、邮箱、身份证 → 打码（保留首尾，便于人工核对）；
3. **大字符串**：超过阈值时存 `blobs/<sha256>.txt`，日志里只留
   `{"_ref", "sha256", "_chars"}` 引用，不把原文抄进日志。

**失败策略**：脱敏本身异常 → 整行丢弃（返回 `None`）并打 warning，
**不得原样落盘**。日志少一行可以接受，泄漏一行不行。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: 键名精确命中即整值替换（小写比较）；`input_tokens` 这类计数不在集合内
SENSITIVE_KEYS = frozenset({
    "password", "passwd", "secret", "api_key", "apikey", "authorization",
    "access_token", "refresh_token", "token", "client_secret",
})

# 连续的本地部分只匹配一次。缺少有效域名时保留整段并继续扫描。
_EMAIL = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*+(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})?")


def _mask_email(match: re.Match[str]) -> str:
    """沿用原邮箱打码形式，普通文本原样返回。"""
    domain = match[2]
    return f"{match[1]}***{domain}" if domain else match[0]


#: 文本级脱敏规则（顺序敏感：先凭据、再个人标识）
PATTERNS: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = [
    (re.compile(r"(sk-|oc_sk-)[A-Za-z0-9_\-]{8,}"), r"\1<redacted>"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1<redacted>"),
    (re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)"), r"\1****\2"),
    (_EMAIL, _mask_email),
    (re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)"), r"\1********\2"),
]

REDACTED = "<redacted>"
_CORRELATION_IDS = frozenset({
    "trace_id", "origin_trace_id", "session_id", "clarification_id", "response_id",
    "run_id", "root_run_id", "parent_run_id", "execution_id",
})
_UUID4 = re.compile(r"[a-fA-F0-9]{8}-?[a-fA-F0-9]{4}-?4[a-fA-F0-9]{3}-?[89abAB][a-fA-F0-9]{3}-?[a-fA-F0-9]{12}")


def sanitize_text(value: str) -> str:
    """对单个字符串套用脱敏规则"""
    text = value
    for pattern, replacement in PATTERNS:
        if pattern is _EMAIL and "@" not in text:
            continue
        text = pattern.sub(replacement, text)
    return text


def _store_blob(value: str, directory: Path) -> dict[str, Any]:
    """大字符串落 blob，返回引用（同内容按哈希天然去重）"""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    blob_dir = directory / "blobs"
    blob_dir.mkdir(parents=True, exist_ok=True)
    path = blob_dir / f"{digest}.txt"
    if not path.exists():
        path.write_text(value, encoding="utf-8")
    return {
        "_ref": f"blobs/{digest}.txt",
        "sha256": digest,
        "_chars": len(value),
    }


def sanitize_value(value: Any, *, blob_dir: Path | str | None = None,
                   blob_limit: int = 0) -> Any:
    """递归脱敏：dict / list / str，其余类型原样返回"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name.lower() in SENSITIVE_KEYS and isinstance(item, str):
                cleaned[name] = REDACTED
            elif name in _CORRELATION_IDS and isinstance(item, str) and _UUID4.fullmatch(item):
                # 只保留系统结构字段中符合 UUID4 的值；自由文本仍按个人标识规则处理。
                cleaned[name] = item
            else:
                cleaned[name] = sanitize_value(item, blob_dir=blob_dir,
                                               blob_limit=blob_limit)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, blob_dir=blob_dir, blob_limit=blob_limit)
                for item in value]
    if isinstance(value, str):
        value = sanitize_text(value)
        if blob_dir is not None and blob_limit > 0 and len(value) > blob_limit:
            return _store_blob(value, Path(blob_dir))
        return value
    return value


def sanitize_json_line(row: dict[str, Any], *, blob_dir: Path | str | None = None,
                       blob_limit: int = 0) -> str | None:
    """把一行事件脱敏后序列化；异常返回 `None`（调用方丢弃该行）"""
    try:
        cleaned = sanitize_value(row, blob_dir=blob_dir, blob_limit=blob_limit)
        return json.dumps(cleaned, ensure_ascii=False, default=str)
    except Exception as e:  # noqa: BLE001 — 失败必须丢弃，不能原样落盘
        logger.warning("[LOG_REDACT] 脱敏失败，丢弃该行: %s", e)
        return None


__all__ = ["SENSITIVE_KEYS", "PATTERNS", "REDACTED",
           "sanitize_text", "sanitize_value", "sanitize_json_line"]
