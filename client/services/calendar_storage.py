"""财经日历数据 MySQL 存储 — trade_calendar_event 读写封装

提供百度财经日历事件的幂等入库与查询：
  - save_calendar_events: 批量幂等写入（同 event_date+title 更新，COALESCE 更新语义）
  - query_calendar_events: 查询今天起未来 N 天事件，支持国家/重要性/分类过滤

字段约定（见 14-财经日历数据采集SPEC.md）：
  - 百度采集 source 存 'baidu_economic'
  - category 为 11 类（interest_rate/inflation/employment/pmi/gdp/trade/
    monetary/housing/retail/industry/other）
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import get_connection, rows_as_dicts  # noqa: E402

SOURCE = "baidu_economic"

# 表结构见 Mysql/QTrader.sql（与生产一致，惰性 ensure 保证测试库/缺表场景可建）
_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS trade_calendar_event (
        id INT AUTO_INCREMENT PRIMARY KEY,
        event_date DATE NOT NULL,
        event_time VARCHAR(10),
        country VARCHAR(10) NOT NULL DEFAULT 'CN',
        category VARCHAR(30) NOT NULL,
        title VARCHAR(200) NOT NULL,
        importance TINYINT DEFAULT 2,
        previous_value VARCHAR(50),
        forecast_value VARCHAR(50),
        actual_value VARCHAR(50),
        source VARCHAR(50),
        is_recurring TINYINT DEFAULT 0,
        recurrence_rule VARCHAR(100),
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY idx_calendar_date_title (event_date, title),
        KEY idx_calendar_date (event_date),
        KEY idx_calendar_country (country),
        KEY idx_calendar_category (category),
        KEY idx_calendar_importance (importance)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_table_ready = False


def _ensure_table() -> None:
    """惰性建表（进程内只执行一次）"""
    global _table_ready
    if _table_ready:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(_CREATE_SQL)
        conn.commit()
    finally:
        conn.close()
    _table_ready = True

_INSERT_SQL = """
    INSERT INTO trade_calendar_event
    (event_date, event_time, title, country, category,
     importance, forecast_value, actual_value, previous_value, source)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
    event_time     = COALESCE(VALUES(event_time), event_time),
    actual_value   = COALESCE(VALUES(actual_value), actual_value),
    forecast_value = COALESCE(VALUES(forecast_value), forecast_value),
    previous_value = COALESCE(VALUES(previous_value), previous_value),
    importance     = VALUES(importance),
    updated_at     = NOW()
"""


def save_calendar_events(events: list[dict[str, Any]]) -> int:
    """批量幂等写入财经日历事件，返回写入/更新条数

    events 每项字段: event_date, event_time, title, country, category,
    importance, forecast_value, actual_value, previous_value
    """
    if not events:
        return 0
    _ensure_table()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # RM7：批量写入用 executemany，避免逐行多次网络往返
            rows = [
                (
                    ev["event_date"],
                    ev.get("event_time"),
                    ev["title"],
                    ev.get("country") or "",
                    ev["category"],
                    int(ev.get("importance") or 1),
                    ev.get("forecast_value"),
                    ev.get("actual_value"),
                    ev.get("previous_value"),
                    SOURCE,
                )
                for ev in events
            ]
            cur.executemany(_INSERT_SQL, rows)
        conn.commit()
    finally:
        conn.close()
    return len(events)


def query_calendar_events(days_ahead: int = 30, country: str = "",
                          importance: Optional[int] = None,
                          category: str = "") -> list[dict[str, Any]]:
    """只读查询从今天到指定截止日的财经日历，按重要性降序、日期升序。

    Args:
        days_ahead: 截止日距今天的天数，0 表示仅今天
        country: 国家过滤（中国/美国/欧元区/日本/英国），空串不过滤
        importance: 重要性过滤（1/2/3），None 不过滤
        category: 事件分类过滤，空串不过滤

    Returns:
        [{event_date, event_time, title, country, category, importance,
          forecast_value, actual_value, previous_value}]
    """
    sql = ("SELECT event_date, event_time, title, country, category, importance, "
           "forecast_value, actual_value, previous_value, updated_at AS verified_at FROM trade_calendar_event "
           "WHERE event_date BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL %s DAY)")
    params: list[Any] = [days_ahead]
    if country:
        sql += " AND country=%s"
        params.append(country)
    if importance is not None:
        sql += " AND importance=%s"
        params.append(importance)
    if category:
        sql += " AND category=%s"
        params.append(category)
    sql += " ORDER BY importance DESC, event_date ASC"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            # event_date 转字符串：MySQL DATE 原生返回 date 对象，AI 对话 json.dumps 无法序列化
            return [{**r, "event_date": str(r["event_date"]), "verified_at": str(r["verified_at"]) if r.get("verified_at") else None}
                    for r in rows_as_dicts(cur)]
    finally:
        conn.close()
