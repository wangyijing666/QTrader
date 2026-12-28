"""ETF 官方公告目录、正文同版证明及历史证据归档。"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from hashlib import sha256
from html import unescape
import json
import re
from typing import Any, Callable
from unicodedata import normalize
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
import httpx
from pymysql import MySQLError
from pypdfium2 import PdfiumError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from client.services import db_pool
from client.services.market_disclosure_sources import Disclosure, parse_szse_rows
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError, check_public_rate_limit, require_public_ready
from client.services.operating_report_pdf import _page_texts

_SSE = "https://www.sse.com.cn"
_SSE_DIRECTORY = _SSE + "/disclosure/fund/announcement/"
_SSE_QUERY = "https://query.sse.com.cn/"
_SZSE = "https://www.szse.cn"
_SZSE_DIRECTORY = _SZSE + "/disclosure/fund/notice/index.html"
_PHFUND = "https://www.phfund.com.cn"
_CHINAAMC = "https://www.chinaamc.com"
_CHA_LIST = "https://fund.chinaamc.com/product/publishGgList.do"
_EFUNDS = "https://www.efunds.com.cn"
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143.0.0.0 Safari/537.36"
_HOSTS = {
    "sse": {"www.sse.com.cn", "static.sse.com.cn"},
    "szse": {"www.szse.cn", "disc.static.szse.cn"},
    "phfund": {"www.phfund.com.cn"},
    "chinaamc": {"www.chinaamc.com", "fund.chinaamc.com"},
    "efunds": {"www.efunds.com.cn", "cdn.efunds.com.cn"},
    "cninfo": {"www.cninfo.com.cn", "static.cninfo.com.cn", "dataclouds.cninfo.com.cn"},
}
_MANAGER_SOURCES = {"鹏华": "phfund", "华夏": "chinaamc", "易方达": "efunds"}
_ETF_CLASSES = "01,02,03,04,06,08,09,31,32,33,34,35,36,37,38"
_ROWS = 25
_ARCHIVE_ERRORS = (MySQLError, PoolTimeout)
_READ_ERRORS = (MarketReadError, httpx.HTTPError, ValueError, TypeError, PdfiumError, UnicodeError)
_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="etf-disclosure")
_CODE = re.compile(r"(?:基金(?:主代码|代码|交易代码)|交易代码|证券代码)[:：]?(\d{6})(?!\d)")
_QUARTER = re.compile(r"(20\d{2})年?第?([一二三四1-4])(?:季度报告|季报)")
_SEMIANNUAL = re.compile(r"(20\d{2})年?(?:中期|半年度|半年)报告")
_ANNUAL = re.compile(r"(20\d{2})(?:年年度报告|年度报告|年年报)")
_REVISION = re.compile(r"更正|修订|补充")
_REPORT_KINDS = frozenset({"quarter", "semiannual", "annual"})
_ALIASES = {
    "588000.SH": ("华夏科创50", "华夏科创板50"),
    "588080.SH": ("易方达科创50", "易方达科创板50"),
    "588410.SH": ("鹏华双创AI", "鹏华科创创业人工智能", "鹏华科创创业AI"),
}

# 对已逐字节核实的交易所报送补充巨潮原文地址，公开日期仍来自本轮真实交易所目录。
_CNINFO_REFERENCES = {
    ("588000.SH", "588000_20241120_3A0F.pdf"): (
        "1221780367", "https://static.cninfo.com.cn/finalpage/2024-11-20/1221780367.PDF",
        "a80f22b4d590c58ef9d2d57c69de64cbc8a6fbdd60cc0642482e95a8dacb3bc8",
    ),
    ("588080.SH", "588080_20261027_ONJN.pdf"): (
        "3bbafc389eb82992010e9792b6756cd8",
        "https://dataclouds.cninfo.com.cn/sjother2/fund/2026/20261026/3bbafc389eb82992010e9792b6756cd8.pdf",
        "85419fe4746538a2b295418f36f8e1be8cdbbf87e0621e21b6d6dc60c0628de1",
    ),
}
_CNINFO_DIGESTS = {url: digest for _, url, digest in _CNINFO_REFERENCES.values()}
_ARCHIVED_VERSION_PROOFS = frozenset({"official", "hash_match", "content_match", "catalog_match", "field_match"})

_DOCUMENTS_SCHEMA = """CREATE TABLE IF NOT EXISTS trade_etf_filing_document (
    symbol VARCHAR(12) NOT NULL,
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME(6) NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    title VARCHAR(300) NOT NULL,
    url VARCHAR(1200) NOT NULL,
    report_kind VARCHAR(24) NOT NULL,
    report_end DATE NULL,
    document_hash CHAR(64) NOT NULL,
    text_sha256 CHAR(64) NOT NULL,
    pages LONGTEXT NOT NULL,
    evidence LONGTEXT NOT NULL,
    PRIMARY KEY (symbol,source,upstream_id,document_hash),
    INDEX idx_etf_filing_document_day (symbol,disclosure_date,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_COVERAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS trade_etf_filing_coverage (
    symbol VARCHAR(12) NOT NULL,
    source VARCHAR(24) NOT NULL,
    covered_from DATE NOT NULL,
    covered_through DATETIME(6) NOT NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    complete TINYINT NOT NULL,
    entries LONGTEXT NOT NULL,
    PRIMARY KEY (symbol,source,covered_from,covered_through,read_at),
    INDEX idx_etf_filing_coverage_time (symbol,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_PRODUCTS_SCHEMA = """CREATE TABLE IF NOT EXISTS trade_etf_product_archive (
    symbol VARCHAR(12) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    product LONGTEXT NOT NULL,
    PRIMARY KEY (symbol,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""


@dataclass(frozen=True)
class EtfFiling:
    """一条正式公告版本及跨官网定位。"""

    versions: tuple[Disclosure, ...]
    kind: str
    report_end: date | None
    revision: str = "original"

    @property
    def article(self) -> Disclosure:
        return self.versions[0]

    @property
    def symbol(self) -> str:
        return self.article.code

    @property
    def title(self) -> str:
        return self.article.title

    @property
    def disclosed_on(self) -> date:
        return self.article.disclosure_date

    @property
    def published_at(self) -> datetime | None:
        observed = [version.published_at for version in self.versions if version.published_at is not None]
        return min((_stamp(value) for value in observed), default=None)


@dataclass(frozen=True)
class EtfFilings:
    """该基金在请求区间内已公开的正式公告及目录查询回执。"""

    filings: tuple[EtfFiling, ...]
    coverage: list[dict[str, Any]]
    attempts: list[dict[str, Any]]
    complete: bool


@dataclass(frozen=True)
class EtfDocument:
    """校验基金身份后读取的逐页正文、摘要及同版证据。"""

    article: Disclosure
    pages: tuple[str, ...]
    document_hash: str
    read_at: datetime
    verification: str
    text_sha256: str
    evidence: dict[str, Any]


_Catalog = Callable[[str, date, date], tuple[list[Disclosure], bool]]


def _now() -> datetime:
    return datetime.now(BEIJING)


def _stamp(value: datetime) -> datetime:
    return value.astimezone(BEIJING) if value.tzinfo else value.replace(tzinfo=BEIJING)


def _wall(value: datetime | None) -> datetime | None:
    return _stamp(value).replace(tzinfo=None) if value else None


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", value))


def _title(value: str) -> str:
    compact = _compact(unescape(re.sub(r"<[^>]*>", "", value)))
    compact = re.sub(r"^\d{6}[_:\-]", "", compact)
    compact = re.sub(r"^[^:]{1,24}:(?=[^:]+交易型开放式)", "", compact)
    return re.sub(r"\(20\d{2}-\d{2}-\d{2}\)$", "", compact)


def _day(value: Any) -> date:
    text = str(value)
    return datetime.strptime(text, "%Y%m%d").date() if re.fullmatch(r"\d{8}", text) else date.fromisoformat(text[:10])


def _published(value: Any, day: date) -> datetime | None:
    text = str(value)
    if not re.search(r"[T ]\d{2}:\d{2}", text):
        return None
    stamp = _stamp(datetime.fromisoformat(text))
    return stamp if stamp.date() == day and stamp.time() != time.min else None


def _report_type(title: str) -> tuple[str, date | None, str] | None:
    title = _title(title)
    if "联接" in title or "提示性公告" in title or title.endswith("摘要"):
        return None
    revision = "original"
    if _REVISION.search(title):
        revision = "correction_notice" if title.endswith(("公告", "说明")) else "replacement"
    if match := _QUARTER.search(title):
        quarter = "一二三四".index(match[2]) + 1 if match[2] in "一二三四" else int(match[2])
        month, day = ((3, 31), (6, 30), (9, 30), (12, 31))[quarter - 1]
        return "quarter", date(int(match[1]), month, day), revision
    if match := _SEMIANNUAL.search(title):
        return "semiannual", date(int(match[1]), 6, 30), revision
    if match := _ANNUAL.search(title):
        return "annual", date(int(match[1]), 12, 31), revision
    if re.search(r"管理费率|托管费率|管理费及托管费|管理费和托管费|调[整低降].{0,32}费率", title):
        return "fee_change", None, "correction_notice" if re.search(r"更正|补充", title) else "original"
    if "产品资料概要" in title or "招募说明书" in title and "基金" in title and "公告" not in title:
        return "product", None, revision
    return None


def _visible(article: Disclosure, cutoff: datetime, observe_current: bool) -> bool:
    if article.disclosure_date > cutoff.date():
        return False
    if article.published_at:
        return _stamp(article.published_at) <= cutoff
    return article.disclosure_date < cutoff.date() or observe_current or cutoff.time() == time.max


def filing_visible(filing: EtfFiling, known_at: datetime, *, observe_current: bool = False) -> bool:
    """按北京时间核查公告能否进入指定时点的历史选版。"""
    cutoff = _stamp(known_at)
    return any(_visible(article, cutoff, observe_current) for article in filing.versions)


def _edition(article: Disclosure) -> tuple[str, date, str]:
    return article.code, article.disclosure_date, _title(article.title)


def _group_filings(articles: list[Disclosure], cutoff: datetime, observe_current: bool,
                   kinds: frozenset[str] | None) -> tuple[EtfFiling, ...]:
    groups: dict[tuple[str, date, str], dict[str, Disclosure]] = defaultdict(dict)
    for article in articles:
        if _visible(article, cutoff, observe_current):
            groups[_edition(article)].setdefault(article.url, article)
    filings = []
    for versions in groups.values():
        grouped = tuple(versions.values())
        mirrors = tuple(reference for article in grouped if (reference := _cninfo_reference(article)))
        grouped += mirrors
        if (info := _report_type(grouped[0].title)) and (kinds is None or info[0] in kinds):
            filings.append(EtfFiling(grouped, *info))
    return tuple(sorted(filings, key=lambda filing: (filing.disclosed_on, filing.title), reverse=True))


def _cninfo_reference(article: Disclosure) -> Disclosure | None:
    anchor = _CNINFO_REFERENCES.get((article.code, article.upstream_id)) if article.source == "sse" else None
    if anchor is None:
        return None
    upstream_id, url, _ = anchor
    return replace(article, source="cninfo", upstream_id=upstream_id, url=url)


def _attempt(source: str, kind: str, status: str, **fields: Any) -> dict[str, Any]:
    return {"source": source, "kind": kind, "status": status, **fields}


def _reason(error: Exception) -> str:
    if isinstance(error, MarketReadError):
        return error.reason
    if isinstance(error, httpx.TimeoutException):
        return "source_timeout"
    if isinstance(error, httpx.HTTPError):
        return "source_unavailable"
    if isinstance(error, PdfiumError):
        return "disclosure_pdf_parse_failed"
    return "disclosure_payload_invalid"


def _response(source: str, client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    require_public_ready(source)
    response = client.request(method, url, **kwargs)
    check_public_rate_limit(source, response.status_code, response.headers.get("Retry-After", ""))
    response.raise_for_status()
    return response


def _pages(read: Callable[[int], tuple[list[dict[str, Any]], int]]) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    for page in range(1, 13):
        batch, total = read(page)
        if not isinstance(batch, list) or type(total) is not int or total < 0 or any(
                not isinstance(item, dict) for item in batch):
            raise MarketReadError("disclosure_payload_invalid")
        rows.extend(batch)
        if len(rows) == total:
            return rows, True
        if len(rows) > total or not batch:
            break
    return rows, False


def _json(response: httpx.Response) -> dict[str, Any]:
    text = response.text.strip().lstrip("\ufeff")
    if text.startswith("etf_callback("):
        text = text.removeprefix("etf_callback(").rstrip(";").removesuffix(")")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise MarketReadError("disclosure_payload_invalid")
    return value


def _paging(page: int, size: int = _ROWS) -> dict[str, str | int]:
    return {
        "isPagination": "true", "pageHelp.pageSize": size, "pageHelp.pageNo": page, "pageHelp.beginPage": page,
        "pageHelp.cacheSize": 1, "pageHelp.endPage": page, "jsonCallBack": "etf_callback",
    }


def _official_url(source: str, url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https" and parsed.hostname in _HOSTS[source]
        and not parsed.username and not parsed.password and parsed.port in (None, 443)
    )


def _entry(source: str, code: str, identifier: Any, title: Any, day: date,
           published_at: datetime | None, url: str) -> Disclosure:
    name = _title(str(title or ""))
    if not name or not identifier or not _official_url(source, url):
        raise MarketReadError("disclosure_payload_invalid")
    return Disclosure(source, str(identifier), code, name, day, published_at, url)


def _sse_filing(row: dict[str, Any], symbol: str) -> Disclosure | None:
    """上交所披露日取独立目录字段，PDF 目录日期只用于定位。"""
    if row.get("SECURITY_CODE") != symbol[:6]:
        return None
    url = urljoin(_SSE, str(row.get("URL", "")))
    filename = urlsplit(url).path.rsplit("/", 1)[-1]
    if not re.fullmatch(rf"{symbol[:6]}_\w+.*\.pdf", filename, re.I):
        raise MarketReadError("disclosure_payload_invalid")
    day = _day(row.get("SSEDATE"))
    return _entry("sse", symbol, row.get("BULLETIN_ID") or filename, row.get("TITLE"), day, None, url)


def _sse_catalog(symbol: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    params = {"sqlId": "COMMON_PL_JJXX_JJGG_NEW_L", "type": "inParams", "SECURITY_CODE": symbol[:6],
              "START_DATE": since.isoformat(), "END_DATE": until.isoformat(), "TITLE": "", "BULLETIN_TYPE": "",
              "DATE_DESC": 1}
    with httpx.Client(timeout=5, headers={"Referer": _SSE_DIRECTORY, "User-Agent": _USER_AGENT}) as client:
        def read(page: int) -> tuple[list[dict[str, Any]], int]:
            data = _json(_response("sse", client, "GET", _SSE_QUERY + "commonQuery.do",
                                   params={**params, **_paging(page)})).get("pageHelp", {})
            return data.get("data"), data.get("total")

        rows, complete = _pages(read)
    entries = [entry for item in rows if (entry := _sse_filing(item, symbol)) and since <= entry.disclosure_date <= until]
    return entries, complete and len(entries) == len(rows)


def _szse_catalog(symbol: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    with httpx.Client(timeout=5, headers={"Referer": _SZSE_DIRECTORY, "User-Agent": _USER_AGENT}) as client:
        def read(page: int) -> tuple[list[dict[str, Any]], int]:
            data = _json(_response("szse", client, "POST", _SZSE + "/api/disc/announcement/annList", json={
                "seDate": [since.isoformat(), until.isoformat()], "channelCode": ["fundinfoNotice_disc"],
                "pageSize": _ROWS, "pageNum": page, "stock": [symbol[:6]],
            }))
            return data.get("data"), data.get("announceCount")

        rows, complete = _pages(read)
    entries = parse_szse_rows(symbol, since, until, rows)
    return [replace(article, title=_title(article.title)) for article in entries], complete


def _phfund_catalog(symbol: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    with httpx.Client(timeout=5, headers={"Referer": _PHFUND + f"/fund/fundDetail?fundCode={symbol[:6]}",
                                          "Origin": _PHFUND, "User-Agent": _USER_AGENT}) as client:
        def read(page: int) -> tuple[list[dict[str, Any]], int]:
            data = _json(_response("phfund", client, "POST", _PHFUND + "/web/fundDetail/getFundNews", json={
                "fundCode": symbol[:6], "pageNo": page, "pageSize": _ROWS, "type": "all", "search": "",
                "startDate": since.strftime("%Y%m%d"), "endDate": until.strftime("%Y%m%d"),
            }))
            if data.get("code") != "CM000000":
                raise MarketReadError("disclosure_payload_invalid")
            payload = data["data"]
            return payload.get("records"), payload.get("total")

        rows, complete = _pages(read)
    out = []
    for row in rows:
        if row.get("fundCode") != symbol[:6]:
            complete = False
            continue
        day = _day(row.get("dataDiclsDate"))
        if not since <= day <= until:
            complete = False
            continue
        out.append(_entry("phfund", symbol, row.get("anncId"), row.get("anncTitle"), day,
                          _published(row.get("releaseTime"), day), str(row.get("previewUrl", ""))))
    return out, complete


def _efunds_catalog(symbol: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    root = _EFUNDS + f"/fund/{symbol[:6]}.shtml"
    with httpx.Client(timeout=5) as client:
        response = _response("efunds", client, "GET", root)
    soup = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
    if not soup.select_one(f'.fundcode[data-fundCode="{symbol[:6]}"]'):
        raise MarketReadError("disclosure_payload_invalid")
    entries = []
    dates = []
    for row in soup.select("tr"):
        date_cell = row.find(lambda tag: tag.name == "td" and re.match(r"^20\d{2}-\d{2}-\d{2}",
                             tag.get_text(strip=True)))
        link = row.select_one('a[href*="/data/bulletin/"]')
        if date_cell is None or link is None:
            continue
        day = _day(date_cell.get_text(strip=True))
        dates.append(day)
        if since <= day <= until:
            url = str(link["href"])
            identifier = date_cell.select_one("span")
            entries.append(_entry("efunds", symbol, identifier.get_text(strip=True) if identifier else url,
                                  link.get_text(strip=True), day, None, url))
    return entries, bool(dates) and min(dates) <= since


def _chinaamc_catalog(symbol: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    query = {"fundcode": symbol[:6], "title": "", "beginDate": since.isoformat(), "endDate": until.isoformat()}
    entries = []
    with httpx.Client(timeout=5) as client:
        for page in range(1, 13):
            response = (_response("chinaamc", client, "GET", _CHA_LIST, params={**query, "isQuery": "true"}) if page == 1
                        else _response("chinaamc", client, "POST", _CHA_LIST, data={**query, "pageIndex": page}))
            soup = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
            if not soup.select_one(f'#queryForm input[name="fundcode"][value="{symbol[:6]}"]'):
                raise MarketReadError("disclosure_payload_invalid")
            for link in soup.select('a[href^="../c/"]'):
                if link.parent is None or link.parent.parent is None:
                    continue
                date_text = link.parent.parent.get_text(" ", strip=True)
                if not (match := re.search(r"(20\d{2}-\d{2}-\d{2})$", date_text)):
                    continue
                day = _day(match[1])
                if since <= day <= until:
                    url = urljoin(_CHINAAMC, str(link["href"]))
                    entries.append(_entry("chinaamc", symbol, urlsplit(url).path.rsplit("/", 1)[-1],
                                          link.get_text(strip=True), day, None, url))
            page_numbers = [int(node.get_text(strip=True)) for node in soup.select('a[onclick*="thisPage"]')
                            if node.get_text(strip=True).isdigit()]
            if not page_numbers or max(page_numbers) <= page:
                return entries, True
    return entries, False



def _catalog_sources(symbol: str) -> tuple[tuple[str, _Catalog], ...]:
    sources: list[tuple[str, _Catalog]] = [("sse", _sse_catalog)] if symbol.endswith(".SH") else [("szse", _szse_catalog)]
    observed = _now()
    products = _live_products(symbol, observed)
    if not products:
        try:
            products = _archived_products(observed, symbol)
        except _ARCHIVE_ERRORS:
            products = []
    manager = products[0]["manager"] if len(products) == 1 else ""
    readers: dict[str, _Catalog] = {"phfund": _phfund_catalog, "chinaamc": _chinaamc_catalog, "efunds": _efunds_catalog}
    for brand, provider in _MANAGER_SOURCES.items():
        if manager.startswith(brand):
            sources.append((provider, readers[provider]))
            break
    return tuple(sources)


def _catalog_window(reader: _Catalog, symbol: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
    """遵守交易所按代码的日期窗口约束，并识别目录重复分页。"""
    articles = []
    complete = True
    start = since
    while start <= until:
        end = min(until, start + timedelta(days=729))
        batch, covered = reader(symbol, start, end)
        articles.extend(batch)
        complete &= covered and len({item.upstream_id for item in batch}) == len(batch)
        start = end + timedelta(days=1)
    return articles, complete


def _coverage(source: str, since: date, through: datetime, observed: datetime, complete: bool,
              **fields: Any) -> dict[str, Any]:
    return {"source": source, "from": since.isoformat(), "through": through.isoformat(),
            "observed_at": observed.isoformat(), "complete": complete, **fields}


def _cutoff(known_at: datetime, source_scope: str, observe_current: bool) -> tuple[datetime, bool]:
    if source_scope not in {"auto", "local"}:
        raise ValueError("ETF 证据来源参数无效")
    return _stamp(known_at), observe_current and source_scope == "auto"


def find_etf_filings(symbol: str, since: date, known_at: datetime, *, source_scope: str = "auto",
                     observe_current: bool = False, kinds: frozenset[str] | None = None) -> EtfFilings:
    """查正式公告目录，保留区间覆盖和失败原因，过滤后交付可见版本。"""
    cutoff, observe_current = _cutoff(known_at, source_scope, observe_current)
    symbol = _symbol(symbol)
    if since > cutoff.date():
        raise ValueError("ETF 公告查询时间区间无效")
    articles: list[Disclosure] = []
    coverage: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    if source_scope == "auto":
        sources = _catalog_sources(symbol)
        tasks = [(name, _POOL.submit(_catalog_window, reader, symbol, since, cutoff.date()))
                 for name, reader in sources]
        for name, task in tasks:
            try:
                items, complete = task.result()
                observed = _now()
                rows = [item for item in items if _report_type(item.title)]
                store = [item for item in rows if _visible(item, cutoff, observe_current)]
                receipt = _coverage(name, since, min(cutoff, observed), observed, complete)
                coverage.append(receipt)
                attempts.append(_attempt(name, "catalog", "ok" if complete else "incomplete", **{
                    key: value for key, value in receipt.items() if key != "source"
                }))
                articles.extend(store)
                try:
                    _archive_catalog(symbol, receipt, store)
                except _ARCHIVE_ERRORS:
                    attempts.append(_attempt("archive", "catalog_write", "failed", reason="archive_unavailable"))
            except _READ_ERRORS as error:
                attempts.append(_attempt(name, "catalog", "failed", reason=_reason(error)))
    if not any(item["complete"] for item in coverage):
        try:
            rows, receipts = _archived_catalog(symbol, since, cutoff, cutoff if source_scope == "local" else _now())
            articles.extend(rows)
            coverage.extend(receipts)
            attempts.append(_attempt("archive", "catalog", "ok" if rows or receipts else "missing"))
        except _ARCHIVE_ERRORS:
            attempts.append(_attempt("archive", "catalog", "failed", reason="archive_unavailable"))
    visible = _group_filings(articles, cutoff, observe_current, kinds)
    return EtfFilings(visible, coverage, attempts, any(item["complete"] for item in coverage))


def _pdf_url(article: Disclosure, client: httpx.Client) -> str:
    if article.source != "chinaamc" or not urlsplit(article.url).path.endswith(".shtml"):
        return article.url
    response = _response(article.source, client, "GET", article.url)
    soup = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
    urls = set()
    for link in soup.select('a[href$=".pdf" i],a[href^="/front/ui/contentcore/resource/download"]'):
        caption = _title(link.get_text(strip=True))
        if urlsplit(str(link["href"])).path == "/front/ui/contentcore/resource/download":
            caption = re.sub(r"^20\d{6}", "", caption).removesuffix(".pdf")
        if caption == _title(article.title):
            urls.add(urljoin(article.url, str(link["href"])))
    if len(urls) != 1:
        raise MarketReadError("disclosure_pdf_unavailable")
    return urls.pop()


def _get_pdf(article: Disclosure) -> tuple[bytes, str] | bytes:
    """沿交易所或管理人正式入口安全读取相同公告的 PDF。"""
    if not _official_url(article.source, article.url):
        raise MarketReadError("disclosure_pdf_host_invalid")
    with httpx.Client(timeout=6, headers={"Referer": str(httpx.URL(article.url)), "User-Agent": _USER_AGENT}) as client:
        url = _pdf_url(article, client)
        for _ in range(3):
            if not _official_url(article.source, url):
                raise MarketReadError("disclosure_pdf_host_invalid")
            require_public_ready(article.source)
            with client.stream("GET", url) as response:
                check_public_rate_limit(article.source, response.status_code, response.headers.get("Retry-After", ""))
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                response.raise_for_status()
                content = bytearray()
                for chunk in response.iter_bytes(65536):
                    content.extend(chunk)
                    if len(content) > 25 * 1024 * 1024:
                        raise MarketReadError("disclosure_pdf_too_large")
                if not content.startswith(b"%PDF-"):
                    raise MarketReadError("disclosure_pdf_invalid")
                return bytes(content), str(response.url)
    raise MarketReadError("disclosure_pdf_unavailable")


def _verify_pages(filing: EtfFiling, article: Disclosure, pages: tuple[str, ...]) -> tuple[str, ...]:
    text = tuple(_compact(page) for page in pages)
    if not text or not any(text):
        raise MarketReadError("disclosure_pdf_parse_failed")
    code_section = "\n".join(text[:10])
    code = article.code[:6]
    if filing.kind in _REPORT_KINDS and filing.revision != "correction_notice":
        if code not in set(_CODE.findall(code_section)):
            raise MarketReadError("filing_fund_identity_mismatch")
        report_end = filing.report_end
        if report_end is None or not re.search(
                rf"{report_end.year}(?:[年/.-])0?{report_end.month}(?:[月/.-])0?{report_end.day}(?:日|\D|$)", text[0]):
            raise MarketReadError("filing_report_period_mismatch")
        name = re.split(r"20\d{2}年", _title(article.title), maxsplit=1)[0]
        if name not in text[0]:
            raise MarketReadError("filing_fund_identity_mismatch")
    elif filing.kind == "product":
        if code not in set(_CODE.findall(code_section)):
            raise MarketReadError("filing_fund_identity_mismatch")
    elif not any(re.search(rf"(?<!\d){code}(?!\d)", normalize("NFKC", page)) for page in pages[:10]):
        name = re.split(r"20\d{2}年", _title(article.title), maxsplit=1)[0]
        if filing.revision != "correction_notice" or not name or name not in text[0]:
            raise MarketReadError("filing_fund_identity_mismatch")
    return text


def _document(filing: EtfFiling, article: Disclosure) -> EtfDocument:
    payload = _get_pdf(article)
    raw, url = payload if isinstance(payload, tuple) else (payload, article.url)
    pages = tuple(_page_texts(raw))
    canonical = _verify_pages(filing, article, pages)
    digest = sha256(raw).hexdigest()
    expected = _CNINFO_DIGESTS.get(article.url)
    if expected and expected != digest:
        raise MarketReadError("edition_reference_hash_mismatch")
    text_digest = sha256("\n".join(canonical).encode("utf-8")).hexdigest()
    observed = _now()
    return EtfDocument(article, pages, digest, observed, "official", text_digest, {
        "symbol": article.code, "source": article.source, "url": url, "catalog_url": article.url,
        "upstream_id": article.upstream_id, "title": article.title, "date": article.disclosure_date.isoformat(),
        "disclosed_on": article.disclosure_date.isoformat(),
        "published_at": _stamp(article.published_at).isoformat() if article.published_at else None,
        "publication_precision": "minute" if article.published_at else "date",
        "publication_source": "sse" if expected else article.source,
        **({"reference_sha256": expected} if expected else {}),
        "observed_at": observed.isoformat(), "document_hash": digest, "text_sha256": text_digest,
        "report_kind": filing.kind, "report_end": filing.report_end.isoformat() if filing.report_end else None,
        "revision": filing.revision,
    })


def _edition_pdf(filing: EtfFiling, articles: tuple[Disclosure, ...],
                 edition_candidates: list[EtfDocument] | None,
                 attempts: list[dict[str, Any]]) -> tuple[EtfDocument | None, bool]:
    tasks = [(article, _POOL.submit(_document, filing, article)) for article in articles]
    loaded = []
    for article, task in tasks:
        try:
            document = task.result()
            loaded.append(document)
            attempts.append(_attempt(article.source, "pdf", "ok", url=document.evidence["url"],
                                     upstream_id=article.upstream_id, document_hash=document.document_hash))
        except _READ_ERRORS as error:
            attempts.append(_attempt(article.source, "pdf", "failed", reason=_reason(error), url=article.url,
                                     upstream_id=article.upstream_id))
    if not loaded:
        return None, False
    first = loaded[0]
    if len(loaded) > 1:
        if len({item.document_hash for item in loaded}) == 1:
            verification = "hash_match"
        elif len({item.text_sha256 for item in loaded}) == 1:
            verification = "content_match"
        else:
            if edition_candidates is None:
                attempts.append(_attempt(first.article.source, "edition", "failed", reason="edition_content_conflict",
                                         versions=[item.evidence for item in loaded]))
                return None, True
            edition_candidates.extend(loaded)
            verification = "edition_review"
            attempts.append(_attempt(first.article.source, "edition", "edition_review",
                                     reason="edition_full_text_differs", versions=[item.evidence for item in loaded]))
    elif first.article != articles[0]:
        if first.article.url in _CNINFO_DIGESTS:
            verification = "hash_match"
        elif (len({article.source for article in articles}) == len(articles)
              and len({_edition(article) for article in articles}) == 1 and filing.revision == "original"):
            verification = "catalog_match"
        else:
            attempts.append(_attempt(first.article.source, "edition", "failed", reason="edition_catalog_conflict"))
            return None, True
    else:
        verification = "official"
    evidence = {**first.evidence, "verification": verification,
                "versions": [item.evidence for item in loaded],
                "catalog_versions": [_entry_dict(article) for article in articles]}
    return EtfDocument(first.article, first.pages, first.document_hash, first.read_at, verification,
                       first.text_sha256, evidence), False


def read_etf_filing(filing: EtfFiling, known_at: datetime, *, source_scope: str = "auto",
                    observe_current: bool = False, attempts: list[dict[str, Any]] | None = None,
                    edition_candidates: list[EtfDocument] | None = None,
                    preferred_text_sha: str | None = None) -> EtfDocument | None:
    """先核对截止，再读官方原件、核同版，最后检查真实归档证据。"""
    cutoff, observe_current = _cutoff(known_at, source_scope, observe_current)
    receipt = attempts if attempts is not None else []
    visible = tuple(article for article in filing.versions if _visible(article, cutoff, observe_current))
    if not visible:
        return None
    eligible_filing = replace(filing, versions=visible)
    if source_scope == "auto":
        if preferred_text_sha:
            try:
                preferred = _archived_document(eligible_filing, _now(), cutoff, observe_current)
            except _ARCHIVE_ERRORS:
                receipt.append(_attempt("archive", "pdf", "failed", reason="archive_unavailable"))
            else:
                if (preferred and preferred.text_sha256 == preferred_text_sha
                        and preferred.evidence.get("original_verification") in _ARCHIVED_VERSION_PROOFS):
                    receipt.append(_attempt("archive", "pdf", "ok", verification=preferred.verification,
                                            url=preferred.evidence["url"], document_hash=preferred.document_hash))
                    return preferred
        document, conflict = _edition_pdf(filing, visible, edition_candidates, receipt)
        if conflict:
            return None
        if document:
            if document.verification != "edition_review":
                try:
                    _archive_document(document)
                except _ARCHIVE_ERRORS:
                    receipt.append(_attempt("archive", "pdf_write", "failed", reason="archive_unavailable"))
            return document
    try:
        archived = _archived_document(eligible_filing, cutoff if source_scope == "local" else _now(), cutoff, observe_current)
    except _ARCHIVE_ERRORS:
        receipt.append(_attempt("archive", "pdf", "failed", reason="archive_unavailable"))
        return None
    if archived is None:
        receipt.append(_attempt("archive", "pdf", "missing"))
        return None
    receipt.append(_attempt("archive", "pdf", "ok", verification=archived.verification, url=archived.evidence["url"],
                            document_hash=archived.document_hash))
    return archived

def _entry_dict(article: Disclosure) -> dict[str, Any]:
    return {"source": article.source, "upstream_id": article.upstream_id, "code": article.code, "title": article.title,
            "disclosure_date": article.disclosure_date.isoformat(),
            "published_at": _stamp(article.published_at).isoformat() if article.published_at else None,
            "url": article.url}


def _from_entry(data: dict[str, Any]) -> Disclosure:
    when = data["published_at"]
    return Disclosure(data["source"], data["upstream_id"], data["code"], data["title"],
                      date.fromisoformat(data["disclosure_date"]), datetime.fromisoformat(when) if when else None,
                      data["url"])


def _archive_query(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    try:
        return db_pool.execute_query(sql, params)
    except MySQLError as error:
        if error.args and error.args[0] == 1146:
            return []
        raise


@lru_cache(maxsize=1)
def _ensure_archive() -> None:
    for schema in (_DOCUMENTS_SCHEMA, _COVERAGE_SCHEMA, _PRODUCTS_SCHEMA):
        db_pool.execute_write(schema)


def _archive_catalog(symbol: str, receipt: dict[str, Any], articles: list[Disclosure]) -> None:
    _ensure_archive()
    db_pool.execute_write("""INSERT IGNORE INTO trade_etf_filing_coverage
        (symbol,source,covered_from,covered_through,read_at,archived_at,complete,entries)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (symbol, receipt["source"], receipt["from"], _wall(datetime.fromisoformat(receipt["through"])),
         _wall(datetime.fromisoformat(receipt["observed_at"])), _wall(_now()), int(receipt["complete"]),
         json.dumps([_entry_dict(article) for article in articles], ensure_ascii=False)))


def _archived_catalog(symbol: str, since: date, cutoff: datetime, bound: datetime,
                      ) -> tuple[list[Disclosure], list[dict[str, Any]]]:
    rows = _archive_query("""SELECT source,covered_from,covered_through,read_at,archived_at,complete,entries
        FROM trade_etf_filing_coverage WHERE symbol=%s AND covered_from<=%s AND covered_through>=%s
        AND read_at<=%s AND archived_at<=%s ORDER BY read_at DESC""",
        (symbol, cutoff.date(), datetime.combine(since, time.min), _wall(bound), _wall(bound)))
    articles: dict[tuple[str, str, date], Disclosure] = {}
    receipts = []
    for row in rows:
        through = _stamp(row["covered_through"])
        complete = bool(row["complete"]) and row["covered_from"] <= since and through >= cutoff
        receipts.append(_coverage("archive", max(since, row["covered_from"]), min(through, cutoff),
                                  _stamp(row["read_at"]), complete, original_source=row["source"],
                                  archived_at=_stamp(row["archived_at"]).isoformat()))
        for item in json.loads(row["entries"]):
            article = _from_entry(item)
            if article.code == symbol and since <= article.disclosure_date <= cutoff.date():
                articles.setdefault((article.source, article.upstream_id, article.disclosure_date), article)
    return list(articles.values()), receipts


def _archive_document(document: EtfDocument) -> None:
    _ensure_archive()
    article, evidence = document.article, document.evidence
    db_pool.execute_write("""INSERT IGNORE INTO trade_etf_filing_document
        (symbol,source,upstream_id,disclosure_date,published_at,read_at,archived_at,title,url,report_kind,
         report_end,document_hash,text_sha256,pages,evidence) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (article.code, article.source, article.upstream_id, article.disclosure_date, _wall(article.published_at),
         _wall(document.read_at), _wall(_now()), article.title, article.url, evidence["report_kind"],
         evidence["report_end"], document.document_hash, document.text_sha256,
         json.dumps(document.pages, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False)))


def archive_etf_verified_document(document: EtfDocument) -> bool:
    """保存域层已逐字段复核的正式原文和双方摘要。"""
    if document.verification != "field_match" or document.evidence.get("verification") != "field_match":
        raise ValueError("ETF 字段复核原文必须携带正式同版回执")
    try:
        _archive_document(document)
    except _ARCHIVE_ERRORS:
        return False
    return True


def _archived_document(filing: EtfFiling, bound: datetime, cutoff: datetime,
                       observe_current: bool) -> EtfDocument | None:
    rows = _archive_query("""SELECT source,upstream_id,title,disclosure_date,published_at,url,document_hash,
        text_sha256,pages,read_at,archived_at,evidence FROM trade_etf_filing_document
        WHERE symbol=%s AND disclosure_date=%s AND report_kind=%s AND title=%s
        AND read_at<=%s AND archived_at<=%s ORDER BY read_at DESC""",
        (filing.symbol, filing.disclosed_on, filing.kind, filing.title, _wall(bound), _wall(bound)))
    official = {(article.source, article.upstream_id) for article in filing.versions}
    documents = []
    for row in rows:
        evidence = json.loads(row["evidence"])
        catalog_versions = {(item["source"], item["upstream_id"]) for item in evidence.get("catalog_versions", [])}
        if not (catalog_versions | {(row["source"], row["upstream_id"])}) & official:
            continue
        article = Disclosure(row["source"], row["upstream_id"], filing.symbol, row["title"], row["disclosure_date"],
                             _stamp(row["published_at"]) if row["published_at"] else None, row["url"])
        if not _visible(article, cutoff, observe_current):
            continue
        documents.append(EtfDocument(article, tuple(json.loads(row["pages"])), row["document_hash"],
                                     _stamp(row["read_at"]), "archived_same_edition", row["text_sha256"], {
            **evidence, "verification": "archived_same_edition", "archived_at": _stamp(row["archived_at"]).isoformat(),
            "original_verification": evidence.get("verification"),
        }))
    if documents and len({document.text_sha256 for document in documents}) == 1:
        return documents[0]
    return None


def _symbol(value: str) -> str:
    text = _compact(value).upper()
    if re.fullmatch(r"[15]\d{5}", text):
        text += ".SH" if text.startswith("5") else ".SZ"
    if not re.fullmatch(r"5\d{5}\.SH|1\d{5}\.SZ", text):
        raise ValueError("ETF 交易代码无效")
    return text


def _keyword(value: str) -> str:
    value = _compact(value).upper().replace("科创板50", "科创50")
    return re.sub(r"ETF|指数基金|交易型开放式|那只|这只|那个|这款|的|[，。,.\-()]", "", value)


def _product(row: dict[str, Any], source: str, observed: str) -> dict[str, Any]:
    code = row.get("fundCode")
    if not isinstance(code, str) or not re.fullmatch(r"[15]\d{5}", code) or not row.get("companyName"):
        raise MarketReadError("source_payload_invalid")
    symbol = _symbol(code)
    short_name = str(row.get("secNameFull") or row.get("fundAbbr") or "")
    if not short_name:
        raise MarketReadError("source_payload_invalid")
    manager = str(row["companyName"])
    index = str(row.get("INDEX_NAME") or "")
    index_code = str(row.get("INDEX_CODE") or "")
    url = (_SSE + "/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=" + code if source == "sse"
           else _SZSE + "/market/product/list/etfList/index.html")
    brand = manager.removesuffix("基金管理有限公司").removesuffix("资产管理有限公司")
    aliases = sorted(set((short_name, brand + (row.get("fundAbbr") or short_name), *_ALIASES.get(symbol, ()))))
    listed = row.get("listingDate")
    return {"symbol": symbol, "name": str(row.get("fundName") or short_name), "manager": manager,
            "short_name": short_name, "index_name": index, "index_code": index_code, "aliases": aliases,
            "listing_date": _day(listed).isoformat() if listed else None, "evidence": {
                "source": source, "url": url, "title": short_name, "symbol": symbol, "observed_at": observed,
            }}


@lru_cache(maxsize=32)
def _sse_products(code: str, refresh_key: str) -> tuple[dict[str, Any], ...]:
    url = _SSE_QUERY + "commonSoaQuery.do"
    params = {"sqlId": "FUND_LIST", "fundCode": code, "fundType": "00", "subClass": _ETF_CLASSES, **_paging(1, 1000)}
    with httpx.Client(timeout=5, headers={"Referer": _SSE + "/assortment/fund/list/", "User-Agent": _USER_AGENT}) as client:
        data = _json(_response("sse", client, "GET", url, params=params)).get("pageHelp", {})
    rows = data.get("data")
    total = data.get("total")
    if not isinstance(rows, list) or not isinstance(total, int):
        raise MarketReadError("source_payload_invalid")
    if len(rows) < total:
        with httpx.Client(timeout=5, headers={"Referer": _SSE + "/assortment/fund/list/", "User-Agent": _USER_AGENT}) as client:
            def read(page: int) -> tuple[list[dict[str, Any]], int]:
                data = _json(_response("sse", client, "GET", url, params={**params, **_paging(page, 250)}))
                return data["pageHelp"]["data"], data["pageHelp"]["total"]

            rows, complete = _pages(read)
        if not complete:
            raise MarketReadError("source_payload_invalid")
    observed = _now().isoformat()
    return tuple(_product(row, "sse", observed) for row in rows if row.get("fundType") == "00")


@lru_cache(maxsize=32)
def _szse_products(query: str, refresh_key: str) -> tuple[dict[str, Any], ...]:
    directory = _SZSE + "/market/product/list/etfList/index.html"
    with httpx.Client(timeout=5, headers={"Referer": directory, "User-Agent": _USER_AGENT}) as client:
        def read(page: int) -> tuple[list[dict[str, Any]], int]:
            response = _response("szse", client, "GET", _SZSE + "/api/report/ShowReport/data", params={
                "SHOWTYPE": "JSON", "CATALOGID": "1945", "TABKEY": "tab1", "PAGENO": page,
                "txtQueryKeyAndJC": query,
            })
            payload = response.json()
            if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
                raise MarketReadError("source_payload_invalid")
            data = payload[0]
            return data.get("data"), data.get("metadata", {}).get("recordcount")

        rows, _ = _pages(read)
    products = []
    observed = _now().isoformat()
    for row in rows:
        code = BeautifulSoup(str(row.get("sys_key", "")), "html.parser").get_text(strip=True)
        name = BeautifulSoup(str(row.get("kzjcurl", "")), "html.parser").get_text(strip=True)
        index = str(row.get("nhzs") or "").strip().split(maxsplit=1)
        item = _product({"fundCode": code, "secNameFull": name, "companyName": row.get("glrmc"),
                         "INDEX_CODE": index[0] if index else "", "INDEX_NAME": index[1] if len(index) > 1 else ""},
                        "szse", observed)
        item["evidence"]["url"] = _SZSE + f"/disclosure/fund/etf/index.html?stock={code}"
        if index == ["399006", "创业板指"]:
            item["index_name"] = "创业板指数"
            item["evidence"]["index_methodology_url"] = "https://www.cnindex.com.cn/docs/gz_399006.pdf#page=1"
        products.append(item)
    return tuple(products)


def _live_products(symbol: str, observed: datetime, keyword: str = "") -> list[dict[str, Any]]:
    refresh_key = observed.replace(minute=observed.minute // 5 * 5, second=0, microsecond=0).isoformat()
    readers = []
    if not symbol.endswith(".SZ"):
        readers.append((_sse_products, symbol[:6]))
    if not symbol.endswith(".SH") and (symbol or keyword):
        readers.append((_szse_products, symbol[:6] if symbol else keyword))
    tasks = [_POOL.submit(read, query, refresh_key) for read, query in readers]
    products = []
    for task in tasks:
        try:
            products.extend(task.result())
        except _READ_ERRORS:
            continue
    return products


def _matched_product(item: dict[str, Any], query: str) -> bool:
    if not query:
        return False
    if re.fullmatch(r"[15]\d{5}(?:\.(?:SH|SZ))?", query):
        return item["symbol"] == _symbol(query)
    if query == "科创50":
        return item["index_code"] == "000688"
    names = (item["name"], item["short_name"], item["index_name"], *item["aliases"])
    return any(query in _keyword(name) for name in names)


def _archive_products(products: list[dict[str, Any]]) -> None:
    if not products:
        return
    _ensure_archive()
    with db_pool.transaction(db_pool.get_conn()) as cursor:
        stamp = _wall(_now())
        cursor.executemany("INSERT IGNORE INTO trade_etf_product_archive (symbol,archived_at,product) VALUES (%s,%s,%s)",
                           [(item["symbol"], stamp, json.dumps(item, ensure_ascii=False)) for item in products])


def _archived_products(known_at: datetime, symbol: str = "") -> list[dict[str, Any]]:
    params = (_wall(known_at), symbol) if symbol else (_wall(known_at),)
    where = "AND symbol=%s" if symbol else ""
    rows = _archive_query(f"""SELECT p.product,p.archived_at FROM trade_etf_product_archive p INNER JOIN
        (SELECT symbol,MAX(archived_at) stamp FROM trade_etf_product_archive
         WHERE archived_at<=%s {where} GROUP BY symbol) q
        ON p.symbol=q.symbol AND p.archived_at=q.stamp""", params)
    products = []
    for row in rows:
        product = json.loads(row["product"])
        product["evidence"]["archived_at"] = _stamp(row["archived_at"]).isoformat()
        products.append(product)
    return products



def find_etf_products(query: str, *, source_scope: str = "auto",
                      known_at: datetime | None = None) -> list[dict[str, Any]]:
    """从正式产品目录查证交易代码、管理人、交易所简称和关联指数。"""
    observed = _now()
    cutoff, _ = _cutoff(known_at or observed, source_scope, False)
    key = _keyword(query)
    if not key:
        return []
    if re.fullmatch(r"[15]\d{5}(?:\.(?:SH|SZ))?", _compact(query).upper()):
        key = _symbol(query)
    symbol = key if re.fullmatch(r"[15]\d{5}\.(?:SH|SZ)", key) else ""
    if not symbol:
        for alias_code, aliases in _ALIASES.items():
            if any(_keyword(alias) == key for alias in aliases):
                symbol = alias_code
                break
    live = _live_products(symbol, observed, key) if source_scope == "auto" else []
    products = [item for item in live if _matched_product(item, key)]
    try:
        if source_scope == "local":
            products = [item for item in _archived_products(cutoff, symbol) if _matched_product(item, key)]
        elif not live and symbol:
            products = [item for item in _archived_products(observed, symbol) if _matched_product(item, key)]
        else:
            _archive_products(products)
    except _ARCHIVE_ERRORS:
        pass
    return products
