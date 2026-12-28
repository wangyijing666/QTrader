"""按证券和交易日合并本地前复权证据，保留每个字段实际可用的时点。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import takewhile
from math import isfinite
from pathlib import Path
from typing import Any

from pymysql import MySQLError

from client.services import db_pool, report_evidence
from client.services.factor_research_inputs import _day_range
from client.services.report_dates import BEIJING


@dataclass
class _Observation:
    """一次可定位的日线读数。四价共享同一复权口径，量额保留源单位。"""

    values: list[float | int | None]
    seen: datetime
    ref: str
    anchor: date | None = None
    hands: int | None = None
    versioned: bool = True

    def evidence(self, day: date) -> dict[str, Any]:
        """区分实际入库版本和本次才核实的现存行。"""
        return {"evidence_ref": f"{self.ref}#{day}",
                "data_version": self.seen.isoformat() if self.versioned else None,
                **({} if self.versioned else {"checked_at": self.seen.isoformat()})}


def _prices(values: list[Any], close: float) -> list[float | None]:
    """只接收彼此吻合的一组开高低收，独立收盘凭据仍可交付。"""
    if len(values) == 4 and all(v is not None and isfinite(v) for v in values):
        o, h, low, c = map(float, values)
        if c == close and 0 < low <= min(o, c) <= max(o, c) <= h:
            return [o, h, low, c]
    return [None, None, None, close]


def _raw_quantities(path: Path, start: date, end: date, cutoff: datetime) -> tuple[dict[str, list[float | int]], datetime | None]:
    """只从截止时已经落盘且读取期间稳定的文件核实精确股数。"""
    try:
        before = path.stat()
        stamp = datetime.fromtimestamp(before.st_mtime, BEIJING)
        if stamp > cutoff:
            return {}, None
        _, _, bars = _day_range(path, int(start.strftime("%Y%m%d")), int(end.strftime("%Y%m%d")))
        after = path.stat()
        if (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size):
            return bars, stamp
    except (OSError, ValueError):
        # 日线库的前复权价及成交额有独立证据，文件不可核验只影响精确股数。
        pass
    return {}, None


def local_history(symbol: str, start: date, end: date, cutoff: datetime, path: Path, *, historical_cutoff: bool
                  ) -> tuple[str, dict[str, list[float | int | None]], dict[str, Any]]:
    """同日按可见版本核对四价和量额，每个日期最多交付一份股票日线。"""
    try:
        visibility = "available_at<=%s" if historical_cutoff else "(available_at<=%s OR available_at IS NULL)"
        stored = db_pool.execute_query(
            "SELECT trade_date,open_price,high_price,low_price,close_price,volume,amount,available_at "
            "FROM trade_stock_daily WHERE stock_code=%s AND data_source='tdx' AND trade_date BETWEEN %s AND %s "
            f"AND close_price>0 AND (volume>0 OR amount>0) AND {visibility}",
            (symbol, start, end, cutoff.astimezone(BEIJING).replace(tzinfo=None)))
        receipts = report_evidence.load_proofs(start - timedelta(days=1), end + timedelta(days=1),
                                              known_by=cutoff, codes=[symbol], include_bars=True)
    except MySQLError as exc:
        raise ValueError("读取本地前复权日线证据失败") from exc

    observations: dict[date, list[_Observation]] = defaultdict(list)
    for row in stored:
        day = row["trade_date"]
        version = row["available_at"]
        seen = version.replace(tzinfo=BEIJING) if version else cutoff
        prices = _prices([row[k] for k in ("open_price", "high_price", "low_price", "close_price")], float(row["close_price"]))
        amount = float(row["amount"]) if row["amount"] is not None and row["amount"] >= 0 else None
        observations[day].append(_Observation([*prices, None, amount], seen,
                                              f"trade_stock_daily/{symbol}/{seen.isoformat()}", hands=row["volume"],
                                              versioned=version is not None))
    for receipt in receipts.get(symbol, ()):
        if receipt.read_at > cutoff or (receipt.adjustment_date and receipt.adjustment_date > cutoff.date()):
            continue
        for day, close in receipt.closes.items():
            if not (start <= day <= end and close.is_finite() and close > 0):
                continue
            values = receipt.bars.get(day, [])
            if len(values) == 6 and values[3] is not None and Decimal(str(values[3])) == close:
                shares, amount = values[4:]
                shares = shares if type(shares) is int and shares > 0 else None
                amount = amount if isinstance(amount, (float, int)) and isfinite(amount) and amount >= 0 else None
                prices = _prices(values[:4], float(close))
            else:
                prices, shares, amount = [None, None, None, float(close)], None, None
            observations[day].append(_Observation([*prices, shares, amount], receipt.read_at,
                f"report_price_evidence/{symbol}/{receipt.read_at.isoformat()}", receipt.adjustment_date))

    raw, raw_seen = _raw_quantities(path, start, end, cutoff) if stored else ({}, None)
    bars, details = {}, {}
    for day, records in observations.items():
        # 遇到不同的收盘修订就停止向前取证，避免把修订前的其他价格接到新收盘上。
        records.sort(key=lambda r: (r.seen, r.anchor is not None, r.values[0] is not None), reverse=True)
        newest = records[0]
        matching = list(takewhile(lambda r: r.values[3] == newest.values[3], records))
        same_basis = list(takewhile(lambda r: not newest.anchor or not r.anchor or r.anchor == newest.anchor, matching))
        price = next((r for r in same_basis if r.values[0] is not None and (not newest.anchor or r.anchor == newest.anchor)), newest)
        if price.values[0] is not None and price.anchor is None:
            chosen = price.values[:4]
            same_prices = takewhile(lambda r: r.values[0] is None or r.values[:4] == chosen, same_basis)
            price = next((r for r in same_prices if r.anchor and r.values[:4] == chosen), price)
        key = str(day)
        bar = price.values.copy()
        facts = {**price.evidence(day), "adjustment_date": str(price.anchor) if price.anchor else None}
        quantities = {}
        amount_record = next((r for r in matching if r.values[5] is not None), None)
        if amount_record:
            bar[5] = amount_record.values[5]
            quantities["amount"] = amount_record.evidence(day)
        share_record = next((r for r in matching if r.values[4] is not None and r.values[5] == bar[5]), None)
        db_record = next((r for r in matching if r.hands is not None and r.values[5] == bar[5]), None)
        if share_record and (not db_record or share_record.seen >= db_record.seen or round(share_record.values[4] / 100) == db_record.hands):
            bar[4] = share_record.values[4]
            quantities["volume"] = share_record.evidence(day)
        elif (db_record and raw_seen and (tick := raw.get(key)) and tick[4] > 0 and
              round(tick[4] / 100) == db_record.hands and tick[5] == bar[5]):
            bar[4] = tick[4]
            known = max(raw_seen, db_record.seen) if db_record.versioned else raw_seen
            quantities["volume"] = {"evidence_ref": f"{path}#{day}", "data_version": known.isoformat(),
                                    "verified_against": f"{db_record.ref}#{day}"}
        else:
            bar[4] = None
        bars[key] = bar
        details[key] = {**facts, "quantities": quantities,
                        "close_receipts": {r.ref for r in matching if r.ref.startswith("report_price_evidence/")}}
    anchors = {p["adjustment_date"] for p in details.values()}
    return f"通达信本地日线/{symbol}", bars, {"source": "mysql", "data_source": "tdx", "basis": "forward_adjusted",
        "adjustment_date": anchors.pop() if len(anchors) == 1 else None, "daily_evidence": details}
