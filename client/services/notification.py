"""站内通知（铃铛）— 通知中心

写入/查询/已读站内通知，供前端顶栏铃铛轮询。与 `alert_router`（外发飞书告警）
互补：本模块是**应用内**通知留存。表 `app_notification`。
"""
from __future__ import annotations

import logging
from typing import Any

from client.services.local_db import get_db

logger = logging.getLogger(__name__)

_LEVELS = ("info", "warn", "error", "success")


def create_notification(level: str, title: str, content: str = "",
                        source: str = "") -> int:
    """写入一条站内通知，返回 id。level 非法归 'info'。

    Args:
        level: info / warn / error / success
        title: 标题（≤200）
        content: 正文（≤1000）
        source: 来源标识（如 sim / plan / task）
    """
    lv = level if level in _LEVELS else "info"
    return get_db("live").execute_insert(
        "INSERT INTO app_notification (level, title, content, source) "
        "VALUES (%s,%s,%s,%s)",
        (lv, (title or "")[:200], (content or "")[:1000], (source or "")[:50]))


def list_notifications(limit: int = 20, unread_only: bool = False) -> list[dict[str, Any]]:
    """列出通知（倒序）；unread_only 只取未读。"""
    limit = min(max(int(limit or 20), 1), 100)
    where = "WHERE is_read=0" if unread_only else ""
    rows = get_db("live").execute(
        f"SELECT id, level, title, content, source, is_read, created_at "
        f"FROM app_notification {where} ORDER BY id DESC LIMIT %s", (limit,))
    out = []
    for r in rows:
        d = dict(r)
        d["is_read"] = bool(r["is_read"])
        if d.get("created_at") is not None:
            d["created_at"] = d["created_at"].strftime("%Y-%m-%d %H:%M:%S")
        out.append(d)
    return out


def unread_count() -> int:
    """未读通知数"""
    rows = get_db("live").execute(
        "SELECT COUNT(*) AS n FROM app_notification WHERE is_read=0")
    return int(rows[0]["n"]) if rows else 0


def mark_read(notif_id: int) -> bool:
    """标记单条已读"""
    return get_db("live").execute_update(
        "UPDATE app_notification SET is_read=1 WHERE id=%s", (int(notif_id),)) > 0


def mark_all_read() -> int:
    """全部标记已读，返回影响行数"""
    return get_db("live").execute_update(
        "UPDATE app_notification SET is_read=1 WHERE is_read=0")
