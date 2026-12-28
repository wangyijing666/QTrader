"""SQLite local.db → MySQL 存量数据迁移（2026-08-05）

将旧 SQLite local.db（~/.qtrader/users/default/live/data/local.db）中
7 张业务表（pending_orders / plan_reviews / archivist_actions /
market_sentiment_history / macro_indicators / strategy_signals_cache /
order_proposals）的存量数据迁移到 MySQL QTrader 库。

用法: .venv/Scripts/python.exe demo/migrate_localdb_to_mysql.py
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "qmt_collect"))
from db_config import get_connection  # noqa: E402

DB_PATH = Path.home() / ".qtrader" / "users" / "default" / "live" / "data" / "local.db"

TABLES = [
    "pending_orders",
    "plan_reviews",
    "archivist_actions",
    "market_sentiment_history",
    "macro_indicators",
    "strategy_signals_cache",
    "order_proposals",
]


def main() -> None:
    """迁移全部业务表，返回迁移行数"""
    if not DB_PATH.exists():
        print(f"旧 SQLite 库不存在: {DB_PATH}，无数据可迁移")
        return

    src = sqlite3.connect(str(DB_PATH))
    src.row_factory = sqlite3.Row
    dst = get_connection()
    total = 0
    try:
        with dst.cursor() as cur:
            for table in TABLES:
                exists = src.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    print(f"  - 跳过 {table}（旧库无此表）")
                    continue
                rows = src.execute(f"SELECT * FROM `{table}`").fetchall()
                if not rows:
                    print(f"  - {table}: 0 行")
                    continue
                cols = list(rows[0].keys())
                col_list = ", ".join(f"`{c}`" for c in cols)
                placeholders = ", ".join(["%s"] * len(cols))
                insert_sql = f"INSERT IGNORE INTO `{table}` ({col_list}) VALUES ({placeholders})"
                data = [tuple(r[c] for c in cols) for r in rows]
                for i in range(0, len(data), 500):  # 分批 500 条
                    cur.executemany(insert_sql, data[i:i + 500])
                dst.commit()
                total += len(rows)
                print(f"  - {table}: {len(rows)} 行")
    finally:
        src.close()
        dst.close()
    print(f"迁移完成，共 {total} 行。")


if __name__ == "__main__":
    main()
