"""
QMT 数据源通用工具

提供类型转换、代码标准化、行情构建等通用工具函数。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any, Optional

#: 全项目统一的复权口径（spec 49 单一真源）：分析/回测/落库一律前复权。
DIVIDEND_TYPE = "front"


def _f(v: Any) -> float:
    """数值强转：QMT 桥接可能返回字符串（default=str）或 None，统一转 float"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _i(v: Any) -> int:
    """数值强转 int"""
    try:
        return 0 if isinstance(v, bool) else int(v)
    except (TypeError, ValueError, OverflowError):
        return 0


def _tick_datetime(tick: dict[str, Any]) -> Optional[datetime]:
    """将 QMT 快照时间从 Unix 毫秒转成北京时间。"""
    tick_ms = _i(tick.get("time"))
    if tick_ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(tick_ms / 1000, tz=timezone(timedelta(hours=8)))
    except (OSError, OverflowError, ValueError):
        return None


def _quote_number(value: Any, *, zero: bool = False) -> float | None:
    """解析 QMT 数值，保留数值字符串兼容性，不把缺失或布尔值当成交。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) and (number >= 0 if zero else number > 0) else None


def _quote_depth(values: Any) -> list[float | None]:
    """保留原始档序，零表示空档，错误值单独标记缺失。"""
    if not isinstance(values, (list, tuple)):
        return []
    return [
        value if (type(value) is int and value >= 0) or (type(value) is float and isfinite(value) and value >= 0)
        else _quote_number(value, zero=True)
        for value in values
    ]


def _build_quote_from_tick(code: str, tick: dict[str, Any], name: str = "") -> Optional[dict[str, Any]]:
    """构建单只或批量行情，衍生字段仅使用快照中可核验的数值。"""
    lp = _quote_number(tick.get("lastPrice"))
    if lp is None or lp >= 1e9:
        return None
    lc = _quote_number(tick.get("lastClose"))
    high = _quote_number(tick.get("high"))
    low = _quote_number(tick.get("low"))
    if high is not None and low is not None and high < low:
        high = low = None
    # 页面成交量用手，成交额用元，股本用股。pvolume 的单位不统一，不参与计算。
    raw_volume = _quote_number(tick.get("volume"), zero=True)
    unit = tick.get("volume_unit")
    volume = raw_volume if unit in (None, "手") else None
    if unit == "股" and raw_volume is not None:
        volume = raw_volume / 100
    amount = _quote_number(tick.get("amount"), zero=True)
    total_vol = _quote_number(tick.get("total_volume"))
    float_vol = _quote_number(tick.get("float_volume"))
    quote: dict[str, Any] = {
        "code": code,
        "name": name if isinstance(name, str) else "",
        "last_price": lp,
        "open": _quote_number(tick.get("open")),
        "high": high,
        "low": low,
        "last_close": lc,
        "volume": volume,
        "amount": amount,
        "change": round(lp - lc, 6) if lc else None,
        "change_pct": round((lp / lc - 1) * 100, 2) if lc else None,
        "amplitude": round((high - low) / lc * 100, 2) if high and low and lc else None,
        "up_stop": _quote_number(tick.get("up_stop")),
        "down_stop": _quote_number(tick.get("down_stop")),
        "turnover_rate": round(volume * 100 / float_vol * 100, 4) if volume is not None and float_vol else None,
        "market_cap": round(total_vol * lp / 1e8, 2) if total_vol else None,
        "float_cap": round(float_vol * lp / 1e8, 2) if float_vol else None,
        "total_volume": total_vol,
        "float_volume": float_vol,
        "exchange": tick["exchange"] if isinstance(tick.get("exchange"), str) else "",
        "ask_prices": _quote_depth(tick.get("askPrice")),
        "ask_vols": _quote_depth(tick.get("askVol")),
        "bid_prices": _quote_depth(tick.get("bidPrice")),
        "bid_vols": _quote_depth(tick.get("bidVol")),
    }
    if lc is not None:
        quote["reference_close_observed"] = lc
    if type(tick.get("amount")) in (int, float) and amount is not None:
        quote["observed_amount"] = amount
    if type(tick.get("volume")) in (int, float) and volume is not None:
        observed = "observed_volume_shares" if unit == "股" else "observed_volume_hands"
        quote[observed] = tick["volume"]
    timestamp = _tick_datetime(tick)
    if timestamp is not None:
        quote["as_of"] = timestamp.isoformat(timespec="milliseconds" if timestamp.microsecond else "seconds")
    return quote


def _normalize_code(q: str) -> str:
    """6 位代码/完整代码 → 带市场后缀的完整格式；非代码输入返回空（共享实现）"""
    from client.services.data_source import normalize_stock_code
    return normalize_stock_code(q)
