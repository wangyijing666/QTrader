"""巨潮、上交所和深交所公告列表与原文核验。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from html import unescape
import re
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx

from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import (
    MarketReadError, check_public_rate_limit, public_source_excluded, read_public_capability, require_public_ready,
)
from client.services.plan_disclosures import _DISCLOSURE_PATH, _REFERER, read_cninfo_issuer

_PDF_SOURCES = {
    "static.cninfo.com.cn": "cninfo",
    "disc.static.szse.cn": "szse",
    "www.sse.com.cn": "sse",
    "static.sse.com.cn": "sse",
    "star.sse.com.cn": "sse",
}
_ROWS = 25
_SSE_REFERER = "https://www.sse.com.cn/disclosure/listedinfo/announcement/"
_SSE_PDF_HOST = "star.sse.com.cn"
_SSE_PDF = re.compile(
    r"/disclosure/listedinfo/announcement/c/(?:new/)?(\d{4}-\d{2}-\d{2})/(\d{6}_[\w-]+)\.pdf", re.I | re.ASCII,
)


@dataclass(frozen=True)
class Disclosure:
    """一条可以追溯到上游证券、公告日期及 PDF 的索引。"""

    source: str
    upstream_id: str
    code: str
    title: str
    disclosure_date: date
    published_at: datetime | None
    url: str


def _time(value: object, day: date) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(BEIJING).replace(tzinfo=None)
    return stamp if stamp.date() == day and stamp.time() != datetime.min.time() else None


def _date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _entry(source: str, identifier: object, code: str, title: object,
           day: date, published: datetime | None, url: str) -> Disclosure:
    clean = " ".join(unescape(re.sub(r"<[^>]*>", "", str(title or ""))).split())
    parsed = urlparse(url)
    if (not identifier or not clean or parsed.scheme != "https" or parsed.hostname not in _PDF_SOURCES
            or not parsed.path.lower().endswith(".pdf")):
        raise MarketReadError("disclosure_payload_invalid")
    return Disclosure(source, str(identifier)[:180], code, clean[:240], day, published, url)


def _validate_day(day: date | None, since: date, until: date) -> date:
    if day is None or not since <= day <= until:
        raise MarketReadError("disclosure_date_mismatch")
    return day


def parse_cninfo_rows(code: str, since: date, until: date, rows: list[dict]) -> list[Disclosure]:
    """按巨潮标的映射和原文日期校验公告。"""
    out = []
    for row in rows:
        path = str(row.get("adjunctUrl") or "")
        matched = _DISCLOSURE_PATH.fullmatch(path)
        if row.get("secCode") != code[:6] or not matched:
            raise MarketReadError("disclosure_payload_invalid")
        day = _validate_day(_date(matched[1]), since, until)
        stamp = row.get("announcementTime")
        published = None
        if type(stamp) in (int, float):
            try:
                published = _time(datetime.fromtimestamp(stamp / 1000, BEIJING).isoformat(), day)
            except (ValueError, OverflowError, OSError):
                pass
        out.append(_entry("cninfo", row.get("announcementId") or path.rsplit("/", 1)[-1],
                          code, row.get("announcementTitle"), day, published,
                          "https://static.cninfo.com.cn/" + path))
    return out


def parse_szse_rows(code: str, since: date, until: date, rows: list[dict]) -> list[Disclosure]:
    """解析深交所原文索引和实际给出的发布时间。"""
    out = []
    for row in rows:
        codes = row.get("secCode")
        if not isinstance(codes, list) or code[:6] not in codes:
            raise MarketReadError("disclosure_payload_invalid")
        day = _validate_day(_date(row.get("publishTime")), since, until)
        path = str(row.get("attachPath") or "")
        if not path.startswith("/disc/"):
            raise MarketReadError("disclosure_payload_invalid")
        url = "https://disc.static.szse.cn/download" + path
        out.append(_entry("szse", row.get("annId") or row.get("id"), code, row.get("title"),
                          day, _time(row.get("publishTime"), day), url))
    return out


def parse_sse_rows(code: str, since: date, until: date, rows: list[dict]) -> list[Disclosure]:
    """核对上交所证券、标记公开日与正式 PDF，入库时间不作为公开时间。"""
    out = []
    for row in rows:
        path = str(row.get("URL") or "")
        matched = _SSE_PDF.fullmatch(path)
        if (str(row.get("SECURITY_CODE")) != code[:6] or not matched
                or not matched[2].startswith(f"{code[:6]}_")):
            raise MarketReadError("disclosure_payload_invalid")
        day = _validate_day(_date(row.get("SSEDATE") or row.get("SSEDate")), since, until)
        if _date(matched[1]) != day:
            raise MarketReadError("disclosure_date_mismatch")
        timing = row.get("SSETimeStr") or row.get("SSETime")
        published = _time(timing, day)
        if not published and re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", str(timing)):
            published = _time(f"{day}T{timing}", day)
        out.append(_entry("sse", matched[2], code, row.get("TITLE"), day, published, f"https://{_SSE_PDF_HOST}{path}"))
    return out


def _pages(read: Callable[[int], tuple[list, int]]) -> tuple[list[dict], bool]:
    rows = []
    expected = None
    for page in range(1, 13):
        batch, total = read(page)
        if not isinstance(batch, list) or type(total) is not int or total < 0 or any(
                not isinstance(row, dict) for row in batch):
            raise MarketReadError("disclosure_payload_invalid")
        rows.extend(batch)
        if expected is not None and expected != total:
            return rows, False
        expected = total
        if len(rows) >= total:
            return rows, len(rows) == total
        if not batch:
            break
    return rows, False


def _directory_result(entries: list[Disclosure], complete: bool) -> tuple[list[Disclosure], bool]:
    unique = {article.upstream_id: article for article in entries}
    return list(unique.values()), complete and len(unique) == len(entries)


def _json(response: httpx.Response) -> dict:
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise MarketReadError("disclosure_payload_invalid")
    return payload


def fetch_disclosures(source: str, code: str, since: date, until: date, *,
                      official_stock: bool = False) -> tuple[list[Disclosure], bool]:
    """分页查询已核验的公告来源，报告是否覆盖请求区间。"""
    sse_stock = official_stock and source == "sse"
    scope = "stock_disclosures" if sse_stock else "disclosures"
    pdf_scope = "stock_disclosure_pdf" if sse_stock else "disclosure_pdf"
    if public_source_excluded(source, pdf_scope):
        raise MarketReadError("source_excluded", attempted=False)

    def read() -> tuple[list[Disclosure], bool]:
        require_public_ready(source)
        try:
            return _fetch_disclosures(source, code, since, until)
        except httpx.HTTPError as error:
            if isinstance(error, httpx.HTTPStatusError):
                response = error.response
                check_public_rate_limit(source, response.status_code, response.headers.get("Retry-After", ""))
            raise MarketReadError("source_unavailable") from error
        except (ValueError, TypeError) as error:
            raise MarketReadError("disclosure_payload_invalid") from error

    return read_public_capability(source, scope, read)


def fetch_stock_disclosures(source: str, code: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    """按标的查询正式公告目录，对上交所使用经实测的公司公告接口。"""
    return fetch_disclosures(source, code, since, until, official_stock=True)


def _fetch_disclosures(source: str, code: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    with httpx.Client(timeout=5.0) as client:
        if source == "cninfo":
            client.base_url = "https://www.cninfo.com.cn"
            client.headers["Referer"] = _REFERER
            issuer = read_cninfo_issuer(client, code[:6])

            def cn(page: int) -> tuple[list, int]:
                data = _json(client.post("/new/hisAnnouncement/query", data={
                    "pageNum": page, "pageSize": _ROWS, "tabName": "fulltext",
                    "stock": f"{code[:6]},{issuer}", "seDate": f"{since}~{until}",
                }))
                return data.get("announcements") or [], data.get("totalAnnouncement")

            rows, complete = _pages(cn)
            return _directory_result(parse_cninfo_rows(code, since, until, rows), complete)

        if source == "sse" and code.endswith(".SH"):
            client.headers["Referer"] = _SSE_REFERER

            def sh(page: int) -> tuple[list, int]:
                data = _json(client.get("https://query.sse.com.cn/security/stock/queryCompanyBulletin.do", params={
                    "productId": code[:6], "securityType": "0101,120100,020100,020200,120200",
                    "reportType": "ALL", "reportType2": "", "beginDate": since.isoformat(), "endDate": until.isoformat(),
                    "isPagination": "true", "pageHelp.pageNo": page, "pageHelp.pageSize": _ROWS,
                    "pageHelp.cacheSize": 1, "pageHelp.beginPage": page, "pageHelp.endPage": page,
                }))
                paging = data.get("pageHelp")
                if not isinstance(paging, dict) or paging.get("pageNo") != page:
                    raise MarketReadError("disclosure_payload_invalid")
                return data.get("result"), paging.get("total")

            rows, complete = _pages(sh)
            return _directory_result(parse_sse_rows(code, since, until, rows), complete)

        if source == "szse":
            client.headers["Referer"] = "https://www.szse.cn/www/disclosure/listed/notice/index.html"

            def sz(page: int) -> tuple[list, int]:
                data = _json(client.post("https://www.szse.cn/api/disc/announcement/annList", json={
                    "seDate": [since.isoformat(), until.isoformat()], "channelCode": ["listedNotice_disc"],
                    "pageSize": _ROWS, "pageNum": page, "stock": [code[:6]],
                }))
                return data.get("data"), data.get("announceCount")

            rows, complete = _pages(sz)
            return _directory_result(parse_szse_rows(code, since, until, rows), complete)
    raise MarketReadError("source_instrument_unsupported")


def disclosure_hash(url: str) -> str:
    """读取官方 PDF 的实际内容摘要，供跨来源去重。"""
    digest = sha256()
    _verified_pdf(url, digest.update)
    return digest.hexdigest()


def disclosure_pdf(url: str) -> bytes:
    """按公告来源、限流及大小限制读取同一份原文。"""
    content = bytearray()
    _verified_pdf(url, content.extend)
    return bytes(content)


def _verified_pdf(url: str, consume: Callable[[bytes], Any]) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _PDF_SOURCES:
        raise MarketReadError("disclosure_pdf_host_invalid")

    def read() -> None:
        try:
            _read_pdf(url, consume)
        except httpx.HTTPError as error:
            raise MarketReadError("source_unavailable") from error

    source = _PDF_SOURCES[parsed.hostname]
    scope = ("stock_disclosure_pdf" if parsed.hostname == _SSE_PDF_HOST and _SSE_PDF.fullmatch(parsed.path)
             else "disclosure_pdf")
    read_public_capability(source, scope, read)


def _read_pdf(url: str, consume: Callable[[bytes], Any]) -> None:
    with httpx.Client(timeout=6.0) as client:
        for _ in range(3):
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.hostname not in _PDF_SOURCES:
                raise MarketReadError("disclosure_pdf_host_invalid")
            source = _PDF_SOURCES[parsed.hostname]
            scope = ("stock_disclosure_pdf" if parsed.hostname == _SSE_PDF_HOST and _SSE_PDF.fullmatch(parsed.path)
                     else "disclosure_pdf")
            if public_source_excluded(source, scope):
                raise MarketReadError("source_excluded", attempted=False)
            require_public_ready(source)
            headers = {"Referer": _SSE_REFERER} if source == "sse" else {}
            with client.stream("GET", url, headers=headers) as response:
                check_public_rate_limit(source, response.status_code, response.headers.get("Retry-After", ""))
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("Location", ""))
                    continue
                response.raise_for_status()
                total = 0
                for chunk in response.iter_bytes(65536):
                    if total == 0 and not chunk.startswith(b"%PDF-"):
                        raise MarketReadError("disclosure_pdf_invalid")
                    total += len(chunk)
                    if total > 25 * 1024 * 1024:
                        raise MarketReadError("disclosure_pdf_too_large")
                    consume(chunk)
                if total:
                    return
                break
    raise MarketReadError("disclosure_pdf_unavailable")
