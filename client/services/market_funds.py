"""读取东方财富资金流，并保存具有已核验人民币元口径的记录。"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any

from client.services.local_db import get_db
from client.services.market_quote_time import BEIJING, quote_timestamp
from client.services.market_read_budget import MarketReadError, public_response, public_source_excluded, read_public_capability, within_read_budget
from client.services.trading_calendar import get_calendar

_ORIGIN = "https://push2.eastmoney.com/api/qt/"
_SOURCE = "eastmoney"
_COLUMNS = ("main_cny", "small_cny", "medium_cny", "large_cny", "super_large_cny")
_CREATE = """CREATE TABLE IF NOT EXISTS trade_market_fund_flow (
    kind VARCHAR(16) NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    record_at DATETIME NOT NULL,
    source_at DATETIME NULL,
    source VARCHAR(24) NOT NULL,
    checked_at DATETIME NOT NULL,
    name VARCHAR(80) NULL,
    main_cny DECIMAL(22,2) NULL,
    small_cny DECIMAL(22,2) NULL,
    medium_cny DECIMAL(22,2) NULL,
    large_cny DECIMAL(22,2) NULL,
    super_large_cny DECIMAL(22,2) NULL,
    PRIMARY KEY (kind,symbol,record_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_SAVE = """INSERT INTO trade_market_fund_flow
(kind,symbol,record_at,source_at,source,checked_at,name,main_cny,small_cny,medium_cny,large_cny,super_large_cny)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
source_at=VALUES(source_at),checked_at=VALUES(checked_at),name=VALUES(name),
main_cny=VALUES(main_cny),small_cny=VALUES(small_cny),medium_cny=VALUES(medium_cny),
large_cny=VALUES(large_cny),super_large_cny=VALUES(super_large_cny)"""


def _number(value: Any) -> float | None:
    try:
        number = Decimal(str(value))
        if number.is_finite() and abs(number) < Decimal("1e16"):
            return float(number)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return None


def _refresh_time(value: Any, now: datetime) -> str | None:
    try:
        stamp = datetime.fromtimestamp(int(value), BEIJING)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if 2020 <= stamp.year and stamp <= now:
        return stamp.isoformat()
    return None


def parse_fund_minutes(data: dict[str, Any], code: str, now: datetime,
                       day: date | None = None) -> list[dict[str, Any]]:
    """按供应商分档字段读取当日累计净流入，缺失与零分别保留。"""
    symbol, market = code.split(".")
    if data.get("code") != symbol or data.get("market") != {"SH": 1, "SZ": 0}.get(market):
        return []
    day = day or now.date()
    records: dict[datetime, dict[str, Any]] = {}
    conflicts: set[datetime] = set()
    for line in data.get("klines") or []:
        if not isinstance(line, str):
            continue
        raw, *amounts = line.split(",")
        try:
            stamp = datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=BEIJING)
        except ValueError:
            continue
        if (stamp.date() != day or stamp > now or
                not (time(9, 30) <= stamp.time() <= time(11, 30) or time(13) <= stamp.time() <= time(15))):
            continue
        row = {"stock_code": code, "name": data.get("name"), "as_of": stamp.isoformat(),
               **{name: _number(value) for name, value in zip(_COLUMNS, amounts, strict=False)}}
        for name in _COLUMNS:
            row.setdefault(name, None)
        if stamp in records and records[stamp] != row:
            conflicts.add(stamp)
        records[stamp] = row
    return [records[key] for key in sorted(records) if key not in conflicts]


def parse_sector_funds(data: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """保留东方财富行业分类及主力净流入，网页刷新时间独立提供。"""
    raw = data.get("diff")
    if isinstance(raw, dict):
        raw = list(raw.values())
    values: dict[str, dict[str, Any]] = {}
    for row in raw or []:
        if not isinstance(row, dict):
            continue
        code, name = row.get("f12"), row.get("f14")
        if not isinstance(code, str) or not re.fullmatch(r"BK\d{4}", code) or not isinstance(name, str) or not name:
            continue
        values[code] = {"stock_code": code, "name": name, "as_of": None,
                        "source_updated_at": _refresh_time(row.get("f124"), now), "main_cny": _number(row.get("f62")),
                        "change_pct": _number(row.get("f3")), "net_share_pct": _number(row.get("f184"))}
    return list(values.values())


@lru_cache(maxsize=1)
def ensure_market_funds() -> None:
    """兼容已运行的本地 MySQL 库。"""
    get_db("live").execute_update(_CREATE)


def _persist(kind: str, rows: list[dict[str, Any]], now: datetime) -> None:
    if not rows:
        return
    ensure_market_funds()
    checked = now.replace(tzinfo=None)
    saved = []
    for row in rows:
        if all(row.get(name) is None for name in _COLUMNS):
            continue
        stamp = quote_timestamp(row.get("as_of") or row.get("source_updated_at"))
        source_at = stamp.replace(tzinfo=None) if stamp else None
        record_at = source_at or checked.replace(second=0, microsecond=0)
        saved.append((kind, row["stock_code"], record_at, source_at, _SOURCE, checked, row["name"],
                      *(row.get(name) for name in _COLUMNS)))
    if saved:
        get_db("live").execute_many(_SAVE, saved)


def _load(path: str, params: dict[str, str | int]) -> dict[str, Any]:
    def fetch() -> dict[str, Any]:
        response = public_response(_ORIGIN + path, 3.5, direct=True, params=params,
                                   headers={"Referer": "https://data.eastmoney.com/"})
        try:
            payload = response.json()
        except ValueError as exc:
            raise MarketReadError("source_invalid_payload") from exc
        if not isinstance(payload, dict) or payload.get("rc") not in (0, None):
            raise MarketReadError("source_invalid_payload")
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise MarketReadError("source_invalid_payload")
        return data
    capability = "stock_funds" if path.startswith("stock/") else "sector_funds"
    return read_public_capability(_SOURCE, capability, lambda: within_read_budget(fetch, 4.0))


def read_market_funds(code: str | None = None) -> dict[str, Any]:
    """提供个股分钟曲线的原始数据和东方财富行业排行。"""
    now = datetime.now(BEIJING)
    calendar = get_calendar()
    day = now.date()
    if not calendar.is_degraded(day) and not calendar.is_trading_day(day):
        day = calendar.previous_trading_day(day) or day
    result = {"source": _SOURCE, "unit": "CNY", "checked_at": now.isoformat(),
              "trade_date": day.isoformat() if code else None, "status": "missing",
              "classification": None if code else "东方财富行业板块",
              "items": [], "covered_from": None, "covered_to": None}
    capability = "stock_funds" if code else "sector_funds"
    if public_source_excluded(_SOURCE, capability):
        return {**result, "status": "source_unavailable", "reason": "source_excluded"}
    try:
        if code:
            valid = re.fullmatch(r"(\d{6})\.(SH|SZ)", code)
            if not valid:
                return {**result, "reason": "symbol_unsupported"}
            symbol, venue = valid.groups()
            raw = _load("stock/fflow/kline/get", {
                "secid": f"{1 if venue == 'SH' else 0}.{symbol}", "klt": 1, "lmt": 241,
                "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f53,f54,f55,f56",
            })
            checked = datetime.now(BEIJING)
            items = parse_fund_minutes(raw, code, checked, day)
        else:
            raw = _load("clist/get", {
                "pn": 1, "pz": 20, "po": 1, "np": 1, "fltt": 2, "fid": "f62", "fs": "m:90 s:4",
                "fields": "f12,f14,f3,f62,f184,f124",
            })
            checked = datetime.now(BEIJING)
            items = parse_sector_funds(raw, checked)
    except MarketReadError as exc:
        return {**result, "status": "source_unavailable", "reason": exc.reason}
    _persist("stock_minute" if code else "industry", items, checked)
    times = sorted(item["as_of"] for item in items if item["as_of"])
    main_count = sum(item["main_cny"] is not None for item in items)
    return {**result, "checked_at": checked.isoformat(), "items": items,
            "status": "available" if items and main_count == len(items) else "partial" if main_count else "missing",
            "reason": None if main_count else "fund_flow_fields_missing",
            "covered_from": times[0] if times else None, "covered_to": times[-1] if times else None}
