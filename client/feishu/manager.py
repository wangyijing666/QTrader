"""飞书机器人管理器：自动启动、心跳、重连、持久化"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from lark_oapi.channel import FeishuChannel

from .config import load_feishu_config
from .bridge import FeishuChatBridge
from .notify import set_channel

logger = logging.getLogger(__name__)


class FeishuBotManager:
    """飞书机器人管理器

    功能：
    - 自动启动/停止飞书机器人
    - 心跳机制：断线自动重连
    - 连接状态管理
    - 消息持久化（通过 FeishuChatBridge）
    """

    def __init__(self):
        self._channel: Optional[FeishuChannel] = None
        self._bridge: Optional[FeishuChatBridge] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._status = "offline"  # offline / online / reconnecting / stopping
        self._started = False
        self._reconnect_count = 0
        self._max_reconnect = 5
        self._heartbeat_interval = 30  # 秒
        self._stop_event = threading.Event()

    @property
    def status(self) -> dict:
        """获取连接状态"""
        return {
            "status": self._status,
            "started": self._started,
            "reconnect_count": self._reconnect_count,
            "heartbeat_interval": self._heartbeat_interval,
        }

    def wait_until_ready(self, timeout: float = 15.0,
                         interval: float = 0.5) -> bool:
        """等待长连接就绪；就绪返回 True

        为什么不能固定 sleep：建连耗时随网络与飞书侧波动（实测 1~4s），固定等待
        要么白等、要么不够，都不如按真实状态轮询。以下情形立即返回 False，不等满
        超时：未启动（未配置/启动失败）、等待期间被要求停止、已放弃重连。

        Args:
            timeout: 最长等待秒数
            interval: 轮询间隔秒数

        Returns:
            True 表示已在线（可以投递）；False 表示未就绪
        """
        if not self._started:
            return False

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self._status == "online":
                return True
            if self._stop_event.is_set():
                return False
            if self._reconnect_count > self._max_reconnect:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)

    def start(self) -> None:
        """启动飞书机器人（在后台线程运行）

        Raises:
            ValueError: 配置不完整（缺 app_id/app_secret）。**先加载配置再起线程**：
                否则线程起来后每次连接都在后台抛异常并静默重连，调用方以为启动成功
                （server.py 的"启动失败"分支永远走不到），还会让等就绪的调用方白等。
        """
        if self._started:
            logger.warning("飞书机器人已在运行")
            return

        load_feishu_config()        # 配置缺失即抛，不起永远连不上的后台线程

        self._started = True
        self._status = "offline"
        self._stop_event.clear()

        self._thread = threading.Thread(
            target=self._run_loop,
            name="feishu-bot",
            daemon=True,
        )
        self._thread.start()
        logger.info("飞书机器人后台线程已启动")

    def stop(self) -> None:
        """停止飞书机器人"""
        if not self._started:
            return

        self._status = "stopping"
        self._stop_event.set()

        # 在事件循环中停止 channel
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._stop_channel(),
                self._loop,
            )

        # 等待线程结束
        if self._thread:
            self._thread.join(timeout=10)

        self._started = False
        self._status = "offline"
        logger.info("飞书机器人已停止")

    async def _stop_channel(self) -> None:
        """停止飞书连接"""
        if self._channel:
            try:
                await self._channel.stop()
            except Exception as e:
                logger.exception("停止飞书连接失败")
            finally:
                self._channel = None
                self._bridge = None

    def _run_loop(self) -> None:
        """在后台线程运行事件循环"""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        try:
            self._loop.run_until_complete(self._run_with_reconnect())
        except Exception as e:
            logger.exception("飞书机器人事件循环异常")
        finally:
            self._loop.close()

    async def _run_with_reconnect(self) -> None:
        """带重连的运行"""
        self._reconnect_count = 0

        while self._started and not self._stop_event.is_set():
            try:
                await self._connect_and_run()
            except Exception as e:
                logger.exception(f"飞书连接异常: {e}")
                self._status = "reconnecting"
                self._reconnect_count += 1

                if self._reconnect_count > self._max_reconnect:
                    logger.error(f"重连次数超过上限 {self._max_reconnect}，停止重连")
                    self._status = "offline"
                    break

                # 指数退避重连
                wait_time = min(2 ** self._reconnect_count, 60)
                logger.info(f"等待 {wait_time} 秒后重连 (第 {self._reconnect_count} 次)")
                await asyncio.sleep(wait_time)

    async def _connect_and_run(self) -> None:
        """连接飞书并运行"""
        # 加载配置
        config = load_feishu_config()

        from lark_oapi.channel import FeishuChannel
        import lark_oapi as lark

        # 创建飞书 Channel
        self._channel = FeishuChannel(
            app_id=config["app_id"],
            app_secret=config["app_secret"],
            encrypt_key=config["encrypt_key"],
            verification_token=config["verification_token"],
            log_level=lark.LogLevel.WARNING,
        )

        # 连接飞书
        logger.info("正在连接飞书长连接...")
        await self._channel.connect_until_ready(timeout=30)

        identity = self._channel.bot_identity
        if identity:
            logger.info(f"机器人已就绪: {identity.name}")
            self._status = "online"
            self._reconnect_count = 0  # 连接成功，重置计数
        else:
            raise RuntimeError("机器人身份未解析")

        # 创建桥接器
        self._bridge = FeishuChatBridge(self._channel, app_id=config["app_id"])

        # 注册消息处理器
        self._bridge.start_listening()

        # 设置通知模块的 channel 引用
        set_channel(self._channel, self._loop)

        logger.info("飞书机器人已启动，等待消息...")

        # 心跳循环
        while self._started and not self._stop_event.is_set():
            await asyncio.sleep(self._heartbeat_interval)
            # TODO: 发送心跳包（如果飞书 API 需要）

    def get_status(self) -> dict:
        """获取状态（供 API 调用）"""
        return {
            "status": self._status,
            "started": self._started,
            "reconnect_count": self._reconnect_count,
            "heartbeat_interval": self._heartbeat_interval,
        }


# 单例
_feishu_manager: Optional[FeishuBotManager] = None


def get_feishu_manager() -> FeishuBotManager:
    """获取飞书机器人管理器单例"""
    global _feishu_manager
    if _feishu_manager is None:
        _feishu_manager = FeishuBotManager()
    return _feishu_manager
