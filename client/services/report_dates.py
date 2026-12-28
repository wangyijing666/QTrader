"""Spec 105/112：以已核验日历确定持仓收益、报表日期和日级行情覆盖。"""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal, Mapping

from client.services.kline_probe import COVERAGE_MIN_RATIO
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays, get_calendar

BEIJING = timezone(timedelta(hours=8))
PREOPEN_END = time(9, 30)
POSTCLOSE_START = time(15)


def closed_trade_window(end: date, count: int, *, now: datetime, start: date | None = None,
                        calendar: VerifiedTradingDays | None = None,
                        ready_at: time = POSTCLOSE_START) -> tuple[date, ...]:
    """用可信交易日历确定截至查询时应已发布的收盘序列，显式起日优先于根数。"""
    calendar = calendar or get_calendar().verified_days()
    if now.tzinfo is None or count < 1:
        raise ValueError("收盘窗口需要带时区的核查时点和正数根数")
    local = now.astimezone(BEIJING)
    days = calendar.days
    if (calendar.source != VERIFIED_SOURCE or not days or not days[0] <= end <= days[-1]
            or (start is not None and not days[0] <= start <= end) or end > local.date()):
        raise ValueError("交易日历未核验所需收盘日期范围")
    stop = bisect_left(days, end) if end == local.date() and local.time() < ready_at else bisect_right(days, end)
    first = bisect_left(days, start) if start is not None else stop - count
    if first < 0:
        raise ValueError("交易日历未覆盖所需收盘根数")
    return days[first:stop]


def resolve_account_trade_date(now: datetime, calendar: VerifiedTradingDays | None = None) -> date:
    """持仓收益归属最近已开盘的交易日，下一交易日开盘前保留前一日。"""
    if now.tzinfo is None:
        raise ValueError("持仓日期判定需要时区")
    calendar = calendar if calendar is not None else get_calendar().verified_days()
    local = now.astimezone(BEIJING)
    days = calendar.days
    if (calendar.source != VERIFIED_SOURCE or not days
            or not days[0] <= local.date() <= days[-1]):
        raise ValueError(f"交易日历未核验持仓日期 {local.date()}")
    index = (bisect_right(days, local.date()) if local.time() >= PREOPEN_END
             else bisect_left(days, local.date())) - 1
    if index < 0:
        raise ValueError("交易日历未覆盖持仓的上一交易日")
    return days[index]


@dataclass(frozen=True)
class ReportDate:
    """一次生成请求固定的交易日、行情截止日、前日和模式。"""

    trade_date: date
    market_as_of: date
    previous: date
    mode: str


@dataclass(frozen=True)
class Coverage:
    """采集范围内目标日有效数、前五个开市日基数和就绪状态。"""

    count: int
    baseline: int
    ratio: float | None
    reason: str | None

    @property
    def ready(self) -> bool:
        return self.reason is None


def resolve_report_date(day: date, kind: Literal["brief", "review"], now: datetime,
                        calendar: VerifiedTradingDays) -> ReportDate:
    """报表入口统一判定时段；不通过库内最近一根日 K 推日期。"""
    if now.tzinfo is None:
        raise ValueError("报表生成时间需要时区")
    if calendar.source != VERIFIED_SOURCE:
        raise ValueError("报表交易日历来源未核验")
    local = now.astimezone(BEIJING)
    if day > local.date():
        raise ValueError(f"{day} 是未来日期")
    days = calendar.through(day)
    same_day = day == local.date()
    if kind == "brief":
        if len(days) < 3:
            raise ValueError("交易日历未覆盖晨报的前两个交易日")
        mode = "formal" if same_day and local.time() < PREOPEN_END else "market_recalculation"
        return ReportDate(day, days[-2], days[-3], mode)
    if same_day and local.time() < POSTCLOSE_START:
        raise ValueError(f"{day} 尚未收盘")
    if len(days) < 2:
        raise ValueError("交易日历未覆盖复盘的上一交易日")
    return ReportDate(day, day, days[-2], "formal" if same_day else "historical_recalculation")


def session_coverage(days: tuple[date, ...], day: date, counts: Mapping[date, int]) -> Coverage:
    """基数只从前五个日历开市日取峰值，缺数不向更早日期寻找。"""
    index = bisect_left(days, day)
    if index == len(days) or days[index] != day:
        return Coverage(0, 0, None, "calendar_unverified")
    count = counts.get(day, 0)
    baseline = max((counts.get(d, 0) for d in days[max(0, index - 5):index]), default=0)
    ratio = count / baseline if baseline else None
    if not count:
        return Coverage(count, baseline, ratio, "missing_dates")
    if index < 5:
        return Coverage(count, baseline, ratio, "calendar_unverified")
    if not baseline:
        return Coverage(count, baseline, None, "missing_baseline")
    return Coverage(count, baseline, ratio,
                    None if count >= baseline * COVERAGE_MIN_RATIO else "insufficient_coverage")
