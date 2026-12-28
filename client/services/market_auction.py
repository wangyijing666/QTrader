"""采集国金 QMT 盘前快照，公开竞价字段前保留实际核验门槛。"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import ceil
from typing import Any

from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.local_db import get_db
from client.services.market_feed_status import ensure_feed_status, feed_statement, read_feed_status
from client.services.market_quote_time import BEIJING, LIVE_AGE
from client.services.market_read_budget import within_read_budget
from client.services.plan_conditions import positive_decimal
from client.services.qmt_shared_source import QmtSharedSource
from client.services.qmt_utils import _tick_datetime
from client.services.trading_calendar import get_calendar

_SECONDS_FIELDS = ("bidPrice", "askPrice", "bidVol", "askVol", "lastPrice", "lastClose", "open", "volume", "stockStatus", "openInt")
_SAMPLE_CODES = ("600519.SH", "000001.SZ")
_AUCTION_START, _OPEN_MATCH, _COLLECTION_END = time(9, 15), time(9, 25), time(9, 26)
_QMT_OPENING_AUCTION = 12
_OPEN_RESULT_PHASE = {"SH": 13, "SZ": 14}
_SAMPLE_INTERVAL = timedelta(seconds=10)
_HISTORY_STAGE = "history"
# 各市场通过实际终端对照和 09:25 成交核验后，在 114 记录样本并填入获准字段。
_VERIFIED_FIELDS: dict[str, frozenset[str]] = {}
_REQUIRED = frozenset({"auction_price", "last_close", "source_at"})
_CREATE = """CREATE TABLE IF NOT EXISTS trade_market_auction_observation (
    trade_date DATE NOT NULL,
    stock_code VARCHAR(24) NOT NULL,
    observed_at DATETIME(3) NOT NULL,
    source_at DATETIME(3) NULL,
    stage VARCHAR(16) NOT NULL,
    tick_fields JSON NOT NULL,
    PRIMARY KEY (trade_date,stock_code,observed_at),
    INDEX idx_market_auction_source (trade_date,stock_code,source_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_INSERT = """INSERT INTO trade_market_auction_observation
(trade_date,stock_code,observed_at,source_at,stage,tick_fields) VALUES (%s,%s,%s,%s,%s,%s)
ON DUPLICATE KEY UPDATE observed_at=observed_at"""


@lru_cache(maxsize=1)
def ensure_market_auction() -> None:
    """创建盘前实际观测账本和覆盖状态。"""
    get_db("live").execute_update(_CREATE)
    ensure_feed_status()


def auction_source_at(tick: dict[str, Any], now: datetime) -> datetime | None:
    """只接收同日盘前且采样时仍有效的源时间。"""
    stamp = _tick_datetime(tick)
    if (stamp is None or stamp.date() != now.date() or not _AUCTION_START <= stamp.time() < _COLLECTION_END
            or stamp > now or now - stamp > LIVE_AGE):
        return None
    return stamp


def _level(data: Any, index: int, *, allow_zero: bool = False) -> float | None:
    if not isinstance(data, list) or len(data) <= index:
        return None
    value = data[index]
    if allow_zero and value in (0, "0", "0.0") and type(value) is not bool:
        return 0
    point = positive_decimal(value)
    return float(point) if point is not None and point < 1e9 else None


def _reference_price(tick: dict[str, Any], stamp: datetime) -> float | None:
    """读取盘前阶段买卖一档的同价观测。"""
    if not _AUCTION_START <= stamp.time() < _OPEN_MATCH or tick.get("openInt") != _QMT_OPENING_AUCTION:
        return None
    bid, ask = _level(tick.get("bidPrice"), 0), _level(tick.get("askPrice"), 0)
    return bid if bid == ask else None


def _opening_price(tick: dict[str, Any], stamp: datetime, phase: int) -> float | None:
    """按开盘阶段、成交量和价格确认实际撮合价。"""
    if (not _OPEN_MATCH <= stamp.time() < _COLLECTION_END or tick.get("openInt") != phase
            or positive_decimal(tick.get("volume")) is None):
        return None
    price = positive_decimal(tick.get("open"))
    return float(price) if price is not None and price < 1e9 and price == positive_decimal(tick.get("lastPrice")) else None


def decode_auction(tick: dict[str, Any], stamp: datetime, code: str,
                   verified: frozenset[str]) -> dict[str, Any] | None:
    """按沪深盘前竞价的已验收字段读取虚拟价格和数量。"""
    if code[-2:] not in _OPEN_RESULT_PHASE or not _REQUIRED.issubset(verified):
        return None
    bid = _reference_price(tick, stamp)
    close = positive_decimal(tick.get("lastClose"))
    if bid is None or close is None or close >= 1e9:
        return None
    matched = None
    unmatched_buy = unmatched_sell = None
    if "matched_volume" in verified:
        buy, sell = _level(tick.get("bidVol"), 0, allow_zero=True), _level(tick.get("askVol"), 0, allow_zero=True)
        if buy is not None and buy == sell:
            matched = buy
    if "unmatched_volume" in verified:
        unmatched_buy = _level(tick.get("bidVol"), 1, allow_zero=True)
        unmatched_sell = _level(tick.get("askVol"), 1, allow_zero=True)
    return {
        "stock_code": code, "source": "qmt_shared", "source_at": stamp.isoformat(),
        "auction_price": bid, "last_close": float(close), "change_pct": round((bid / float(close) - 1) * 100, 4),
        "matched_volume": matched, "unmatched_buy": unmatched_buy, "unmatched_sell": unmatched_sell,
    }


def _observation_batch(codes: list[str], ticks: dict, observed: datetime
                       ) -> tuple[list[tuple[str, tuple[Any, ...]]], list[datetime]]:
    """将定时和详情请求读到的快照按同一规则保存。"""
    observed_at = observed.replace(tzinfo=None)
    stamps: list[datetime] = []
    batch: list[tuple[str, tuple[Any, ...]]] = []
    for code in codes:
        tick = ticks.get(code)
        if not isinstance(tick, dict):
            continue
        stamp = auction_source_at(tick, observed)
        if stamp:
            stamps.append(stamp)
        phase = "unverified" if not stamp else "matching" if stamp.time() < _OPEN_MATCH else "open_result"
        batch.append((_INSERT, (
            observed.date(), code, observed_at, stamp.replace(tzinfo=None) if stamp else None, phase,
            json.dumps({field: tick[field] for field in _SECONDS_FIELDS if field in tick},
                       ensure_ascii=False, allow_nan=False),
        )))
    return batch, stamps


def collect_auction_observations(*, now: datetime | None = None) -> None:
    """后台采集沪深持仓和核验样本的盘前快照。"""
    scheduled = now or datetime.now(BEIJING)
    scheduled = scheduled.astimezone(BEIJING) if scheduled.tzinfo else scheduled.replace(tzinfo=BEIJING)
    day = scheduled.date()
    if not _AUCTION_START <= scheduled.time() < _COLLECTION_END:
        return
    calendar = get_calendar()
    if calendar.is_degraded(day) or not calendar.is_trading_day(day):
        return
    ensure_market_auction()
    source = DataSourceManager().get_active()
    codes = list(_SAMPLE_CODES)
    ticks = {}
    positions_missing = False
    if isinstance(source, QmtSharedSource) and source.quote_enabled and source.check_connection():
        try:
            positions = within_read_budget(source.get_position_volumes, 1.5)
        except (OSError, RuntimeError, ValueError):
            positions = None
        if positions is None:
            positions_missing = True
        else:
            held = (normalize_stock_code(code) for code, volume in positions.items() if volume > 0)
            codes = list(dict.fromkeys(codes + [code for code in held if code.endswith((".SH", ".SZ"))]))
        ticks = source.get_market_ticks(codes)
    observed = scheduled if now else datetime.now(BEIJING)
    batch, stamps = _observation_batch(codes, ticks, observed)
    if positions_missing and batch:
        status, reason = "partial", "auction_positions_unavailable"
    elif len(stamps) == len(codes):
        status, reason = "available", None
    else:
        status = "partial" if batch else "source_unavailable"
        reason = "auction_sample_time_missing"
    batch.append(feed_statement("qmt_shared", "auction:" + day.isoformat(), observed, status,
                                covered_from=min(stamps).replace(tzinfo=None) if stamps else None,
                                covered_to=max(stamps).replace(tzinfo=None) if stamps else None,
                                reason=reason))
    get_db("live").execute_tx(batch)


def _latest_auction_day(now: datetime) -> date:
    """按盘前采集开始时间确定默认竞价日期。"""
    calendar = get_calendar()
    if calendar.is_degraded(now.date()):
        return now.date()
    return calendar.previous_trading_day(now.date(), include_today=now.time() >= _AUCTION_START) or now.date()


def _stock_auction_history(code: str, day: date, phase: int) -> dict[str, Any] | None:
    """核验当日分笔的交易日和阶段，保留可回放的竞价价格。"""
    source = DataSourceManager().get_active()
    if not isinstance(source, QmtSharedSource) or not source.quote_enabled or not source.check_connection():
        return None
    try:
        ticks = within_read_budget(lambda: source.get_auction_history(code, day), 3.5)
    except (OSError, RuntimeError, ValueError):
        return None

    points: dict[str, dict[str, Any]] = {}
    opening = None
    for tick in ticks:
        stamp = _tick_datetime(tick)
        if stamp is None or stamp.date() != day:
            continue
        source_at = stamp.isoformat()
        if (price := _reference_price(tick, stamp)) is not None:
            points.setdefault(source_at, {"source_at": source_at, "price": price})
        elif ((price := _opening_price(tick, stamp, phase)) is not None
              and (opening is None or source_at < opening["source_at"])):
            opening = {"source_at": source_at, "price": price}
    if not points and opening is None:
        return None
    return {"points": [points[stamp] for stamp in sorted(points)], "opening_match": opening}


def read_stock_auction(code: str, day: date | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """读取单只证券的盘前同价观测和开盘撮合结果。"""
    checked = now or datetime.now(BEIJING)
    checked = checked.astimezone(BEIJING) if checked.tzinfo else checked.replace(tzinfo=BEIJING)
    today = checked.date()
    target = day or _latest_auction_day(checked)
    data: dict[str, Any] = {
        "code": code, "trade_date": target.isoformat(), "source": "qmt_shared",
        "status": "no_observations", "points": [], "opening_match": None, "refresh_after_seconds": None,
    }
    phase = _OPEN_RESULT_PHASE.get(code[-2:])
    if phase is None:
        data["status"] = "unsupported"
        return data

    ensure_market_auction()
    db = get_db("live")
    query = """SELECT source_at, observed_at, stage, tick_fields FROM trade_market_auction_observation
               WHERE trade_date=%s AND stock_code=%s ORDER BY observed_at DESC"""
    rows = db.execute(query, (target, code))
    if (day is None or day == today) and checked.time() < _COLLECTION_END:
        calendar = get_calendar()
        if not calendar.is_degraded(today) and calendar.is_trading_day(today):
            seconds = (datetime.combine(today, _AUCTION_START, BEIJING) - checked).total_seconds()
            data["refresh_after_seconds"] = ceil(seconds) if seconds > 0 else int(_SAMPLE_INTERVAL.total_seconds())
            data["status"] = "waiting"
            recent = rows and checked - rows[0]["observed_at"].replace(tzinfo=BEIJING) < _SAMPLE_INTERVAL
            if seconds <= 0 and not recent:
                source = DataSourceManager().get_active()
                if isinstance(source, QmtSharedSource) and source.quote_enabled and source.check_connection():
                    try:
                        ticks = within_read_budget(lambda: source.get_market_ticks([code], strict=True), 2.0)
                    except (OSError, RuntimeError, ValueError):
                        data["status"] = "source_unavailable"
                    else:
                        batch, _ = _observation_batch([code], ticks, checked if now else datetime.now(BEIJING))
                        if batch:
                            db.execute_tx(batch)
                            rows = db.execute(query, (target, code))
                else:
                    data["status"] = "source_unavailable"

    points: dict[str, dict] = {}
    opening = history = None
    for row in rows:
        stamp = row["source_at"]
        if stamp is None or stamp.date() != target:
            continue
        stamp = stamp.replace(tzinfo=BEIJING)
        source_at = stamp.isoformat()
        raw = row["tick_fields"]
        tick = json.loads(raw) if isinstance(raw, str) else raw
        if row["stage"] == _HISTORY_STAGE:
            history = history or tick
        elif row["stage"] == "matching" and (price := _reference_price(tick, stamp)) is not None:
            points.setdefault(source_at, {"source_at": source_at, "price": price})
        elif (row["stage"] == "open_result" and (price := _opening_price(tick, stamp, phase)) is not None
              and (opening is None or source_at < opening["source_at"])):
            opening = {"source_at": source_at, "price": price}

    if history is None and (not points or opening is None) and target == today and checked.time() >= _COLLECTION_END:
        calendar = get_calendar()
        if not calendar.is_degraded(today) and calendar.is_trading_day(today):
            history = _stock_auction_history(code, target, phase)
            if history:
                last = history["opening_match"] or history["points"][-1]
                observed = checked if now else datetime.now(BEIJING)
                db.execute_update(_INSERT, (
                    target, code, observed.replace(tzinfo=None),
                    datetime.fromisoformat(last["source_at"]).replace(tzinfo=None), _HISTORY_STAGE,
                    json.dumps(history, ensure_ascii=False, allow_nan=False),
                ))

    if history:
        for point in history["points"]:
            points.setdefault(point["source_at"], point)
        opening = opening or history["opening_match"]
    if points or opening:
        data.update(status="available", points=[points[key] for key in sorted(points)], opening_match=opening)
    return data


def read_auction(day: date | None = None) -> dict[str, Any]:
    """返回实际覆盖、源字段与经验证后允许展示的竞价排行。"""
    ensure_market_auction()
    now = datetime.now(BEIJING)
    day = day or _latest_auction_day(now)
    rows = get_db("live").execute(
        "SELECT * FROM trade_market_auction_observation WHERE trade_date=%s AND stage<>%s "
        "ORDER BY source_at DESC,observed_at DESC", (day, _HISTORY_STAGE)
    )
    latest: dict[str, dict[str, Any]] = {}
    coverage: dict[str, dict[str, Any]] = {}
    for row in rows:
        code, raw_at = row["stock_code"], row["source_at"]
        raw = row["tick_fields"]
        tick = json.loads(raw) if isinstance(raw, str) else raw
        stats = coverage.setdefault(code, {"stock_code": code, "samples": 0, "valid_timed_samples": 0,
                                          "open_result_samples": 0, "last_source_at": None,
                                          "last_observed_at": None, "observed_fields": []})
        stats["samples"] += 1
        observed_at = row["observed_at"].replace(tzinfo=BEIJING).isoformat()
        stats["last_observed_at"] = max(stats["last_observed_at"] or observed_at, observed_at)
        stats["observed_fields"] = sorted(set(stats["observed_fields"]) | tick.keys())
        if raw_at is None:
            continue
        stamp = raw_at.replace(tzinfo=BEIJING)
        stats["last_source_at"] = stats["last_source_at"] or stamp.isoformat()
        stats["valid_timed_samples"] += 1
        stats["open_result_samples"] += row["stage"] == "open_result"
        verified = _VERIFIED_FIELDS.get(code.rsplit(".", 1)[-1], frozenset())
        if code not in latest and (qualified := decode_auction(tick, stamp, code, verified)):
            latest[code] = {**qualified, "observed_at": observed_at}
    ranking = sorted(latest.values(), key=lambda item: -item["change_pct"])
    status = read_feed_status("auction:" + day.isoformat())
    source_times = [row["source_at"] for row in rows if row["source_at"] is not None]
    if source_times:
        for feed in status:
            if feed["source"] == "qmt_shared":
                feed.update(covered_from=min(source_times).isoformat(sep=" "),
                            covered_to=max(source_times).isoformat(sep=" "))
    return {"trade_date": day.isoformat(), "source": "qmt_shared",
            "checked_at": now.isoformat(), "items": ranking, "samples": list(coverage.values()),
            "scope": list(dict.fromkeys((*_SAMPLE_CODES, *coverage))), "coverage": status,
            "status": ("available" if ranking else "field_verification_pending" if coverage
                       else "source_unavailable" if status else "no_observations")}
