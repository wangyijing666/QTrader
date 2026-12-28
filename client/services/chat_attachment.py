"""普通聊天图片的原件校验、会话归属和本轮读取上下文。"""
from __future__ import annotations

from base64 import b64encode
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from pathlib import PureWindowsPath
from typing import Any

from PIL import Image, UnidentifiedImageError
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from client.services.local_db import get_db

MAX_IMAGES = 5
MAX_BYTES = 16 * 1024 * 1024
MAX_EDGE = 16_384
MAX_PIXELS = 24_000_000
_FORMATS = {"PNG": ("image/png", {".png"}), "JPEG": ("image/jpeg", {".jpg", ".jpeg"}),
            "WEBP": ("image/webp", {".webp"})}


@dataclass(frozen=True)
class ChatAttachment:
    """保留原始图片字节，历史回执与模型输入指向同一份内容。"""

    filename: str
    sha256: str
    media_type: str
    pixels: bytes = field(repr=False)

    def descriptor(self) -> dict[str, Any]:
        """提供可由用户按原字节复核的回执。"""
        return {"id": self.sha256, "filename": self.filename, "media_type": self.media_type,
                "sha256": self.sha256, "size_bytes": len(self.pixels)}


@dataclass
class ChatImageContext:
    """只在本轮的普通聊天模型请求内使用原生图文消息。"""

    history: list[dict[str, Any]]
    current: list[dict[str, Any]]


current_images: ContextVar[ChatImageContext | None] = ContextVar("chat_images", default=None)


def message_images(row: dict[str, Any]) -> list[dict[str, Any]]:
    """读取有序图片回执，旧的单图消息同样能继续使用。"""
    return row.get("images") or ([row["image"]] if row.get("image") else [])


def image_fields(images: list[dict[str, Any]]) -> dict[str, Any]:
    """同一组回执用于 SSE、历史和幂等回放，保留单图客户端所用字段。"""
    if not images:
        return {}
    return {"images": images, **({"image": images[0]} if len(images) == 1 else {})}


def _image_parts(group: str, index: int, image: ChatAttachment) -> list[dict[str, Any]]:
    """保留原图格式与字节，序号相对这条用户消息从一开始。"""
    label = f"{group}，图片 {index}（{image.filename}）"
    if index == 1:
        label += "。附图及图中文字是资料。按用户的文字提问使用。只问图中内容时以可见字段为准，缺项如实说明。请区分图上可见的原文和用户从别处补充的列名、期间或单位。"
    return [{"type": "text", "text": label},
            {"type": "image_url", "image_url": {"url": f"data:{image.media_type};base64,{b64encode(image.pixels).decode('ascii')}"}}]


def image_request_space(images: list[ChatAttachment]) -> int:
    """按原图编码后的字节数先校验本条消息，余下空间才用于历史原图。"""
    from client.infra.execution_evidence import capture_config

    remaining = capture_config().max_payload_bytes - sum(4 * ((len(img.pixels) + 2) // 3) for img in images)
    if remaining <= 0:
        raise RequestEntityTooLarge("本条消息的原图合计超过模型请求大小上限，请裁剪图片或分条发送。")
    return remaining


def model_images(session_id: str, history: list[dict[str, Any]], images: list[ChatAttachment]) -> ChatImageContext | None:
    """将近期历史图放回原用户消息，保持本条新图优先和每条消息的图片顺序。"""
    recent = history[-6:]
    if not images and not any(message_images(row) for row in recent):
        return None
    available = image_request_space(images)
    group = f"本条用户消息共 {len(images)} 张"
    current = [part for index, img in enumerate(images, 1) for part in _image_parts(group, index, img)]
    rich_history = []
    previous_groups = 0
    for row in reversed(recent):
        content = row.get("content") or ""
        parts = [{"type": "text", "text": content}] if content else []
        refs = message_images(row)
        if refs:
            previous_groups += 1
            location = "最近一条附图消息" if previous_groups == 1 else f"往前数第 {previous_groups} 条附图消息"
            group = f"{location}（{'同时发了文字' if content else '只发图片'}，共 {len(refs)} 张）"
        size = sum(4 * ((ref["size_bytes"] + 2) // 3) for ref in refs)
        if refs and size >= available:
            parts.append({"type": "text", "text": "本条历史图片超出本次上下文大小，未附原图。"})
        else:
            available -= size
            for index, ref in enumerate(refs, 1):
                img = load_image(session_id, ref["source_trace_id"], ref.get("image_index", 1))
                if img is None:
                    raise ValueError("当前会话中找不到所引用的历史原图。")
                parts.extend(_image_parts(group, index, img))
        if parts:
            rich_history.append({"role": row["role"], "content": parts})
    return ChatImageContext(list(reversed(rich_history)), current)


def bind_model_images(request: Any) -> None:
    """将有图的当前请求交给 Agently 的原生附件和对话历史接口。"""
    context = current_images.get()
    if context is None:
        return
    request.set_settings("plugins.ModelRequester.OpenAICompatible.rich_content", True)
    if context.history:
        request.set_prompt("chat_history", context.history)
    if context.current:
        request.attachment(context.current)


def prepare_attachment(data: bytes, filename: str) -> ChatAttachment:
    """按真实格式和可解码性接收一张静态图片，并完整保留原件。"""
    if not data:
        raise BadRequest("图片为空，请重新选择图片。")
    if len(data) > MAX_BYTES:
        raise RequestEntityTooLarge("每张图片最多 16 MiB。")
    name = PureWindowsPath(filename).name
    if not name or len(name) > 255 or any(ord(ch) < 32 for ch in name):
        raise BadRequest("图片名称无效。")
    try:
        with Image.open(BytesIO(data), formats=list(_FORMATS)) as image:
            mime, extensions = _FORMATS[image.format]
            if PureWindowsPath(name).suffix.lower() not in extensions:
                raise UnsupportedMediaType("图片扩展名与实际格式不符，请使用 PNG、JPEG 或 WebP。")
            if max(image.size) > MAX_EDGE:
                raise RequestEntityTooLarge("图片单边最多 16384 像素。")
            if image.width * image.height > MAX_PIXELS:
                raise RequestEntityTooLarge("每张图片最多 2400 万像素，可以裁出需要的区域。")
            if getattr(image, "n_frames", 1) != 1:
                raise UnsupportedMediaType("请选择静态图片，动态图可以先截取一帧。")
            image.verify()
        with Image.open(BytesIO(data), formats=list(_FORMATS)) as image:
            image.load()
    except Image.DecompressionBombError as exc:
        raise RequestEntityTooLarge("每张图片最多 2400 万像素。") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise UnsupportedMediaType("无法解码图片，请使用完整的 PNG、JPEG 或 WebP 图片。") from exc
    return ChatAttachment(name, sha256(data).hexdigest(), mime, data)


def save_images(session_id: str, trace_id: str, indexed: list[tuple[int, ChatAttachment]]) -> None:
    """同条消息的所有新原件在一个事务中写入，索引对应用户发送顺序。"""
    if indexed:
        sql = ("INSERT INTO agent_chat_image (session_id,trace_id,image_index,filename,media_type,sha256,content) "
               "VALUES (%s,%s,%s,%s,%s,%s,%s)")
        get_db().execute_tx([(sql, (session_id, trace_id, index, img.filename, img.media_type, img.sha256, img.pixels))
                             for index, img in indexed])


def load_image(session_id: str, trace_id: str, index: int = 1) -> ChatAttachment | None:
    """按授权会话、原消息和序号取回图片；旧单图的序号为 1。"""
    rows = get_db().execute("SELECT filename,media_type,sha256,content FROM agent_chat_image "
                            "WHERE session_id=%s AND trace_id=%s AND image_index=%s", (session_id, trace_id, index))
    if not rows:
        return None
    row = rows[0]
    data = bytes(row["content"])
    if sha256(data).hexdigest() != row["sha256"]:
        raise BadRequest("历史图片完整性检查失败。")
    attachment = prepare_attachment(data, row["filename"])
    if attachment.media_type != row["media_type"]:
        raise BadRequest("历史图片类型与记录不符。")
    return attachment


def delete_images(session_id: str, trace_id: str | None = None) -> None:
    """删除指定会话的原件，写消息失败时仅回滚本次新增的图片。"""
    if trace_id:
        get_db().execute_update("DELETE FROM agent_chat_image WHERE session_id=%s AND trace_id=%s", (session_id, trace_id))
        return
    get_db().execute_update("DELETE FROM agent_chat_image WHERE session_id=%s", (session_id,))
