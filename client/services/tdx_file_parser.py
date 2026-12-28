"""通达信本地行情文件解析（spec 103）。

仅做纯文件解析，不访问网络、不写 MySQL。支持：
  - `vipdoc/{sh,sz,bj}/lday/{market}{code}.day`
  - `vipdoc/{sh,sz,bj}/minline/{market}{code}.lc1`

`.day` 是 32 字节定长记录，OHLC 单位为分、成交量为股；
`.lc1` 是当前通达信版本的 32 字节浮点分钟记录，OHLC 已是元。
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

_DAY_STRUCT = struct.Struct("<IIIIIfII")
_MINUTE_STRUCT = struct.Struct("<HHfffffII")

_SH_A_PREFIXES = ("600", "601", "603", "605", "688", "689")
_SZ_MAIN_PREFIXES = ("000", "001", "002", "003")


@dataclass(frozen=True)
class DailyBar:
    """通达信日线记录（价格元、成交量手、成交额元）。"""

    trade_date: date
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    volume_hand: int
    amount: float
    volume_shares: int | None = None

    def stored_prices(self) -> tuple[float, float, float, float]:
        """按日线库精度返回一组开高低收。"""
        return round(self.open_price, 2), round(self.high_price, 2), round(self.low_price, 2), round(self.close_price, 2)


@dataclass(frozen=True)
class AdjustedDailySeries:
    """同一证券在指定基准日复权得到的日线，供导入和补证共同写入。"""

    anchor: date
    bars: dict[date, DailyBar]

    @property
    def closes(self) -> dict[date, Decimal]:
        """从同一组日线投影报表和锁内核对使用的收盘价。"""
        return {day: Decimal(str(round(bar.close_price, 2))) for day, bar in self.bars.items()}


@dataclass(frozen=True)
class MinuteBar:
    """通达信分钟记录（价格元、成交量股、成交额元）。"""

    bar_time: datetime
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    volume_shares: int
    amount: float

    @property
    def trade_date(self) -> date:
        """该分钟 bar 所属交易日。"""
        return self.bar_time.date()


def market_of(code: str) -> str:
    """6 位代码 -> tdx 市场目录名。"""
    digits = str(code).strip()[-6:].zfill(6)
    if digits.startswith(("92", "8", "4")):
        return "bj"
    if digits.startswith(("60", "68", "5", "9", "11")):
        return "sh"
    return "sz"


def tdx_stock_code(digits: str, market: str) -> str:
    """通达信目录代码 -> QTrader 代码（600519.SH）。"""
    code = str(digits).strip()[-6:].zfill(6)
    suffix = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(market.lower())
    if suffix is None:
        raise ValueError(f"未知通达信市场: {market}")
    return f"{code}.{suffix}"


def is_a_share(digits: str, market: str) -> bool:
    """按市场目录判断是否为 A 股，排除基金、债券、指数。"""
    code = str(digits).strip()
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return False
    if market == "sh":
        return code.startswith(_SH_A_PREFIXES)
    if market == "sz":
        # 创业板股票含变更后的 302132，309800 至 309999 留给存托凭证。
        return code.startswith(_SZ_MAIN_PREFIXES) or "300000" <= code <= "309799"
    if market == "bj":
        # 保留换码前的历史股票，899 为北交所指数。
        return code.startswith(("4", "8", "92")) and not code.startswith("899")
    return False


def _decode_day_date(raw: int) -> date:
    year, month, day = raw // 10000, raw // 100 % 100, raw % 100
    return date(year, month, day)


def _decode_minute_date(raw: int) -> date:
    year = raw // 2048 + 2004
    month = (raw % 2048) // 100
    day = (raw % 2048) % 100
    return date(year, month, day)


def _parse_clock(minute_of_day: int) -> tuple[int, int]:
    if not 0 <= minute_of_day < 24 * 60:
        raise ValueError(f"分钟值越界: {minute_of_day}")
    return divmod(minute_of_day, 60)


def _finite(*values: float) -> bool:
    return all(math.isfinite(float(v)) for v in values)


def parse_day_file(path: Path, market: str) -> list[DailyBar]:
    """解析 `.day` 文件，按交易日升序返回。"""
    raw = path.read_bytes()
    if len(raw) % _DAY_STRUCT.size:
        raise ValueError(f".day 文件长度必须是 32 字节的整数倍: {path}")
    bars: dict[date, DailyBar] = {}
    for offset in range(0, len(raw), _DAY_STRUCT.size):
        d, o, h, low, c, amount, volume, _reserved = _DAY_STRUCT.unpack_from(raw, offset)
        if d < 19900101:
            continue
        try:
            trade_date = _decode_day_date(d)
        except ValueError as exc:
            raise ValueError(f".day 日期非法: {d} ({path})") from exc
        prices = (o / 100.0, h / 100.0, low / 100.0, c / 100.0)
        if not _finite(*prices, amount):
            raise ValueError(f".day 价格或成交额非法: {trade_date} ({path})")
        bars[trade_date] = DailyBar(
            trade_date=trade_date,
            open_price=prices[0],
            high_price=prices[1],
            low_price=prices[2],
            close_price=prices[3],
            volume_hand=int(round(volume / 100.0)),
            volume_shares=volume,
            amount=round(float(amount), 2),
        )
    return [bars[d] for d in sorted(bars)]


def parse_minute_file(path: Path, market: str, *, unique_on: date | None = None) -> list[MinuteBar]:
    """读取原始分钟文件，盘后验收时拒绝目标日的重复时间。"""
    del market  # 市场信息来自路径，解析格式与市场无关
    raw = path.read_bytes()
    if len(raw) % _MINUTE_STRUCT.size:
        raise ValueError(f"{path.suffix} 文件长度必须是 32 字节的整数倍: {path}")
    bars: dict[datetime, MinuteBar] = {}
    for offset in range(0, len(raw), _MINUTE_STRUCT.size):
        raw_date, minute_of_day, o, h, low, c, amount, volume, _reserved = (
            _MINUTE_STRUCT.unpack_from(raw, offset)
        )
        try:
            trade_date = _decode_minute_date(raw_date)
            hour, minute = _parse_clock(minute_of_day)
            bar_time = datetime(trade_date.year, trade_date.month, trade_date.day, hour, minute)
        except ValueError as exc:
            raise ValueError(f"{path.suffix} 日期或分钟非法: {path}") from exc
        if trade_date == unique_on and bar_time in bars:
            raise ValueError(f"目标日分钟时间重复: {bar_time}")
        prices = (float(o), float(h), float(low), float(c))
        if not _finite(*prices, amount):
            raise ValueError(f"{path.suffix} 价格或成交额非法: {bar_time} ({path})")
        bars[bar_time] = MinuteBar(
            bar_time=bar_time,
            open_price=prices[0],
            high_price=prices[1],
            low_price=prices[2],
            close_price=prices[3],
            volume_shares=int(volume),
            amount=round(float(amount), 2),
        )
    return [bars[t] for t in sorted(bars)]



def _xdxr_number(value: Any) -> float:
    """把 tdxpy 除权字段转成浮点，非法值按 0 处理。"""
    try:
        number = float(value)
        return number if math.isfinite(number) else 0.0
    except (TypeError, ValueError):
        return 0.0


def apply_qfq(bars: list[DailyBar], xdxr_records: list[dict[str, Any]], *,
              as_of: date | None = None) -> list[DailyBar]:
    """按通达信除权信息生成前复权日线。

    仅调整除权日之前的 OHLC；成交量和成交额保持原值。
    """
    events = []
    for record in xdxr_records or []:
        if int(record.get("category") or 0) != 1:
            continue
        try:
            ex_date = date(
                int(record.get("year") or 0),
                int(record.get("month") or 0),
                int(record.get("day") or 0),
            )
        except (TypeError, ValueError):
            continue
        if as_of is not None and ex_date > as_of:
            continue
        dividend = _xdxr_number(record.get("fenhong"))
        allot = _xdxr_number(record.get("peigu"))
        allot_price = _xdxr_number(record.get("peigujia"))
        bonus = _xdxr_number(record.get("songzhuangu"))
        denominator = 10.0 + allot + bonus
        if denominator == 0:
            continue
        events.append((ex_date, dividend, allot, allot_price, denominator))
    if not events:
        return list(bars)

    adjusted = list(bars)
    for ex_date, dividend, allot, allot_price, denominator in sorted(events):
        for index, bar in enumerate(adjusted):
            if bar.trade_date >= ex_date:
                break
            prices = [
                (value * 10.0 - dividend + allot * allot_price) / denominator
                for value in (
                    bar.open_price,
                    bar.high_price,
                    bar.low_price,
                    bar.close_price,
                )
            ]
            adjusted[index] = replace(
                bar,
                open_price=round(prices[0], 4),
                high_price=round(prices[1], 4),
                low_price=round(prices[2], 4),
                close_price=round(prices[3], 4),
            )
    return adjusted
