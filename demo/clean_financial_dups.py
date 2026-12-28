"""
清理 trade_stock_financial 非标准报告期垃圾行（去重幂等）

真实财务报告期只出现在标准季度末：03-31 / 06-30 / 09-30 / 12-31。
qmt_collect 内嵌脚本曾把逐日快照当报告期写入（如 600519 的 6-18~7-31 每天一行、
数值相同的重复），本脚本删除所有非标准季度末行。

幂等可重跑：第二次运行删除 0 行。

用法:
    .venv/Scripts/python.exe demo/clean_financial_dups.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "qmt_collect"))
from db_config import execute_query, get_connection  # noqa: E402

# 标准报告期：03-31 / 06-30 / 09-30 / 12-31
_STD_WHERE = (
    "(MONTH(report_date)=3 AND DAY(report_date)=31) OR "
    "(MONTH(report_date)=6 AND DAY(report_date)=30) OR "
    "(MONTH(report_date)=9 AND DAY(report_date)=30) OR "
    "(MONTH(report_date)=12 AND DAY(report_date)=31)"
)


def main() -> None:
    print("=" * 60)
    print("清理 trade_stock_financial 非标准报告期垃圾行")
    print("=" * 60)

    before = execute_query("SELECT COUNT(*) n FROM trade_stock_financial")[0]["n"]
    print(f"清理前总行数: {before}")

    # 预览将删除
    to_del = execute_query(f"SELECT COUNT(*) n FROM trade_stock_financial WHERE NOT ({_STD_WHERE})")[0]["n"]
    print(f"非标准报告期行(将删除): {to_del}")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(f"DELETE FROM trade_stock_financial WHERE NOT ({_STD_WHERE})")
    deleted = cur.rowcount
    conn.commit()
    cur.close()
    conn.close()
    print(f"已删除: {deleted} 行")

    after = execute_query("SELECT COUNT(*) n FROM trade_stock_financial")[0]["n"]
    stocks = execute_query("SELECT COUNT(DISTINCT stock_code) n FROM trade_stock_financial")[0]["n"]
    print(f"清理后总行数: {after}（{stocks} 只股票）")
    print("=" * 60)


if __name__ == "__main__":
    main()
