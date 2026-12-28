# -*- coding: utf-8 -*-
"""
一次性迁移脚本：SQLite news 表 → MySQL trade_stock_news

映射关系：
  SQLite news                          →  MySQL trade_stock_news
  stock_code                           →  stock_code
  title                                →  title
  source                               →  source
  url                                  →  source_url（去重唯一键）
  summary                              →  summary
  sentiment (bullish/bearish/neutral)  →  sentiment (positive/negative/neutral)
  sentiment_reason                     →  sentiment_reason
  related_stocks                       →  related_stocks
  related_sectors                      →  related_sectors
  publish_time                         →  published_at（健壮解析，失败置 NULL）
  created_at                           →  created_at
  analyzed_at                          →  analyzed_at

用法：.venv/Scripts/python.exe demo/migrate_news_to_mysql.py
"""
import os
import re
import sqlite3
from datetime import datetime, timedelta

import pymysql

SQLITE_DB = os.path.expanduser(r'~/.qtrader/users/default/live/data/local.db')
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
    """解析东财时间字符串为 datetime；解析失败返回 None"""
    if not raw:
        return None
    text = str(raw).strip()
    m = _PAT_DT.match(text)
    if m:
        y, mo, d, h, mi, s = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5), m.group(6)
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0))
    if text.startswith('今天'):
        m = _PAT_MD.search(text)
        if m:
            h, mi = int(m.group(3)), int(m.group(4))
            return datetime.now().replace(hour=h, minute=mi, second=0, microsecond=0)
    if text.startswith('昨天'):
        m = _PAT_MD.search(text)
        if m:
            h, mi = int(m.group(3)), int(m.group(4))
            return (datetime.now() - timedelta(days=1)).replace(hour=h, minute=mi, second=0, microsecond=0)
    m = _PAT_MD.match(text)
    if m:
        y = datetime.now().year
        return datetime(y, int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    return None


def main():
    if not os.path.exists(SQLITE_DB):
        print('SQLite 数据库不存在:', SQLITE_DB)
        return
    sqlite = sqlite3.connect(SQLITE_DB)
    sqlite.row_factory = sqlite3.Row
    rows = sqlite.execute("SELECT * FROM news").fetchall()
    sqlite.close()
    print('读取 SQLite news: %d 行' % len(rows))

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
    print('迁移完成: 写入 %d, 跳过重复 %d, 表总计 %d 行' % (saved, skipped, total))


if __name__ == '__main__':
    main()
