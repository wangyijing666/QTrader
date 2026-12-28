# -*- coding: utf-8 -*-
"""飞书管理器：等待通道就绪（spec 50 告警补推时序）

背景：启动自检（数据补充告警）早于飞书长连接就绪，那时的推送必然落空并进入
待重推队列；补推若用固定 sleep 等待，会因建连耗时波动（实测 1~4s）而错过。
本测试锁定 `wait_until_ready` 的三态语义与 `start` 的配置快速失败。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import threading
import time

import pytest


def test_chat_bridge_shows_clarification_without_any_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧澄清回合只有事件，最终卡片仍须展示原问题与用户可选项。"""
    from client.feishu import bridge
    from client.feishu.ai_bridge import ChatEvent

    async def events(*args: Any, **kwargs: Any) -> AsyncIterator[ChatEvent]:
        yield ChatEvent("clarify", {"question": "指哪一个板块？", "options": [{"label": "银行Ⅱ"}, {"label": "银行服务"}]})
        yield ChatEvent("done", {"reason": "clarify"})

    output = AsyncMock()
    async def stream(chat: str, config: dict[str, Any]) -> None:
        await config["markdown"](output)

    monkeypatch.setattr(bridge, "init_table", lambda: None)
    monkeypatch.setattr(bridge, "call_chat_stream", events)
    channel = MagicMock(stream=stream)
    chat = bridge.FeishuChatBridge(channel, app_id="test")
    asyncio.run(chat._stream_reply("chat", "", "看银行", app_id="test", user="reader",
                                  private=False, session_key="public", delivery_key="turn"))
    visible = "".join(call.args[0] for call in output.append.await_args_list)
    assert visible.count("指哪一个板块？") == 1 and "银行Ⅱ" in visible and "银行服务" in visible

import client.feishu.manager as manager_mod
from client.feishu.manager import FeishuBotManager


def test_retired_feishu_endpoints_do_not_start_or_change_subscriptions() -> None:
    """旧入口明确报告弃用，读取状态和通知设置不需要连接 SDK 或数据库。"""
    from flask import Flask
    from client.feishu.api import feishu_bp

    app = Flask(__name__)
    app.register_blueprint(feishu_bp)
    client = app.test_client()
    status = client.get("/api/local/feishu/status").get_json()["data"]
    assert status["status"] == "retired" and status["started"] is False
    for method, path in (("post", "start"), ("post", "stop"), ("get", "notify"), ("post", "notify/old-chat")):
        response = client.open(f"/api/local/feishu/{path}", method=method.upper())
        assert response.status_code == 410 and response.get_json()["code"] == 410


def _manager(started: bool = True, status: str = "offline") -> FeishuBotManager:
    """构造一个不接真实网络的管理器（只操作内部状态）"""
    mgr = FeishuBotManager()
    mgr._started = started
    mgr._status = status
    return mgr


class TestWaitUntilReady:
    """就绪等待：就绪 True / 未启动立即 False / 超时 False / 放弃重连立即 False"""

    def test_not_started_returns_false_immediately(self) -> None:
        """未启动（未配置或启动失败）→ 立即 False，不白等"""
        # Arrange
        mgr = _manager(started=False)

        # Act
        t0 = time.monotonic()
        ok = mgr.wait_until_ready(timeout=5.0, interval=0.01)
        elapsed = time.monotonic() - t0

        # Assert
        assert ok is False
        assert elapsed < 0.5, "未启动时应立即返回，不应等待超时"

    def test_already_online_returns_true(self) -> None:
        """已在线 → 立即 True"""
        # Arrange
        mgr = _manager(started=True, status="online")

        # Act
        t0 = time.monotonic()
        ok = mgr.wait_until_ready(timeout=5.0, interval=0.01)
        elapsed = time.monotonic() - t0

        # Assert
        assert ok is True
        assert elapsed < 0.5

    def test_waits_until_online(self) -> None:
        """启动中 → 轮询直到在线，返回 True"""
        # Arrange
        mgr = _manager(started=True, status="offline")

        def _go_online() -> None:
            # 0.2s 而非更短：Windows 定时器精度约 ±15ms，留足余量避免
            # 「实际只睡了 0.094s」把下面的耗时断言打挂（断言依赖 sleep 精度是脆的）
            time.sleep(0.2)
            mgr._status = "online"

        threading.Thread(target=_go_online, daemon=True).start()

        # Act
        t0 = time.monotonic()
        ok = mgr.wait_until_ready(timeout=2.0, interval=0.01)
        elapsed = time.monotonic() - t0

        # Assert
        assert ok is True
        assert mgr._status == "online", "返回时状态应已在线"
        assert elapsed >= 0.1, "应等到真正在线才返回"

    def test_timeout_returns_false(self) -> None:
        """一直未就绪 → 到超时返回 False"""
        # Arrange
        mgr = _manager(started=True, status="offline")

        # Act
        t0 = time.monotonic()
        ok = mgr.wait_until_ready(timeout=0.15, interval=0.01)
        elapsed = time.monotonic() - t0

        # Assert
        assert ok is False
        assert 0.1 <= elapsed < 1.0

    def test_reconnect_exhausted_returns_false_immediately(self) -> None:
        """已放弃重连（超过上限）→ 立即 False，不再等满超时"""
        # Arrange
        mgr = _manager(started=True, status="offline")
        mgr._reconnect_count = mgr._max_reconnect + 1

        # Act
        t0 = time.monotonic()
        ok = mgr.wait_until_ready(timeout=5.0, interval=0.01)
        elapsed = time.monotonic() - t0

        # Assert
        assert ok is False
        assert elapsed < 0.5

    def test_stop_event_aborts_wait(self) -> None:
        """等待期间被要求停止 → 返回 False"""
        # Arrange
        mgr = _manager(started=True, status="offline")
        mgr._stop_event.set()

        # Act
        t0 = time.monotonic()
        ok = mgr.wait_until_ready(timeout=5.0, interval=0.01)
        elapsed = time.monotonic() - t0

        # Assert
        assert ok is False
        assert elapsed < 0.5


class TestStartConfigGuard:
    """start 的配置快速失败：缺凭据时直接抛，不起永远连不上的后台线程"""

    def test_start_raises_when_config_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """配置不完整 → ValueError，且 started 保持 False"""
        # Arrange
        def _boom() -> dict:
            raise ValueError(".env 缺少必需配置: app_id, app_secret")

        monkeypatch.setattr(manager_mod, "load_feishu_config", _boom)
        mgr = FeishuBotManager()

        # Act & Assert
        with pytest.raises(ValueError):
            mgr.start()
        assert mgr._started is False
        assert mgr._thread is None

def test_old_driver_cannot_start_with_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """即使留有旧凭据也不能起线程。"""
    monkeypatch.setenv("FEISHU_APP_ID", "unused")
    monkeypatch.setenv("FEISHU_APP_SECRET", "unused")
    mgr = FeishuBotManager()
    with pytest.raises(RuntimeError, match="飞书功能已弃用"):
        mgr.start()
    assert mgr.get_status()["started"] is False
