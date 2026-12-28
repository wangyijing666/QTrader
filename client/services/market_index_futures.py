"""以新浪明确 IF 合约和沪深 300 指数的同分钟有效快照计算基差。"""
from __future__ import annotations

import re
from datetime import datetime, time
from functools import lru_cache
from typing import Any

from client.services.data_source import DataSource, DataSourceManager
from client.services.local_db import get_db
from client.services.market_quote_time import BEIJING, quote_context, quote_is_live, quote_timestamp
from client.services.market_read_budget import MarketReadError, public_response, read_public_capability, within_read_budget
from client.services.plan_conditions import positive_decimal
from client.services.qmt_utils import _tick_datetime
from client.services.readonly_quotes import quote_reader
from client.services.trading_calendar import get_calendar

IF_PATTERN = re.compile(r"IF\d{2}(0[1-9]|1[0-2])")
_SPOT_CODE = "000300.SH"
_CREATE = """CREATE TABLE IF NOT EXISTS trade_market_index_minute_quote (
    stock_code VARCHAR(24) NOT NULL,
    minute_at DATETIME NOT NULL,
    source_at DATETIME(3) NOT NULL,
    checked_at DATETIME(3) NOT NULL,
    source VARCHAR(24) NOT NULL,
    price DECIMAL(18,6) NOT NULL,
    PRIMARY KEY (stock_code,minute_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_SAVE = """INSERT INTO trade_market_index_minute_quote (stock_code,minute_at,source_at,checked_at,source,price)
VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
price=IF(VALUES(source_at) >= source_at, VALUES(price), price),
source=IF(VALUES(source_at) >= source_at, VALUES(source), source),
checked_at=IF(VALUES(source_at) >= source_at, VALUES(checked_at), checked_at),
source_at=GREATEST(source_at,VALUES(source_at))"""


def _market_stamp(stamp: datetime | None, now: datetime) -> bool:
    return stamp is not None and stamp <= now and (
        time(9, 30) <= stamp.time() <= time(11, 30, 59, 999999)
        or time(13) <= stamp.time() <= time(15, 0, 59, 999999)
    )


def parse_index_future(body: str, contract: str, now: datetime) -> dict[str, Any] | None:
    """读取指定中金所合约行的最新价和源行情时点。"""
    if not IF_PATTERN.fullmatch(contract):
        return None
    match = re.search(r'\bhq_str_nf_' + contract + r'="([^"]*)";', body)
    if not match:
        return None
    values = match.group(1).split(",")
    if len(values) < 38:
        return None
    price = positive_decimal(values[3])
    stamp = quote_timestamp(values[36] + "T" + values[37] + "+08:00")
    if price is None or price >= 1e9 or not _market_stamp(stamp, now):
        return None
    return {"contract": contract, "stock_code": contract, "price": float(price),
            "source": "sina", "as_of": stamp.isoformat(), "trade_date": stamp.date().isoformat()}


def calculate_basis(future: dict[str, Any], spot: dict[str, Any]) -> float | None:
    """源时间在同交易日同自然分钟时计算期现差值。"""
    if not IF_PATTERN.fullmatch(future.get("contract", "")) or spot.get("stock_code") != _SPOT_CODE:
        return None
    future_at, spot_at = quote_timestamp(future.get("as_of")), quote_timestamp(spot.get("as_of"))
    if future_at is None or spot_at is None:
        return None
    if future_at.replace(second=0, microsecond=0) != spot_at.replace(second=0, microsecond=0):
        return None
    future_price, spot_price = positive_decimal(future.get("price")), positive_decimal(spot.get("price"))
    if future_price is None or spot_price is None:
        return None
    return float(future_price - spot_price)


@lru_cache(maxsize=1)
def ensure_index_minute_store() -> None:
    """创建已核验指数源快照表。"""
    get_db("live").execute_update(_CREATE)


def _store_spot(quote: dict[str, Any], stamp: datetime, now: datetime) -> None:
    ensure_index_minute_store()
    db_time = stamp.replace(tzinfo=None)
    get_db("live").execute_update(_SAVE, (
        _SPOT_CODE, db_time.replace(second=0, microsecond=0), db_time, now.replace(tzinfo=None),
        quote["source"], quote["price"],
    ))


def _matching_spot(stamp: datetime) -> dict[str, Any] | None:
    ensure_index_minute_store()
    rows = get_db("live").execute(
        "SELECT source,price,source_at,checked_at FROM trade_market_index_minute_quote WHERE stock_code=%s AND minute_at=%s",
        (_SPOT_CODE, stamp.replace(second=0, microsecond=0, tzinfo=None)),
    )
    if not rows:
        return None
    row = rows[0]
    return {"stock_code": _SPOT_CODE, "price": float(row["price"]), "source": row["source"],
            "as_of": row["source_at"].replace(tzinfo=BEIJING).isoformat(),
            "checked_at": row["checked_at"].replace(tzinfo=BEIJING).isoformat()}


def collect_index_spot() -> None:
    """盘中每分钟保存可核验指数点位，供延迟发布的期货快照对齐。"""
    now = datetime.now(BEIJING)
    if quote_context(now, get_calendar())["market_open"] is not True:
        return
    source = DataSourceManager().get_active()
    if getattr(source, "quote_enabled", False) is not True or not source.check_connection():
        return
    tick = source.get_market_ticks([_SPOT_CODE]).get(_SPOT_CODE) or {}
    checked = datetime.now(BEIJING)
    stamp, price = _tick_datetime(tick), positive_decimal(tick.get("lastPrice"))
    if stamp is not None and price is not None and price < 1e9 and quote_is_live(stamp, checked):
        _store_spot({"source": "qmt_shared", "price": price}, stamp, checked)


def read_index_basis(source: DataSource, contract: str) -> dict[str, Any]:
    """查询显式合约，返回两侧行情与可核验的基差。"""
    now = datetime.now(BEIJING)
    result = {"contract": contract, "spot_code": _SPOT_CODE, "unit": "points",
              "checked_at": now.isoformat(), "future": None, "spot": None,
              "basis": None, "status": "missing"}
    try:
        response = read_public_capability("sina", "index_futures", lambda: within_read_budget(
            lambda: public_response("https://hq.sinajs.cn/list=nf_" + contract, 3, upstream="sina",
                                    headers={"Referer": "https://finance.sina.com.cn/"}), 3.5,
        ))
    except MarketReadError as exc:
        return {**result, "reason": exc.reason}
    now = datetime.now(BEIJING)
    future = parse_index_future(response.content.decode("gb18030", errors="replace"), contract, now)
    result.update(future=future, checked_at=now.isoformat())
    if future is None:
        return {**result, "reason": "contract_quote_unavailable"}

    calendar = get_calendar()
    stamp = datetime.fromisoformat(future["as_of"])
    if calendar.is_degraded(stamp.date()) or not calendar.is_trading_day(stamp.date()):
        return {**result, "reason": "calendar_unavailable"}
    latest = calendar.previous_trading_day(now.date(), include_today=True)
    if latest != stamp.date():
        return {**result, "reason": "futures_trade_date_mismatch"}

    read = quote_reader.read(source, [_SPOT_CODE]).get("data", {}).get(_SPOT_CODE) or {}
    spot_at = quote_timestamp(read.get("as_of"))
    price = positive_decimal(read.get("last_price"))
    spot = None
    if price is not None and read.get("source") in {"qmt_shared", "sina", "tencent"} and _market_stamp(spot_at, datetime.now(BEIJING)):
        spot = {"stock_code": _SPOT_CODE, "price": float(price), "source": read["source"],
                "as_of": spot_at.isoformat(), "checked_at": read.get("checked_at")}
        if spot_at.date() == latest:
            _store_spot(spot, spot_at, datetime.now(BEIJING))
    aligned = _matching_spot(stamp)
    basis = calculate_basis(future, aligned) if aligned else None
    return {**result, "checked_at": datetime.now(BEIJING).isoformat(), "spot": aligned or spot, "basis": basis,
            "status": "available" if basis is not None else "missing",
            "reason": None if basis is not None else "spot_minute_mismatch"}
