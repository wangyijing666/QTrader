"""飞书用户管理：chat_id 存储、通知开关"""
import logging
from typing import Optional

from client.services.db_pool import execute_query

logger = logging.getLogger(__name__)

# 初始化表
_INIT_SQL = """
CREATE TABLE IF NOT EXISTS feishu_users (
    chat_id VARCHAR(64) PRIMARY KEY COMMENT '飞书会话 ID',
    user_id VARCHAR(64) DEFAULT '' COMMENT '飞书用户 ID（open_id）',
    user_name VARCHAR(128) DEFAULT '' COMMENT '用户名',
    notify_enabled TINYINT(1) DEFAULT 1 COMMENT '是否开启推送通知',
    first_chat_at DATETIME DEFAULT CURRENT_TIMESTAMP COMMENT '首次对话时间',
    last_chat_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后对话时间',
    INDEX idx_user_id (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='飞书用户表'
"""


def init_table():
    """初始化 feishu_users 表"""
    try:
        execute_query(_INIT_SQL)
        logger.info("feishu_users 表初始化完成")
    except Exception as e:
        logger.exception("feishu_users 表初始化失败")


def record_chat(chat_id: str, user_id: str = "", user_name: str = "") -> None:
    """记录用户对话（首次对话时插入，后续更新最后对话时间）"""
    from client.services.db_pool import get_conn
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO feishu_users (chat_id, user_id, user_name)
                   VALUES (%s, %s, %s)
                   ON DUPLICATE KEY UPDATE
                   user_id = IF(VALUES(user_id) != '', VALUES(user_id), user_id),
                   user_name = IF(VALUES(user_name) != '', VALUES(user_name), user_name)""",
                (chat_id, user_id, user_name),
            )
        conn.commit()
        conn.close()
        logger.info(f"记录飞书用户成功: chat_id={chat_id}")
    except Exception as e:
        logger.exception("记录飞书用户失败: chat_id=%s", chat_id)


def get_notify_users() -> list[dict]:
    """获取所有用户的通知状态"""
    try:
        rows = execute_query(
            "SELECT chat_id, user_name, notify_enabled FROM feishu_users"
        )
        return [{"chat_id": r["chat_id"], "user_name": r["user_name"], "notify_enabled": bool(r["notify_enabled"])} for r in (rows or [])]
    except Exception as e:
        logger.exception("获取通知用户失败")
        return []


def set_notify_enabled(chat_id: str, enabled: bool) -> None:
    """设置用户的推送通知开关"""
    from client.services.db_pool import get_conn
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE feishu_users SET notify_enabled = %s WHERE chat_id = %s",
                (1 if enabled else 0, chat_id),
            )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.exception("设置通知开关失败: chat_id=%s", chat_id)


def is_user_registered(chat_id: str) -> bool:
    """检查用户是否已注册（之前聊过天）"""
    try:
        rows = execute_query(
            "SELECT COUNT(*) as cnt FROM feishu_users WHERE chat_id = %s", (chat_id,)
        )
        return (rows[0]["cnt"] if rows else 0) > 0
    except Exception:
        return False
