"""
财务数据迁移：SQLite stock_financial → MySQL trade_stock_financial

1. 确保 MySQL 表含合并字段（report_type/bps/ocfps/fetched_at，缺失则 ALTER ADD）
2. SQLite stock_financial 全部记录按 (stock_code, report_date) 幂等写入 MySQL
   （data_source='sqlite'；ON DUPLICATE 只更新 SQLite 有的列，不覆盖
     qmt_collect 等源写入的 roa/net_margin/current_ratio 等字段）

用法:
    .venv/Scripts/python.exe demo/migrate_financial_to_mysql.py
"""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "qmt_collect"))
from db_config import DB_CONFIG, execute_query, get_connection  # noqa: E402

_SQLITE_DB = Path.home() / ".qtrader" / "users" / "default" / "live" / "data" / "local.db"

# MySQL 表新增列（合并 SQLite stock_financial 独有字段）
_NEW_COLUMNS = [
    ("report_type", "ALTER TABLE trade_stock_financial ADD COLUMN report_type VARCHAR(10) COMMENT 'Q1/Q2/Q3/Q4' AFTER report_date"),
    ("bps", "ALTER TABLE trade_stock_financial ADD COLUMN bps DECIMAL(10,4) COMMENT '每股净资产' AFTER total_equity"),
    ("ocfps", "ALTER TABLE trade_stock_financial ADD COLUMN ocfps DECIMAL(10,4) COMMENT '每股经营性现金流' AFTER bps"),
    ("fetched_at", "ALTER TABLE trade_stock_financial ADD COLUMN fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP COMMENT '采集时间' AFTER data_source"),
]

_INSERT_SQL = """
    INSERT INTO trade_stock_financial
    (stock_code, report_date, report_type, revenue, net_profit, eps, roe,
     gross_margin, debt_ratio, bps, ocfps, data_source, fetched_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
    report_type=VALUES(report_type), revenue=VALUES(revenue), net_profit=VALUES(net_profit),
    eps=VALUES(eps), roe=VALUES(roe), gross_margin=VALUES(gross_margin),
    debt_ratio=VALUES(debt_ratio), bps=VALUES(bps), ocfps=VALUES(ocfps),
    data_source=VALUES(data_source), fetched_at=VALUES(fetched_at)
"""


def _ensure_columns() -> None:
    """MySQL 表缺列时 ALTER ADD（幂等）"""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='trade_stock_financial'",
        (DB_CONFIG["database"],),
    )
    existing = {r[0] for r in cur.fetchall()}
    for col, sql in _NEW_COLUMNS:
        if col not in existing:
            cur.execute(sql)
            print(f"  [结构] trade_stock_financial 新增列 {col}")
    conn.commit()
    cur.close()
    conn.close()


def _read_sqlite() -> list[dict]:
    """读取 SQLite stock_financial 全部记录"""
    if not _SQLITE_DB.exists():
        print(f"  SQLite 库不存在: {_SQLITE_DB}")
        return []
    conn = sqlite3.connect(str(_SQLITE_DB))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT stock_code, report_date, report_type, revenue, net_profit, roe, "
            "gross_margin, debt_ratio, eps, bps, ocfps, fetched_at FROM stock_financial"
        ).fetchall()
    except sqlite3.OperationalError as e:
        print(f"  SQLite stock_financial 表读取失败: {e}")
        return []
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _migrate(rows: list[dict]) -> int:
    """SQLite 记录幂等写入 MySQL"""
    if not rows:
        print("  SQLite 无数据，跳过")
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    cur = conn.cursor()
    n = 0
    for r in rows:
        try:
            cur.execute(_INSERT_SQL, (
                r["stock_code"], r["report_date"], r.get("report_type"),
                r.get("revenue"), r.get("net_profit"), r.get("eps"), r.get("roe"),
                r.get("gross_margin"), r.get("debt_ratio"), r.get("bps"), r.get("ocfps"),
                "sqlite", r.get("fetched_at") or now,
            ))
            n += 1
        except Exception as e:
            print(f"  写入失败 {r.get('stock_code')} {r.get('report_date')}: {e}")
    conn.commit()
    cur.close()
    conn.close()
    return n


def main() -> None:
    print("=" * 60)
    print("财务数据迁移: SQLite stock_financial -> MySQL trade_stock_financial")
    print("=" * 60)

    print("\n[1/2] 确保 MySQL 表结构含合并字段...")
    _ensure_columns()

    print("\n[2/2] 迁移 SQLite 数据...")
    rows = _read_sqlite()
    print(f"  SQLite 读取: {len(rows)} 条")
    n = _migrate(rows)
    print(f"  迁移写入/更新: {n} 条")

    summary = execute_query(
        "SELECT COUNT(DISTINCT stock_code) AS stock_cnt, COUNT(*) AS row_cnt "
        "FROM trade_stock_financial"
    )
    if summary:
        r = summary[0]
        print(f"\nMySQL trade_stock_financial 现有: {r['stock_cnt']} 只, {r['row_cnt']} 条")
    print("=" * 60)


if __name__ == "__main__":
    main()
