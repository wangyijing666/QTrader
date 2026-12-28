"""飞书-AI 桥接模块：连接飞书消息和 QTrader AI 对话（流式输出版）"""
from __future__ import annotations

import logging
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from lark_oapi.channel import FeishuChannel
    from lark_oapi.channel.types import InboundMessage

from .message import extract_text
from .ai_bridge import call_chat_stream, ChatEvent
from .users import record_chat, init_table

logger = logging.getLogger(__name__)


class FeishuChatBridge:
    """飞书-AI 对话桥接器（流式输出版）

    功能：
    - 接收飞书单聊消息
    - 调用 QTrader AI 对话 API
    - 将 AI 回复以流式卡片形式发送回飞书（实时显示生成过程）
    - 工具调用进度在卡片中可见
    - 支持 /new 命令清除会话上下文
    - 自动记录 chat_id（首次对话时）
    """

    def __init__(
        self,
        channel: FeishuChannel,
        base_url: str = "http://127.0.0.1:5858",
        *, app_id: str,
    ) -> None:
        self.channel = channel
        self.base_url = base_url
        self.app_id = app_id
        # 会话映射：chat_id -> session_id
        self._sessions: dict[str, str] = {}

        # 初始化数据库表
        try:
            init_table()
        except Exception as e:
            logger.warning(f"初始化 feishu_users 表失败: {e}")

    def _get_session_id(self, chat_id: str) -> str:
        """获取或创建会话 ID"""
        if chat_id not in self._sessions:
            self._sessions[chat_id] = ""
        return self._sessions[chat_id]

    def _clear_session(self, chat_id: str) -> None:
        """清除会话（/new 命令）"""
        if chat_id in self._sessions:
            del self._sessions[chat_id]

    async def handle_message(self, msg: InboundMessage) -> None:
        """处理一条飞书消息"""
        text = extract_text(msg)
        if not text:
            return

        chat_id = msg.chat_id
        user_id = msg.sender.open_id if msg.sender else ""
        app_id = self.app_id
        if not app_id or not user_id:
            await self.channel.send(chat_id, "这条消息缺少经过验证的应用或用户身份。")
            return
        session_key = f"{app_id}/{user_id}/{chat_id}"
        logger.info(f"[RECV] chat_id={chat_id} text={text!r}")

        # 记录用户 chat_id（首次对话时自动记录）
        record_chat(chat_id, user_id)

        # 处理 /new 命令
        if text.strip().lower() == "/new":
            self._clear_session(session_key)
            await self.channel.send(chat_id, "会话已清除，可以开始新的对话。")
            logger.info(f"[NEW] chat_id={chat_id}")
            return

        # 获取会话 ID
        session_id = self._get_session_id(session_key)

        # 流式输出
        try:
            await self._stream_reply(chat_id, session_id, text, app_id=app_id, user=user_id,
                                     private=msg.chat_type == "p2p", session_key=session_key,
                                     delivery_key=sha256(f"{session_key}/{msg.id}".encode()).hexdigest()[:32])
        except Exception as e:
            logger.exception(f"[ERROR] chat_id={chat_id}")
            await self.channel.send(chat_id, f"处理消息时出错：{str(e)[:200]}")

    async def _stream_reply(self, chat_id: str, session_id: str, message: str, *,
                            app_id: str, user: str, private: bool, session_key: str, delivery_key: str) -> None:
        """流式输出 AI 回复（使用 CardKit 流式卡片）"""

        async def producer(stream: Any) -> None:
            """生产者：消费 SSE 事件，追加到飞书卡片"""
            body: list[str] = []
            prompts: dict[str, list[str]] = {}
            async for event in call_chat_stream(session_id, message, self.base_url,
                                                app_id=app_id, user=user, private=private, delivery_key=delivery_key):
                if event.type == "meta" and event.data.get("session_id"):
                    self._sessions[session_key] = str(event.data["session_id"])
                elif event.type == "tool":
                    # 工具开始：显示"正在调用 XXX..."
                    tool_label = self._get_tool_label(event.name)
                    await stream.append(f"\n**{tool_label}** 调用中...\n")

                elif event.type == "tool_result":
                    # 工具结果：显示"→ XXX：成功/失败" + 错误详情
                    status = "成功" if event.ok else "失败"
                    tool_label = self._get_tool_label(event.name)
                    if event.ok:
                        await stream.append(f"→ {tool_label}：{status}\n")
                    else:
                        # 显示失败原因（从 event.data 中提取）
                        error_msg = event.data.get("summary", "") if event.data else ""
                        if not error_msg:
                            error_msg = "未知错误"
                        await stream.append(f"→ {tool_label}：{status}（{error_msg[:100]}）\n")

                elif event.type == "chunk" and event.content:
                    # 文本生成：实时追加内容
                    body.append(event.content)
                    await stream.append(event.content)

                elif event.type in {"clarify", "done"}:
                    cards = [event.data] if event.type == "clarify" else event.data.get("clarifications") or []
                    for card in cards:
                        if isinstance(card, dict) and (question := card.get("question")):
                            prompts[question] = [item["label"] for item in card.get("options") or []
                                                 if isinstance(item, dict) and isinstance(item.get("label"), str)]
                    if event.type == "done":
                        visible = "".join(body)
                        for question, labels in prompts.items():
                            parts = [] if question in visible else [question]
                            choices = [label for label in labels if label not in question and label not in visible]
                            if choices:
                                parts.append("可选 " + "、".join(choices))
                            if parts:
                                await stream.append("\n\n" + "\n".join(parts))
                        if event.data.get("reason") == "cancelled" and event.data.get("message"):
                            await stream.append(event.data["message"])
                elif event.type == "error":
                    # 错误：显示错误信息
                    await stream.append(f"\n**错误：** {event.message}\n")

        # 使用 channel.stream 发送流式卡片
        await self.channel.stream(chat_id, {"markdown": producer})
        logger.info(f"[STREAM] chat_id={chat_id} 完成")

    def _get_tool_label(self, tool_name: str) -> str:
        """获取工具的中文标签"""
        labels = {
            "fin_base_stock_indicator_query": "个股基础指标",
            "get_market_quote": "实时行情",
            "get_kline_data": "K线数据",
            "get_market_overview": "市场概览",
            "get_market_status": "市场状态",
            "get_stock_news": "个股新闻",
            "get_financial_data": "财务数据",
            "get_report_data": "研报数据",
            "get_portfolio": "账户持仓",
            "generate_trade_plan": "生成交易计划",
            "scan_strategy": "策略扫描",
            "backtest_strategy": "策略回测",
            "get_sector": "板块查询",
            "get_sector_list": "板块列表",
            "get_sector_sentiment": "板块情绪",
        }
        return labels.get(tool_name, tool_name)

    def start_listening(self) -> None:
        """开始监听飞书消息"""
        self.channel.on("message", self.handle_message)
        logger.info("已注册消息处理器，等待用户消息...")
