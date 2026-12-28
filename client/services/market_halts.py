"""核验深交所公开公告中精确到秒的盘中停复牌区间。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from functools import lru_cache
from html import unescape
import re
from time import monotonic

from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import (
    MarketReadError, public_response, public_source_excluded, read_public_capability, within_read_budget,
)

_BASE = "https://www.szse.cn/disclosure/notice/temp/"
_SCOPE = "intraday_halts"
_LINK = re.compile(r"var curHref\s*=\s*'\./(t(\d{8})_\d+\.html)'")
_BODY = re.compile(r'<div[^>]*id="desContent"[^>]*>(.*?)</div>', re.DOTALL)
_WINDOW = re.compile(
    r"[（(](\d{6})[）)].*?本所自今日(\d{1,2})时(\d{2})分(\d{2})秒起"
    r"[^。]*?实施(?:盘中)?临时停牌[，,]于(\d{1,2})时(\d{2})分(\d{2})秒复牌"
)


@dataclass(frozen=True)
class HaltWindow:
    """证券对应的官方停牌时点、复牌时点和公告原文。"""

    code: str
    start: datetime
    resume: datetime
    url: str


def _html(url: str) -> str:
    """读取官方公开页面，校验文本编码。"""
    response = public_response(url, 0.9, upstream="szse")
    try:
        return response.content.decode("utf-8")
    except UnicodeError as error:
        raise MarketReadError("source_payload_invalid") from error


def _parse_halt(html: str, day: date, url: str) -> HaltWindow:
    """同时核对公告日、证券代码和完整停复牌时间。"""
    body = _BODY.search(html)
    text = re.sub(r"\s+", "", unescape(re.sub(r"<[^>]+>", "", body[1]))) if body else ""
    match = _WINDOW.search(text)
    printed = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", html))
    if not match or f"时间：{day.isoformat()}" not in printed:
        raise MarketReadError("source_payload_invalid")
    try:
        start = datetime.combine(day, time(*(int(value) for value in match.groups()[1:4])), BEIJING)
        resume = datetime.combine(day, time(*(int(value) for value in match.groups()[4:7])), BEIJING)
    except ValueError as error:
        raise MarketReadError("source_payload_invalid") from error
    if start >= resume:
        raise MarketReadError("source_payload_invalid")
    return HaltWindow(f"{match[1]}.SZ", start, resume, url)


@lru_cache(maxsize=32)
def _read_szse_day(day: date, _cache_bucket: int) -> tuple[HaltWindow, ...]:
    """复用两分钟内已核验的公告。旧日仅采用近期索引中的已确认记录。"""
    def fetch() -> tuple[HaltWindow, ...]:
        links = list(dict.fromkeys(_LINK.findall(_html(_BASE + "index.html"))))
        if not links:
            raise MarketReadError("source_payload_invalid")
        expected = day.strftime("%Y%m%d")
        urls = (_BASE + file for file, stamp in links if stamp == expected)
        return tuple(_parse_halt(_html(url), day, url) for url in urls)

    return read_public_capability("szse", _SCOPE, fetch)


def read_szse_halts(code: str, day: date, timeout: float) -> tuple[HaltWindow, ...]:
    """在请求预算内返回同一证券和交易日的已核验临时停牌。"""
    if public_source_excluded("szse", _SCOPE):
        raise MarketReadError("source_excluded", attempted=False)
    windows = within_read_budget(lambda: _read_szse_day(day, int(monotonic() // 120)), timeout)
    if public_source_excluded("szse", _SCOPE):
        raise MarketReadError("source_excluded", attempted=False)
    return tuple(window for window in windows if window.code == code)
