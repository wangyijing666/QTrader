"""关键催化剂事件 MySQL 存储 — trade_calendar_catalyst 读写封装

每个来源成功读取后独立同步；旧模型记录和已撤回事件保留以供审计。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from threading import Lock
from typing import Any, Optional

from client.services.db_pool import get_connection, rows_as_dicts
from client.services.impact_schedule import save_schedule_days
from client.services.impact_storage import ensure_impact_storage
from client.services.report_dates import BEIJING

PUBLISHED_EVENT_FILTER = "source_url IS NOT NULL AND retired_at IS NULL"

# 表结构见 Mysql/QTrader.sql（与生产一致，惰性 ensure 保证测试库/缺表场景可建）
_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS trade_calendar_catalyst (
        id INT AUTO_INCREMENT PRIMARY KEY,
        event_date DATE NOT NULL,
        title VARCHAR(200) NOT NULL,
        category VARCHAR(30) NOT NULL DEFAULT 'policy',
        importance TINYINT NOT NULL DEFAULT 2,
        impact TEXT,
        ai_prompt TEXT,
        source VARCHAR(20) NOT NULL DEFAULT 'llm_catalyst',
        source_url VARCHAR(1000) DEFAULT NULL,
        retired_at DATETIME DEFAULT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY idx_catalyst_date_title (event_date, title),
        KEY idx_catalyst_date (event_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_table_ready = False
_table_lock = Lock()


def ensure_catalyst_table() -> None:
    """建表并部署来源和归档字段，保留旧记录。"""
    global _table_ready
    with _table_lock:
        if _table_ready:
            return
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(_CREATE_SQL)
                cur.execute("SHOW COLUMNS FROM trade_calendar_catalyst")
                columns = {row["Field"] for row in rows_as_dicts(cur)}
                for name, definition in (
                    ("source_url", "VARCHAR(1000) DEFAULT NULL"), ("retired_at", "DATETIME DEFAULT NULL"),
                ):
                    if name not in columns:
                        cur.execute(f"ALTER TABLE trade_calendar_catalyst ADD COLUMN {name} {definition}")
            conn.commit()
        finally:
            conn.close()
        _table_ready = True

_INSERT_SQL = """
    INSERT INTO trade_calendar_catalyst
    (event_date, title, category, importance, impact, ai_prompt, source, source_url)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
    category   = VALUES(category),
    importance = VALUES(importance),
    impact     = COALESCE(VALUES(impact), impact),
    ai_prompt  = COALESCE(VALUES(ai_prompt), ai_prompt),
    source     = VALUES(source),
    source_url = VALUES(source_url),
    retired_at = NULL,
    fetched_at = NOW()
"""


def save_catalyst_events(events: list[dict[str, Any]]) -> int:
    """幂等保存带原文的事件，供已核实的人工补录使用。"""
    if not events:
        return 0
    ensure_catalyst_table()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.executemany(_INSERT_SQL, [_event_values(ev, ev["source"], ev["source_url"]) for ev in events])
        conn.commit()
    finally:
        conn.close()
    return len(events)


def _event_values(ev: dict[str, Any], source: str, url: str) -> tuple[Any, ...]:
    """统一手动补录与自动采集的写入字段。"""
    if not url.startswith("https://"):
        raise ValueError("催化剂必须附 HTTPS 原文")
    return (ev["event_date"], ev["title"], ev["category"], ev["importance"],
            ev.get("impact"), ev.get("ai_prompt"), source, url)


def sync_catalyst_source(source: str, url: str, events: list[dict[str, Any]],
                         start: date, end: date) -> tuple[int, int]:
    """原子更新已核验的来源；改期或撤回的未来排期归档。"""
    values = [_event_values(event, source, url) for event in events]
    keys = {(str(event["event_date"]), event["title"]) for event in events}
    ensure_catalyst_table()
    ensure_impact_storage()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, event_date, title FROM trade_calendar_catalyst "
                f"WHERE source=%s AND event_date BETWEEN %s AND %s AND {PUBLISHED_EVENT_FILTER} FOR UPDATE",
                (source, start, end),
            )
            retired = [(row["id"],) for row in rows_as_dicts(cur)
                       if (str(row["event_date"]), row["title"]) not in keys]
            if retired:
                cur.executemany("UPDATE trade_calendar_catalyst SET retired_at=NOW() WHERE id=%s", retired)
            if values:
                cur.executemany(_INSERT_SQL, values)
            days = (start + timedelta(days=index) for index in range((end - start).days + 1))
            save_schedule_days(cur, source, url, days, events, datetime.now(BEIJING))
        conn.commit()
        return len(values), len(retired)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_catalyst_events(days_ahead: int = 180, importance: Optional[int] = None,
                          category: str = "") -> list[dict[str, Any]]:
    """查询今天起未来 days_ahead 天催化剂事件，按重要性降序、日期升序

    Args:
        days_ahead: 未来天数（含今天）
        importance: 重要性过滤（1/2/3），None 不过滤
        category: 事件分类过滤，空串不过滤

    Returns:
        [{event_date, title, category, importance, impact, ai_prompt}]
    """
    sql = ("SELECT event_date, title, category, importance, impact, ai_prompt, source, source_url, fetched_at AS verified_at "
           "FROM trade_calendar_catalyst "
           "WHERE event_date BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL %s DAY) "
           f"AND {PUBLISHED_EVENT_FILTER}")
    params: list[Any] = [days_ahead]
    if importance is not None:
        sql += " AND importance=%s"
        params.append(importance)
    if category:
        sql += " AND category=%s"
        params.append(category)
    sql += " ORDER BY importance DESC, event_date ASC"
    ensure_catalyst_table()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            # event_date 转字符串：MySQL DATE 原生返回 date 对象，AI 对话 json.dumps 无法序列化
            return [{**r, "event_date": str(r["event_date"]), "verified_at": str(r["verified_at"]) if r.get("verified_at") else None}
                    for r in rows_as_dicts(cur)]
    finally:
        conn.close()
