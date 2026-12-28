# -*- coding: utf-8 -*-
"""
一次性回填脚本：trade_stock_news 补齐 stock_name + 清理中文 stock_code

用途：新增 stock_name 列后，用全市场名称映射回填所有行的股票名称；
并将历史遗留的非标准 stock_code（中文名称，如"茅台"）转为标准代码。

用法：.venv/Scripts/python.exe demo/backfill_stock_name.py
"""
import re
import sys

sys.path.insert(0, '.')

from client.services.news_service import get_stock_name_map, resolve_stock_code
from client.services.news_storage import get_connection

_CODE_RE = re.compile(r'^\d{6}\.[A-Z]{2}$')


def main():
    mapping = get_stock_name_map()
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, stock_code FROM trade_stock_news")
    rows = cur.fetchall()
    print('总行数:', len(rows))

    fixed = updated = 0
    for rid, code in rows:
        code = code or ''
        # 1) 清理非标准 stock_code（中文名称 → 标准代码）
        if not _CODE_RE.match(code):
            try:
                code = resolve_stock_code(code)
            except Exception:
                continue
            cur.execute("UPDATE trade_stock_news SET stock_code=%s WHERE id=%s", (code, rid))
            fixed += 1
        # 2) 回填 stock_name
        name = mapping.get(code, '')
        if name:
            cur.execute("UPDATE trade_stock_news SET stock_name=%s WHERE id=%s", (name, rid))
            updated += 1

    conn.commit()
    print('清理中文代码 %d 行，回填名称 %d 行' % (fixed, updated))
    conn.close()


if __name__ == '__main__':
    main()
