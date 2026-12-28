"""为技术指标保留 A 股交易时段、完整周期和原始数据的空缺。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Iterable

import numpy as np
import pandas as pd

from client.services.market_quote_time import BEIJING, TRADING_SESSIONS
from client.services.market_read_budget import MarketReadError

COLUMNS = ("open", "high", "low", "close", "volume", "amount")


def numeric_bars(frame: pd.DataFrame, index: pd.DatetimeIndex, *, zero_day_check: bool) -> pd.DataFrame:
    """在单一源的真实时标上核对每项原值，然后投影到交易日历。"""
    if frame.empty:
        return pd.DataFrame(index=index, columns=COLUMNS, dtype=float)
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans:
        raise MarketReadError("行情来源没有可核实的时间轴")
    if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        raise MarketReadError("行情时间重复或未按时间递增")
    data = frame.reindex(columns=COLUMNS).apply(pd.to_numeric, errors="coerce").astype(float)
    data = data.where(np.isfinite(data))
    prices = ["open", "high", "low", "close"]
    data[prices] = data[prices].where(data[prices] > 0)
    full = data[prices].notna().all(axis=1)
    inconsistent = full & ((data.low > data[["open", "close"]].min(axis=1))
                           | (data.high < data[["open", "close"]].max(axis=1)))
    data.loc[inconsistent, prices] = np.nan
    data[["volume", "amount"]] = data[["volume", "amount"]].where(data[["volume", "amount"]] >= 0)
    if zero_day_check:
        zeros = data.volume.eq(0) & data.amount.eq(0)
        invalid = zeros.groupby(data.index.normalize()).transform("all")
        data.loc[invalid, :] = np.nan
    return data.reindex(index)


def daily_grid(days: Iterable[date]) -> pd.DatetimeIndex:
    """以交易日收盘时刻标记一根日线。"""
    return pd.DatetimeIndex(days) + pd.Timedelta(hours=15)


def minute_grid(days: tuple[date, ...], step: int) -> pd.DatetimeIndex:
    """收线时刻从 09:30 和 13:00 分别计时，保留午间休市边界。"""
    offsets = np.array([minute for a, b in TRADING_SESSIONS
                        for minute in range(a.hour * 60 + a.minute + step, b.hour * 60 + b.minute + 1, step)],
                       dtype="timedelta64[m]")
    dates = np.array(days, dtype="datetime64[m]")
    return pd.DatetimeIndex((dates[:, None] + offsets).ravel())


def forming_end(end: datetime, step: int) -> pd.Timestamp | None:
    """返回观测时刻所在尚未闭合的分钟线终点，午休及恰好收线时没有临时根。"""
    stamp = pd.Timestamp(end.astimezone(BEIJING).replace(tzinfo=None))
    for start, stop in TRADING_SESSIONS:
        if start < stamp.time() < stop:
            origin = stamp.normalize() + pd.Timedelta(hours=start.hour, minutes=start.minute)
            elapsed = stamp - origin
            width = pd.Timedelta(minutes=step)
            slot = origin + ((elapsed // width) + 1) * width
            return slot if elapsed % width else None
    return None


def combined_bar(group: pd.DataFrame) -> dict[str, float]:
    """已知区间内仅交付有足够组成记录的字段，成交量额逐项验证。"""
    result = dict.fromkeys(COLUMNS, float("nan"))
    if group.empty or group["close"].isna().any():
        return result
    result["close"] = float(group.close.iloc[-1])
    result["open"] = float(group.open.iloc[0])
    for key, op in (("high", "max"), ("low", "min"), ("volume", "sum"), ("amount", "sum")):
        if group[key].notna().all():
            result[key] = float(getattr(group[key], op)())
    return result


def aggregate_minutes(bars: pd.DataFrame, grid: pd.DatetimeIndex, base: int, step: int) -> pd.DataFrame:
    """按两段交易时段整组聚合，每个目标周期必须有足额的基础子线。"""
    if step == base:
        return bars.reindex(grid)
    if bars.empty:
        return pd.DataFrame(index=grid, columns=COLUMNS, dtype=float)
    minutes = bars.index.hour * 60 + bars.index.minute
    origin = np.where(minutes <= 690, 570, 780)
    end_min = origin + ((minutes - origin + step - 1) // step) * step
    ends = bars.index.normalize() + pd.to_timedelta(end_min, unit="m")
    groups = bars.groupby(ends)
    result = groups.agg({"open": "first", "high": "max", "low": "min", "close": "last",
                         "volume": "sum", "amount": "sum"})
    counts = groups.count()
    expected = step // base
    result.loc[counts.close != expected, :] = np.nan
    for key in COLUMNS:
        result.loc[counts[key] != expected, key] = np.nan
    return result.reindex(grid)
