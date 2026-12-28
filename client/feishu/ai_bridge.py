"""AI 对话桥接模块：调用 QTrader chat-stream API"""
import json
from typing import AsyncGenerator
import httpx
from client.app.chat_access import sign_feishu


class ChatEvent:
    """聊天事件"""
    def __init__(self, event_type: str, data: dict):
        self.type = event_type
        self.data = data
        self.content = data.get("content", "")
        self.name = data.get("name", "")
        self.ok = data.get("ok", False)
        self.message = data.get("message", "")


async def call_chat_stream(
    session_id: str,
    message: str,
    base_url: str = "http://127.0.0.1:5858",
    timeout: float = 120,
    *, app_id: str, user: str, private: bool, delivery_key: str | None = None,
) -> AsyncGenerator[ChatEvent, None]:
    """调用 QTrader /api/agent/chat-stream，yield SSE 事件

    Args:
        session_id: 会话 ID（用于多轮对话）
        message: 用户消息
        base_url: QTrader 后端地址
        timeout: 请求超时（秒）

    Yields:
        ChatEvent: 聊天事件（chunk/tool/tool_result/done/error）
    """
    url = f"{base_url}/api/agent/chat-stream"
    payload = {"message": message, "session_id": session_id, "surface": "feishu"}
    signature = sign_feishu(payload, app_id, user, private)
    headers = {"X-QTrader-Feishu": signature}
    if delivery_key:
        headers["Idempotency-Key"] = delivery_key

    async with httpx.AsyncClient() as client:
        async with client.stream(
            "POST",
            url,
            json=payload,
            headers=headers,
            timeout=timeout,
        ) as resp:
            resp.raise_for_status()

            current_event = ""
            async for line in resp.aiter_lines():
                line = line.strip()

                # 解析 event: 行（事件类型）
                if line.startswith("event: "):
                    current_event = line[7:]
                    continue

                # 解析 data: 行（事件数据）
                if line.startswith("data: "):
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        event_data = json.loads(data_str)
                        # 用 event: 行的类型，如果没有则用 JSON 里的 type
                        event_type = current_event or event_data.get("type", "")
                        yield ChatEvent(event_type, event_data)
                    except (json.JSONDecodeError, KeyError):
                        continue
                    finally:
                        current_event = ""
