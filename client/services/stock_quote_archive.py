"""留存各股票每个交易日实际收到的最后一笔有效 QMT 行情。"""
from __future__ import annotations

import json
from datetime import date, datetime
from math import isfinite
from typing import Any

from client.services.db_pool import execute_query, get_conn, transaction
from client.services.market_quote_time import BEIJING, quote_context, quote_timestamp
from client.services.trading_calendar import get_calendar
from client.services.tdx_file_parser import is_a_share

CREATE_QUOTE_ARCHIVE = """CREATE TABLE IF NOT EXISTS stock_daily_quote_snapshot (
    stock_code VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    as_of DATETIME(6) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    quote_json JSON NOT NULL,
    PRIMARY KEY (stock_code, trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='逐股逐日最后收到的有效 QMT 快照'"""


def save_quotes(quotes: dict[str, dict], observed: datetime) -> None:
    """同日只接受源时间更晚的观测。批量与单只读数共享原子更新规则。"""
    if not quotes:
        return
    calendar = get_calendar()
    context = quote_context(observed, calendar)
    valid_days: dict[date, bool] = {}
    records = []
    for code, row in sorted(quotes.items()):
        digits, _, market = code.lower().partition(".")
        stamp = quote_timestamp(row.get("as_of"))
        price = row.get("last_price")
        if (not is_a_share(digits, market) or row.get("code") != code or row.get("source") != "qmt_shared"
                or not stamp or stamp > observed or type(price) not in (int, float) or not isfinite(price) or price <= 0):
            continue
        day = stamp.date()
        if day not in valid_days:
            valid_days[day] = not calendar.is_degraded(day) and calendar.is_trading_day(day)
        if not valid_days[day] or row.get("trade_date") not in (None, str(day)):
            continue
        payload = {**row, **context, "trade_date": str(day)}
        records.append((code, stamp.date(), stamp.replace(tzinfo=None), observed.astimezone(BEIJING).replace(tzinfo=None),
                        json.dumps(payload, ensure_ascii=False, allow_nan=False)))
    if not records:
        return
    with transaction(get_conn()) as cursor:
        cursor.executemany(
            "INSERT INTO stock_daily_quote_snapshot(stock_code,trade_date,as_of,captured_at,quote_json) "
            "VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
            "quote_json=IF(VALUES(as_of)>as_of,VALUES(quote_json),quote_json),"
            "captured_at=IF(VALUES(as_of)>as_of,VALUES(captured_at),captured_at),as_of=GREATEST(as_of,VALUES(as_of))",
            records)


def save_market_ticks(ticks: dict[str, dict[str, Any]], observed: datetime) -> None:
    """复用定时全市场轮动采样已取得的原始 tick，不再请求行情。"""
    from client.services.qmt_utils import _build_quote_from_tick

    quotes = {}
    for code, tick in ticks.items():
        digits, _, market = code.lower().partition(".")
        if isinstance(tick, dict) and is_a_share(digits, market):
            quote = _build_quote_from_tick(code, tick, tick.get("name") or "")
            if quote:
                quotes[code] = {**quote, "source": "qmt_shared"}
    save_quotes(quotes, observed)


def archived_quotes(codes: list[str], day: date, cutoff: datetime) -> dict[str, dict]:
    """只读取所问日期及源时点以前的留存行情，缺少早于末笔的记录时返回空。"""
    if not codes:
        return {}
    slots = ",".join("%s" for _ in codes)
    rows = execute_query(f"SELECT stock_code,quote_json FROM stock_daily_quote_snapshot WHERE stock_code IN ({slots}) "
                         "AND trade_date=%s AND as_of<=%s", (*codes, day, cutoff.astimezone(BEIJING).replace(tzinfo=None)))
    return {row["stock_code"]: {**json.loads(row["quote_json"]), "status": "archived_snapshot"} for row in rows}
