"""飞书推送通知：告警触发时主动发送消息"""
import asyncio
import logging
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# 同内容去重窗口（秒）：spec 50 起由 alert_router 统一做指纹抑制，
# 此处保留一层兜底（直接调用 broadcast_alert 的场景）
DEDUP_TTL = 300.0

_dedup_lock = threading.Lock()
_last_sent: dict[str, float] = {}


def reset_dedup() -> None:
    """清空广播去重表（测试隔离用）"""
    with _dedup_lock:
        _last_sent.clear()


# 全局 channel 引用（由 manager 设置）
_channel = None
_loop = None


def set_channel(channel, loop) -> None:
    """设置飞书 channel 和事件循环（由 manager 启动时调用）"""
    global _channel, _loop
    _channel = channel
    _loop = loop


async def _send_message(chat_id: str, text: str) -> bool:
    """异步发送消息"""
    if not _channel:
        logger.warning("飞书 channel 未初始化")
        return False
    try:
        await _channel.send(chat_id, text)
        return True
    except Exception as e:
        logger.exception(f"发送飞书消息失败: chat_id={chat_id}")
        return False


def send_notification(chat_id: str, text: str) -> bool:
    """同步发送飞书通知（供 plan_monitor 等同步代码调用）

    Args:
        chat_id: 飞书会话 ID
        text: 消息内容（Markdown 格式）

    Returns:
        是否发送成功
    """
    if not _channel or not _loop:
        logger.warning("飞书 channel 未就绪，跳过通知")
        return False

    # 在事件循环中执行异步发送
    try:
        future = asyncio.run_coroutine_threadsafe(
            _send_message(chat_id, text),
            _loop,
        )
        # 等待结果（最多 5 秒）
        result = future.result(timeout=5)
        return result
    except Exception as e:
        logger.exception(f"发送飞书通知失败: chat_id={chat_id}")
        return False


def broadcast_alert(title: str, content: str) -> int:
    """广播告警到所有开启通知的用户

    Args:
        title: 告警标题（如"交易计划触发"）
        content: 告警内容（Markdown 格式）

    Returns:
        成功发送的人数
    """
    from .users import get_notify_users

    users = get_notify_users()
    if not users:
        logger.info("没有开启飞书通知的用户")
        return 0

    # 去重：相同内容在 DEDUP_TTL 内不重复发送
    # 2026-09-23 修复（spec 50）：原实现使用 time.time() 却未 import time，
    # 一旦存在 notify_enabled 用户即抛 NameError，被 plan_monitor 的
    # `except Exception: pass` 静默吞掉 → 「交易计划触发」飞书推送长期失效。
    # 另：**去重时间戳只在投递成功后记录**——早期"通道未就绪"的失败尝试
    # 不得占用去重窗口，否则会挡掉 alert_router 的补推（实测踩过）。
    alert_key = f"{title}:{hash(content)}"
    now = time.time()
    with _dedup_lock:
        last = _last_sent.get(alert_key)
        if last is not None and now - last < DEDUP_TTL:
            logger.info("飞书通知去重: %s，%d 秒前已发送", title, int(now - last))
            return 0

    # 构建消息
    message = f"**{title}**\n\n{content}"

    success_count = 0
    for user in users:
        chat_id = user["chat_id"]
        if send_notification(chat_id, message):
            success_count += 1

    # 只在**投递成功**后记账（失败不占用去重窗口，允许 alert_router 补推）
    if success_count > 0:
        with _dedup_lock:
            _last_sent[alert_key] = now
            if len(_last_sent) > 200:      # 防无界增长
                deadline = now - DEDUP_TTL
                for k in [k for k, ts in _last_sent.items() if ts < deadline]:
                    _last_sent.pop(k, None)

    logger.info(f"飞书通知广播完成: {success_count}/{len(users)} 成功")
    return success_count
