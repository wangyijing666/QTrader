"""腾讯和新浪的免费只读报价适配器，媒体刷新时点单列。"""
from __future__ import annotations

import re
from datetime import date, datetime
from math import isfinite
from typing import Any, Callable

from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError, public_response
from client.services.tdx_file_parser import is_a_share

_MARKET_CODE = re.compile(r"(\d{6})\.(SH|SZ)")
_TENCENT_ROW = re.compile(r'(?:^|\n)v_([a-z]{2}\d{6})="([^"]*)";?')
_SINA_ROW = re.compile(r'\bhq_str_([a-z]{2}\d{6})="([^"]*)";?')


def public_symbols(codes: list[str]) -> dict[str, str]:
    """构建已适配沪深证券的网页站点代码。"""
    return {
        market.lower() + symbol: code
        for code in codes
        if (match := _MARKET_CODE.fullmatch(code))
        for symbol, market in [match.groups()]
    }


def _positive(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if isfinite(number) and 0 < number < 1e9 else None


def public_stock_supported(code: str) -> bool:
    """判断标准代码是否对应已接入公开日线的沪深 A 股。"""
    match = _MARKET_CODE.fullmatch(code)
    return bool(match and is_a_share(match[1], match[2].lower()))


def _daily_rows(code: str, start: date, end: date) -> tuple[list[list[str]], bool]:
    """一次取回腾讯声明的证券日线和实际复权口径。"""
    symbol = next(iter(public_symbols([code])), "")
    if not symbol or start > end:
        raise ValueError("公开日线需要已绑定的沪深代码及有效区间")
    response = public_response("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get", 5.0, upstream="tencent",
                               params={"param": f"{symbol},day,{start},{end},500,qfq"})
    payload = response.json()
    data = payload["data"][symbol]
    if payload["code"] != 0 or data["qt"][symbol][2] != code[:6]:
        raise ValueError("日线证券不符")
    adjusted = bool(data.get("qfqday"))
    rows = data["qfqday" if adjusted else "day"]
    if not isinstance(rows, list):
        raise ValueError("缺少日线数组")
    return rows, adjusted


def get_public_daily_closes(code: str, start_date: str, end_date: str) -> dict[str, Any]:
    """按已绑定的沪深证券及日期读取腾讯日收盘，整段保留供应商实际价格口径。"""
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if not _MARKET_CODE.fullmatch(code) or start > end:
        raise ValueError("公开日线需要已绑定的沪深代码及有效区间")
    try:
        rows, adjusted = _daily_rows(code, start, end)
        dates, closes = [], []
        for row in rows:
            day, close = date.fromisoformat(row[0]), _positive(row[2])
            if not start <= day <= end or close is None or (dates and row[0] <= dates[-1]):
                raise ValueError("日线日期或收盘价无效")
            dates.append(day.isoformat())
            closes.append(close)
    except MarketReadError as exc:
        return {"error": "腾讯财经未返回所需的日线。", "reason_code": exc.reason}
    except (KeyError, IndexError, TypeError, ValueError):
        return {"error": "腾讯财经日线的证券、日期或收盘价未通过校验。", "reason_code": "source_invalid_payload"}
    if not dates:
        return {"error": "腾讯财经在该区间没有收盘记录。", "reason_code": "no_daily_closes"}
    return {"data": {"code": code, "source": "腾讯财经", "period": "1d", "dates": dates, "close": closes,
                     "dividend_type": "前复权" if adjusted else "原始点位或价格"}}


def get_public_stock_daily(code: str, start_date: str, end_date: str) -> dict[str, Any]:
    """只读一只沪深 A 股指定区间的前复权日线，成交量沿用上游的手数。"""
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if not public_stock_supported(code) or start > end:
        raise ValueError("公开个股日线需要已绑定的沪深 A 股代码及有效区间")
    try:
        rows, adjusted = _daily_rows(code, start, end)
        if not rows or not adjusted:
            return {"error": "腾讯财经未返回所需的前复权日线。", "reason_code": "no_daily_closes"}
        dates: list[str] = []
        bars: list[tuple[float, float, float, float, float]] = []
        for row in rows:
            day = date.fromisoformat(row[0])
            opening, close, high, low = (_positive(value) for value in row[1:5])
            volume = float(row[5])
            if (not start <= day <= end or (dates and day.isoformat() <= dates[-1])
                    or opening is None or close is None or high is None or low is None
                    or low > min(opening, close) or high < max(opening, close)
                    or not isfinite(volume) or volume < 0):
                raise ValueError("日线日期或量价无效")
            dates.append(day.isoformat())
            bars.append((opening, close, high, low, volume))
    except MarketReadError as exc:
        return {"error": "腾讯财经未返回所需的日线。", "reason_code": exc.reason}
    except (KeyError, IndexError, TypeError, ValueError):
        return {"error": "腾讯财经日线的证券、日期或量价未通过校验。", "reason_code": "source_invalid_payload"}
    columns = dict(zip(("open", "close", "high", "low", "volume"), map(list, zip(*bars)), strict=True))
    return {"data": {"code": code, "source": "腾讯财经", "period": "1d", "dividend_type": "前复权", "volume_unit": "手",
                     "dates": dates, "as_of": dates[-1], **columns}}


def _quote(code: str, name: str, price: str, close: str, opening: str) -> dict[str, Any] | None:
    last = _positive(price)
    if last is None:
        return None
    prev = _positive(close)
    return {
        "code": code, "name": name or code, "last_price": last,
        "last_close": prev, "open": _positive(opening),
        "change": round(last - prev, 6) if prev else None,
        "change_pct": round((last / prev - 1) * 100, 4) if prev else None,
    }


def _mark_reported_time(quote: dict[str, Any], value: str, pattern: str) -> None:
    try:
        reported = datetime.strptime(value, pattern).replace(tzinfo=BEIJING)
    except ValueError:
        return
    quote["source_updated_at"] = reported.isoformat()
    quote["trade_date"] = reported.date().isoformat()


def parse_tencent_quotes(text: str, codes: list[str]) -> dict[str, dict]:
    """保留声明标的、有效价及网页更新时间。"""
    mapping = public_symbols(codes)
    quotes = {}
    for symbol, payload in _TENCENT_ROW.findall(text.strip()):
        fields = payload.split("~")
        if symbol not in mapping or len(fields) <= 30 or fields[2] != symbol[2:]:
            continue
        code = mapping[symbol]
        row = _quote(code, fields[1], fields[3], fields[4], fields[5])
        if row is not None:
            _mark_reported_time(row, fields[30], "%Y%m%d%H%M%S")
            quotes[code] = row
    return quotes


def parse_sina_quotes(text: str, codes: list[str]) -> dict[str, dict]:
    """解析新浪声明的标的及报价，保留上游时间精度。"""
    mapping = public_symbols(codes)
    quotes = {}
    for symbol, payload in _SINA_ROW.findall(text):
        fields = payload.split(",")
        if symbol not in mapping or len(fields) <= 31:
            continue
        code = mapping[symbol]
        row = _quote(code, fields[0], fields[3], fields[2], fields[1])
        if row is not None:
            row["high"], row["low"] = _positive(fields[4]), _positive(fields[5])
            _mark_reported_time(row, f"{fields[30]} {fields[31]}", "%Y-%m-%d %H:%M:%S")
            quotes[code] = row
    return quotes


def _decode_quotes(content: bytes, codes: list[str], pattern: re.Pattern,
                   parse: Callable[[str, list[str]], dict[str, dict]]) -> dict[str, dict]:
    try:
        text = content.decode("gb18030").strip()
    except UnicodeError as error:
        raise MarketReadError("source_payload_invalid") from error
    quotes = parse(text, codes)
    if not quotes:
        symbols = public_symbols(codes)
        declared = [payload for symbol, payload in pattern.findall(text) if symbol in symbols]
        if not declared or any(declared):
            raise MarketReadError("source_payload_invalid")
    return quotes


def tencent_quotes(codes: list[str], timeout: float) -> dict[str, dict]:
    """批取腾讯公开行情。"""
    symbols = public_symbols(codes)
    if not symbols:
        return {}
    response = public_response("https://qt.gtimg.cn/q=" + ",".join(symbols), timeout, upstream="tencent")
    return _decode_quotes(response.content, codes, _TENCENT_ROW, parse_tencent_quotes)


def sina_quotes(codes: list[str], timeout: float) -> dict[str, dict]:
    """批取新浪公开行情。"""
    symbols = public_symbols(codes)
    if not symbols:
        return {}
    response = public_response("https://hq.sinajs.cn/list=" + ",".join(symbols), timeout, upstream="sina",
                               headers={"Referer": "https://finance.sina.com.cn/"})
    return _decode_quotes(response.content, codes, _SINA_ROW, parse_sina_quotes)
