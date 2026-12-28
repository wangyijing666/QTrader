# -*- coding: utf-8 -*-
"""
一次性恢复脚本：从 SQLite 备份 local.db.news_bak 恢复 trade_stock_news

用途：MySQL trade_stock_news 数据意外丢失时，从删表前的 SQLite 备份重新迁移。
映射与 demo/migrate_news_to_mysql.py 一致，INSERT ... ON DUPLICATE 幂等，不覆盖现有数据。

用法：.venv/Scripts/python.exe demo/restore_news_from_bak.py
"""
import os
import re
import sqlite3
from datetime import datetime, timedelta

import pymysql

SQLITE_BAK = os.path.expanduser(r'~/.qtrader/users/default/live/data/local.db.news_bak')
# 六轮 P0-6：去明文口令，改为必填环境变量（缺失即 KeyError 快速失败）
MYSQL_CFG = dict(host=os.environ.get('QTRADER_SQL_HOST', '127.0.0.1'),
                 user=os.environ.get('QTRADER_SQL_USERNAME', 'root'),
                 password=os.environ['QTRADER_SQL_PASSWORD'],
                 database=os.environ.get('QTRADER_SQL_DB', 'QTrader'),
                 port=int(os.environ.get('QTRADER_SQL_PORT', '3306')),
                 charset='utf8mb4')
SENTIMENT_MAP = {'bullish': 'positive', 'bearish': 'negative', 'neutral': 'neutral'}

_PAT_DT = re.compile(r'^\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?')
_PAT_MD = re.compile(r'^\s*(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})')


def _parse_dt(raw):
    if not raw:
        return None
    text = str(raw).strip()
    m = _PAT_DT.match(text)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
    if text.startswith('今天'):
        m = _PAT_MD.search(text)
        if m:
            return datetime.now().replace(hour=int(m.group(3)), minute=int(m.group(4)), second=0, microsecond=0)
    if text.startswith('昨天'):
        m = _PAT_MD.search(text)
        if m:
            return (datetime.now() - timedelta(days=1)).replace(hour=int(m.group(3)), minute=int(m.group(4)), second=0, microsecond=0)
    m = _PAT_MD.match(text)
    if m:
        return datetime(datetime.now().year, int(m.group(1)), int(m.group(2)),
                        int(m.group(3)), int(m.group(4)))
    return None


def main():
    if not os.path.exists(SQLITE_BAK):
        print('备份不存在:', SQLITE_BAK)
        return
    sqlite = sqlite3.connect(SQLITE_BAK)
    sqlite.row_factory = sqlite3.Row
    rows = sqlite.execute("SELECT * FROM news").fetchall()
    sqlite.close()
    print('读取备份 news: %d 行' % len(rows))

    conn = pymysql.connect(**MYSQL_CFG)
    cur = conn.cursor()
    insert_sql = """
        INSERT INTO trade_stock_news
        (stock_code, news_type, title, source, source_url, summary,
         sentiment, sentiment_reason, related_stocks, related_sectors,
         published_at, created_at, analyzed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE stock_code=VALUES(stock_code)
    """
    saved = skipped = 0
    for r in rows:
        sent = SENTIMENT_MAP.get(r['sentiment'])
        vals = (
            r['stock_code'] or '',
            'news',
            r['title'],
            r['source'],
            r['url'] or None,
            r['summary'],
            sent,
            r['sentiment_reason'],
            r['related_stocks'] or '[]',
            r['related_sectors'] or '[]',
            _parse_dt(r['publish_time']),
            r['created_at'] or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            _parse_dt(r['analyzed_at']),
        )
        try:
            cur.execute(insert_sql, vals)
            saved += 1
        except pymysql.err.IntegrityError:
            skipped += 1
    conn.commit()
    cur.execute("SELECT COUNT(*) FROM trade_stock_news")
    total = cur.fetchone()[0]
    conn.close()
    print('恢复完成: 写入 %d, 跳过重复 %d, 表总计 %d 行' % (saved, skipped, total))


if __name__ == '__main__':
    main()
