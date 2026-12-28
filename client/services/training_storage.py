"""MySQL 训练成绩存储 — training_records 表的读写封装

保存 AI 训练营每局成绩（日K/分时回放），含收益率、买卖点 JSON、起止日期。
查询支持按模式过滤、按时间倒序分页。

表结构（首次调用时自动建表）：
    id INT AUTO_INCREMENT PRIMARY KEY
    mode VARCHAR(20)          -- daily / intraday
    stock_code VARCHAR(20)
    stock_name VARCHAR(50)
    start_date VARCHAR(10)    -- 回放起始日期 YYYY-MM-DD
    end_date VARCHAR(10)      -- 回放结束日期
    initial_capital DECIMAL(14,2)
    final_assets DECIMAL(14,2)
    return_pct DECIMAL(8,2)
    trade_count INT
    buy_points TEXT           -- 买卖点 JSON [{side, price, qty, day, fee}]
    created_at DATETIME
"""
from __future__ import annotations

import json
import sys
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import get_connection, execute_query  # noqa: E402

logger = logging.getLogger(__name__)

_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS training_records (
        id INT AUTO_INCREMENT PRIMARY KEY,
        mode VARCHAR(20) NOT NULL,
        stock_code VARCHAR(20) NOT NULL,
        stock_name VARCHAR(50) NOT NULL DEFAULT '',
        start_date VARCHAR(10) NOT NULL DEFAULT '',
        end_date VARCHAR(10) NOT NULL DEFAULT '',
        initial_capital DECIMAL(14,2) NOT NULL DEFAULT 100000,
        final_assets DECIMAL(14,2) NOT NULL DEFAULT 0,
        return_pct DECIMAL(8,2) NOT NULL DEFAULT 0,
        trade_count INT NOT NULL DEFAULT 0,
        buy_points TEXT,
        created_at DATETIME NOT NULL,
        KEY idx_mode_created (mode, created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_table_ready = False


def _ensure_table() -> None:
    """惰性建表（进程内只执行一次）。"""
    global _table_ready
    if _table_ready:
        return
    db = get_connection()
    cur = db.cursor()
    cur.execute(_CREATE_SQL)
    db.commit()
    cur.close()
    db.close()
    _table_ready = True


def save_training_record(record: dict[str, Any]) -> int:
    """保存一局训练成绩，返回自增 id。

    Args:
        record: {mode, stock_code, stock_name, start_date, end_date,
                 initial_capital, final_assets, return_pct, trade_count, buy_points}

    Returns:
        int: 新记录的自增 id

    Raises:
        ValueError: 缺少必填字段 mode/stock_code 时
    """
    mode = record.get("mode", "")
    code = record.get("stock_code", "")
    if not mode or not code:
        raise ValueError("成绩保存缺少必填字段 mode/stock_code")
    _ensure_table()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db = get_connection()
    cur = db.cursor()
    try:
        cur.execute(
            """
            INSERT INTO training_records
            (mode, stock_code, stock_name, start_date, end_date, initial_capital,
             final_assets, return_pct, trade_count, buy_points, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                mode, code, record.get("stock_name", ""),
                record.get("start_date", ""), record.get("end_date", ""),
                record.get("initial_capital", 100000.0),
                record.get("final_assets", 0.0), record.get("return_pct", 0.0),
                record.get("trade_count", 0),
                json.dumps(record.get("buy_points", []), ensure_ascii=False),
                now,
            ),
        )
        rid = cur.lastrowid
        db.commit()
        return rid
    finally:
        cur.close()
        db.close()


def query_training_records(mode: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
    """查询历史成绩（按时间倒序），buy_points 反序列化为列表。

    Args:
        mode: 按模式过滤 daily / intraday；None 查全部
        limit: 最大返回条数（默认 50）

    Returns:
        list[dict]: 成绩记录（含反序列化后的 buy_points）
    """
    _ensure_table()
    sql = "SELECT * FROM training_records"
    params: list[Any] = []
    if mode:
        sql += " WHERE mode = %s"
        params.append(mode)
    sql += " ORDER BY created_at DESC, id DESC LIMIT %s"
    params.append(int(limit))
    rows = execute_query(sql, tuple(params))
    out: list[dict[str, Any]] = []
    for r in rows:
        points = r.get("buy_points")
        try:
            r["buy_points"] = json.loads(points) if points else []
        except (TypeError, ValueError):
            r["buy_points"] = []
        # DECIMAL/DATETIME 统一转为 JSON 友好的 float / 字符串
        for key in ("initial_capital", "final_assets", "return_pct"):
            if r.get(key) is not None:
                r[key] = float(r[key])
        created = r.get("created_at")
        if isinstance(created, datetime):
            r["created_at"] = created.strftime("%Y-%m-%d %H:%M:%S")
        out.append(r)
    return out
