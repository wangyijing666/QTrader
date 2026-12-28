"""行情、计划提醒和模拟撮合共用的源时点契约。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from client.services.plan_conditions import positive_decimal
from client.services.trading_calendar import TradingCalendar

BEIJING = timezone(timedelta(hours=8))
LIVE_AGE = timedelta(seconds=30)
TRADING_SESSIONS = ((time(9, 30), time(11, 30)), (time(13), time(15)))
VERIFIED_CLOSE = "verified_close"


def trading_segment(now: datetime) -> tuple[date, int] | None:
    """按北京时间定位连续竞价时段，结束边界属于休市。"""
    local = now.astimezone(BEIJING) if now.tzinfo is not None else now
    for index, (start, end) in enumerate(TRADING_SESSIONS):
        if start <= local.time() < end:
            return local.date(), index
    return None


def latest_started_trade_date(now: datetime, calendar: TradingCalendar) -> date | None:
    """按已核验日历取最近开始连续竞价的交易日。"""
    local = now.astimezone(BEIJING)
    day = local.date()
    if calendar.is_degraded(day):
        return None
    if local.time() >= TRADING_SESSIONS[0][0] and calendar.is_trading_day(day):
        return day
    previous = calendar.previous_trading_day(day)
    return previous if previous and not calendar.is_degraded(previous) else None


def quote_timestamp(value: Any) -> datetime | None:
    """只解析上游明确带时区的行情时间。"""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(BEIJING) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def minute_as_of(data: dict[str, Any]) -> datetime | None:
    """读取源提供的分钟时间，或用载荷的完整交易日和最后一笔有效价格分钟还原。"""
    full = data.get("last_minute_at") or data.get("as_of")
    if isinstance(full, str) and len(full) > 10:
        try:
            stamp = datetime.fromisoformat(full)
            return stamp.astimezone(BEIJING) if stamp.tzinfo else stamp.replace(tzinfo=BEIJING)
        except ValueError:
            return None
    try:
        day = date.fromisoformat(str(data.get("trade_date") or data.get("date") or full))
    except ValueError:
        return None
    times, prices = data.get("times") or [], data.get("prices") or []
    if len(times) != len(prices):
        return None
    for moment, price in zip(reversed(times), reversed(prices)):
        if not positive_decimal(price):
            continue
        digits = str(moment).replace(":", "")
        if len(digits) == 4 and digits.isascii() and digits.isdigit():
            try:
                return datetime.combine(day, time(int(digits[:2]), int(digits[2:])), BEIJING)
            except ValueError:
                return None
    return None


def quote_context(now: datetime, calendar: TradingCalendar) -> dict[str, Any]:
    """把校验时点和市场开闭状态独立记录。"""
    local = now.astimezone(BEIJING)
    day = local.date()
    opened = None if calendar.is_degraded(day) else (
        calendar.is_trading_day(day) and trading_segment(local) is not None
    )
    return {"checked_at": local.isoformat(timespec="milliseconds"), "market_open": opened}


def quote_is_live(stamp: datetime, now: datetime) -> bool:
    """校验源时间未超龄、未跨交易段且处于连续竞价。"""
    local = now.astimezone(BEIJING) if now.tzinfo is not None else now.replace(tzinfo=BEIJING)
    segment = trading_segment(local)
    return (
        segment is not None and trading_segment(stamp) == segment
        and timedelta(0) <= local - stamp <= LIVE_AGE
    )


def live_qmt_price(code: str, quote: dict[str, Any], now: datetime) -> tuple[datetime, Decimal] | None:
    """供策略消费原生 QMT 报价。在调用方已确认交易日的前提下检查盘中时效。"""
    if quote.get("source") != "qmt_shared" or quote.get("code") != code:
        return None
    stamp = quote_timestamp(quote.get("as_of"))
    price = positive_decimal(quote.get("last_price"))
    previous = positive_decimal(quote.get("last_close"))
    if stamp is None or not quote_is_live(stamp, now) or price is None or price >= Decimal("1000000000"):
        return None
    if previous and abs(price / previous - 1) > Decimal("0.30"):
        return None
    return stamp, price


def qualify_quote(quote: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """保留可展示的报价并独立判定时效，网页更新时间仅用于说明出处。"""
    out = {**quote, **context}
    out.pop("close_verification", None)
    now = datetime.fromisoformat(context["checked_at"])
    stamp = quote_timestamp(quote.get("as_of"))
    if stamp is None or stamp > now:
        return {**out, "as_of": None, "trade_date": quote.get("trade_date"),
                "status": "unknown_time", "reason_code": "quote_time_unverified"}
    out["as_of"] = stamp.isoformat()
    out["trade_date"] = stamp.date().isoformat()
    opened = context["market_open"]
    if opened is None:
        return {**out, "status": "unknown_session", "reason_code": "calendar_unavailable"}
    if not opened:
        return {**out, "status": "market_closed", "reason_code": None}
    if quote_is_live(stamp, now):
        return {**out, "status": "live", "reason_code": None}
    return {**out, "status": "stale", "reason_code": "quote_stale"}
