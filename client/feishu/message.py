"""飞书消息处理模块：接收消息、文本提取、@清洗"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from lark_oapi.channel.types import InboundMessage


# 消息文本清洗正则
AT_TAG_RE = re.compile(r"<at[^>]*>.*?</at>", re.DOTALL)
MENTION_PLACEHOLDER_RE = re.compile(r"@_(?:user_\d+|all)")
SPACES_RE = re.compile(r" {2,}")


def extract_text(msg: InboundMessage) -> Optional[str]:
    """从飞书消息中提取文本，去除 @提及

    过滤规则：
    - 忽略机器人消息
    - 忽略非文本消息
    - 忽略空消息
    - 去除 @提及标签和 SDK 占位符
    - 压缩连续空格
    """
    # 忽略机器人消息
    if msg.sender.is_bot:
        return None

    # 检查是否为文本消息
    if not hasattr(msg.content, "kind") or msg.content.kind != "text":
        return None

    # 提取文本
    text = msg.content_text

    # 去除 @提及标签
    text = AT_TAG_RE.sub("", text)

    # 去除 SDK 占位符
    for m in msg.mentions:
        if m.key:
            text = text.replace(m.key, "")
    text = MENTION_PLACEHOLDER_RE.sub("", text)

    # 压缩连续空格
    text = SPACES_RE.sub(" ", text).strip()

    return text or None
