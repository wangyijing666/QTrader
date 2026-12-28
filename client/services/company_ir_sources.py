"""机构调研正式目录、历史公开边界和同版原文取证。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
from hashlib import sha256
import re
from typing import Any, Literal
from unicodedata import normalize
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import httpx
from pypdfium2 import PdfiumError

from client.services import db_pool
from client.services.company_event_contract import EventDocument, EventRead
from client.services.company_event_sources import (
    _ARCHIVE_ERRORS, _PDF_POOL, _archive_query, _attempt, _coverage, _covered, _ensure_archive, _identity, _local_stamp,
    _now, _read_archive, _stamp, _title, _write_archive,
)
from client.services.market_disclosure_sources import Disclosure, _pages, disclosure_pdf, fetch_stock_disclosures
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import (
    MarketReadError, check_public_rate_limit, read_public_capability, require_public_ready,
)
from client.services.operating_report_pdf import _page_texts
from client.services.plan_disclosures import _DISCLOSURE_PATH, _REFERER, read_cninfo_issuer

Precision = Literal["second", "minute", "date"]
Variant = Literal["record", "notice", "amendment", "withdrawal"]
_Receipt = dict[str, Any]
_Key = tuple[str, str]
_ARCHIVE_TYPE = "ir_activity"
_CNINFO = "https://www.cninfo.com.cn"
_SZ_IR = "https://irm.cninfo.com.cn"
_SH_IR = "https://sns.sseinfo.com"
_SINA = "https://vip.stock.finance.sina.com.cn"
_USER_AGENT = "Mozilla/5.0"
_RECORD = re.compile(r"(?:投资者关系活动|投资者(?:调研|交流|接待)活动?|机构(?:投资者)?(?:调研|交流|接待)|调研活动)"
                     r"(?:情况)?(?:记录(?:表)?|纪要)|(?:业绩说明会|分析师会议|路演)(?:活动)?纪要")
_NOTICE = re.compile(r"(?:关于|预告|通知|活动的公告).*(?:业绩说明会|电话交流会|电话会议|投资者交流会|网上集体接待日|路演)"
                     r"|(?:业绩说明会|投资者交流会|网上集体接待日|路演).*(?:预告|通知|活动的公告)")
_WITHDRAWAL = re.compile(r"撤回|撤销|作废")
_AMENDMENT = re.compile(r"更正|修订|补充|更新")
_SECURITY_CODE = re.compile(r"(?:证券|股票|公司)代码:?(\d{6})(?!\d)")
_MARKETS = {
    "szse": "https://www.szse.cn/disclosure/listed/notice/index.html",
    "sse": "https://www.sse.com.cn/disclosure/listedinfo/announcement/",
}
_PDF_READERS = {
    "sns.sseinfo.com": ("sse_ir", "/resources/images/upload/"),
    "file.finance.sina.com.cn": ("sina", "/"),
}
_IR_CATALOG_SCHEMA = """CREATE TABLE IF NOT EXISTS trade_company_ir_catalog (
    stock_code VARCHAR(24) NOT NULL,
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME(6) NULL,
    precision_level VARCHAR(8) NOT NULL,
    variant VARCHAR(16) NOT NULL,
    title VARCHAR(240) NOT NULL,
    url VARCHAR(700) NOT NULL,
    directory_url VARCHAR(700) NOT NULL,
    actual_url VARCHAR(700) NULL,
    linked_id VARCHAR(210) NULL,
    edition_of VARCHAR(210) NULL,
    observed_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    PRIMARY KEY (stock_code,source,upstream_id,disclosure_date),
    INDEX idx_company_ir_day (stock_code,disclosure_date,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""


@dataclass(frozen=True)
class IrDisclosure(Disclosure):
    """保留活动的正式发布证据、精度、版本关系及实际读取地址。"""

    precision: Precision = "date"
    directory_url: str = ""
    actual_url: str | None = None
    archived_at: datetime | None = None
    observed_at: datetime | None = None
    linked_id: str | None = None
    variant: Variant = "record"
    edition_of: str | None = None


@dataclass(frozen=True)
class IrDocument(EventDocument):
    """正式调研正文随原文一起保留目录证据。"""

    article: IrDisclosure


@dataclass(frozen=True)
class IrRead(EventRead):
    """活动目录、原文和事前排期独立保存，禁止把预告解释为已发生的调研。"""

    notices: tuple[IrDisclosure, ...] = ()
    records: tuple[IrDisclosure, ...] = ()
    notice_documents: tuple[IrDocument, ...] = ()
    leads: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class IrArchive:
    """历史上已经留存的目录、正文、覆盖与正式摘要。"""

    records: tuple[IrDisclosure, ...] = ()
    documents: tuple[EventDocument, ...] = ()
    coverage: tuple[_Receipt, ...] = ()
    hashes: dict[_Key, set[str]] = field(default_factory=dict)
    official_hashes: dict[tuple[str, str, date, str], set[str]] = field(default_factory=dict)


def _precision(article: Disclosure) -> Precision:
    if article.published_at is None or _stamp(article.published_at).time() == time.min:
        return "date"
    return article.precision if isinstance(article, IrDisclosure) else "second"


def ir_public_boundary(article: Disclosure) -> datetime:
    """把日、分、秒精度分别变成可确认已经公开的北京时间。"""
    precision = _precision(article)
    if precision == "date" or article.published_at is None:
        return datetime.combine(article.disclosure_date, time.max, BEIJING)
    published = _stamp(article.published_at)
    return published + timedelta(minutes=1) if precision == "minute" else published


def ir_visible(article: Disclosure, cutoff: datetime, *, explicit_cutoff: bool,
               observed_at: datetime | None = None) -> bool:
    """当前在线已见可用本轮首见时刻，历史查询统一使用正式公开边界。"""
    cutoff = _stamp(cutoff)
    if ir_public_boundary(article) <= cutoff:
        return True
    observed = observed_at or getattr(article, "observed_at", None)
    if explicit_cutoff or _precision(article) == "second" or observed is None:
        return False
    if article.published_at and _stamp(article.published_at).time() != time.min:
        if _stamp(article.published_at) > _stamp(observed):
            return False
    return article.disclosure_date <= cutoff.date() and _stamp(observed) <= cutoff


def _variant(title: str) -> Variant | None:
    compact = _title(title)
    if _RECORD.search(compact):
        if _WITHDRAWAL.search(compact):
            return "withdrawal"
        return "amendment" if _AMENDMENT.search(compact) else "record"
    return "notice" if _NOTICE.search(compact) else None


def _key(article: Disclosure) -> _Key:
    return article.source, article.upstream_id


def _network(client: httpx.Client, url: str, source: str, *, params: dict[str, Any] | None = None,
             method: str = "GET", data: dict[str, Any] | None = None) -> httpx.Response:
    """执行只读公开目录请求并记录该上游限流。"""
    require_public_ready(source)
    try:
        response = client.request(method, url, params=params, data=data)
        check_public_rate_limit(source, response.status_code, response.headers.get("Retry-After", ""))
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise MarketReadError("source_unavailable") from error
    return response


def _html_client(referer: str) -> httpx.Client:
    return httpx.Client(timeout=5, headers={"Referer": referer, "User-Agent": _USER_AGENT})


def _pdf_bytes(url: str) -> bytes:
    """使用既有官方 PDF 读取器或已准入的专用原文域名。"""
    parsed = urlsplit(url)
    if parsed.hostname not in _PDF_READERS:
        return disclosure_pdf(url)
    source, prefix = _PDF_READERS[parsed.hostname]
    if (parsed.scheme != "https" or parsed.netloc != parsed.hostname or not parsed.path.startswith(prefix)
            or not parsed.path.lower().endswith(".pdf")):
        raise MarketReadError("disclosure_pdf_host_invalid")

    def read() -> bytes:
        require_public_ready(source)
        try:
            with _html_client(f"https://{parsed.hostname}/") as client, client.stream("GET", url) as response:
                check_public_rate_limit(source, response.status_code, response.headers.get("Retry-After", ""))
                response.raise_for_status()
                content = bytearray()
                for block in response.iter_bytes(65536):
                    content.extend(block)
                    if len(content) > 25 * 1024 * 1024:
                        raise MarketReadError("disclosure_pdf_too_large")
        except httpx.HTTPError as error:
            raise MarketReadError("source_unavailable") from error
        if not content.startswith(b"%PDF-"):
            raise MarketReadError("disclosure_pdf_invalid")
        return bytes(content)

    return read_public_capability(source, "ir_pdf", read)


def _from_market(article: Disclosure, variant: Variant) -> IrDisclosure:
    return IrDisclosure(article.source, article.upstream_id, article.code, article.title, article.disclosure_date,
                        article.published_at, article.url, precision=_precision(article),
                        directory_url=_MARKETS[article.source], variant=variant)



def _cninfo_ir_records(symbol: str, since: date, until: date, rows: list[dict]) -> tuple[list[IrDisclosure], bool]:
    """用巨潮明示公布时间给活动定日，附件路径只用于定位文件。"""
    found: list[IrDisclosure] = []
    calibrated = True
    for row in rows:
        title = " ".join(BeautifulSoup(str(row.get("announcementTitle") or ""), "html.parser").stripped_strings)
        variant = _variant(title)
        if not variant:
            continue
        path = str(row.get("adjunctUrl") or "")
        identifier = str(row.get("announcementId") or "")
        if row.get("secCode") != symbol[:6] or not _DISCLOSURE_PATH.fullmatch(path) or not identifier.isdigit():
            raise MarketReadError("disclosure_payload_invalid")
        try:
            stamp = datetime.fromtimestamp(int(row["announcementTime"]) / 1000, BEIJING)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            calibrated = False
            continue
        if not since <= stamp.date() <= until:
            calibrated = False
            continue
        published = None if stamp.time() == time.min else stamp
        found.append(IrDisclosure("cninfo", identifier, symbol, title[:240], stamp.date(), published,
                                  f"https://static.cninfo.com.cn/{path}",
                                  precision="second" if published else "date",
                                  directory_url=_REFERER, variant=variant))
    return found, calibrated


def _cninfo_catalog(symbol: str, since: date, until: date) -> tuple[list[IrDisclosure], bool]:
    """复用巨潮标的解析与分页，并读取正式活动公开字段。"""
    with _html_client(_REFERER) as client:
        client.base_url = _CNINFO
        try:
            require_public_ready("cninfo")
            issuer = read_cninfo_issuer(client, symbol[:6])
        except (httpx.HTTPError, ValueError) as error:
            raise MarketReadError("source_unavailable") from error

        def page(number: int) -> tuple[list[dict], int]:
            response = _network(client, f"{_CNINFO}/new/hisAnnouncement/query", "cninfo", method="POST", data={
                "pageNum": number, "pageSize": 25, "tabName": "fulltext",
                "stock": f"{symbol[:6]},{issuer}", "seDate": f"{since}~{until}",
            })
            try:
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError
                return payload.get("announcements") or [], payload["totalAnnouncement"]
            except (KeyError, ValueError) as error:
                raise MarketReadError("disclosure_payload_invalid") from error

        rows, complete = _pages(page)
    found, calibrated = _cninfo_ir_records(symbol, since, until, rows)
    return found, complete and calibrated


def _szse_catalog(symbol: str, since: date, until: date) -> tuple[list[IrDisclosure], bool]:
    """深交所互动易调研专栏按发行人和正式时间检索。"""
    endpoint = f"{_SZ_IR}/newircs/company/investorRelations"
    with _html_client(_SZ_IR + "/") as client:
        lookup = _network(client, f"{_SZ_IR}/newircs/index/queryKeyboardInfo", "szse_ir", method="POST",
                          data={"keyWord": symbol[:6]})
        try:
            payload = lookup.json()
            companies = payload["data"]
            if payload.get("statusCode") != 200 or not isinstance(companies, list):
                raise ValueError
            identifiers = {str(a["secid"]) for a in companies if isinstance(a, dict)
                           and a.get("stockCode") == symbol[:6] and a.get("stockType") == "S"}
            if len(identifiers) != 1 or not next(iter(identifiers)).isdigit():
                raise ValueError
            issuer = identifiers.pop()
        except (KeyError, TypeError, ValueError) as error:
            raise MarketReadError("disclosure_payload_invalid") from error

        def page(number: int) -> tuple[list[dict], int]:
            result = _network(client, endpoint, "szse_ir", method="POST", params={
                "orgId": issuer, "stockcode": symbol[:6], "pageNum": number, "pageSize": 25, "keyWord": "",
                "startDay": f"{since} 00:00:00", "endDay": f"{until} 23:59:59",
            })
            try:
                payload = result.json()
                if not isinstance(payload, dict) or payload.get("pageNo") != number:
                    raise ValueError
                return payload["rows"], payload["total"]
            except (KeyError, ValueError) as error:
                raise MarketReadError("disclosure_payload_invalid") from error

        rows, complete = _pages(page)
    found: list[IrDisclosure] = []
    for row in rows:
        path = str(row.get("attachmentUrl") or "")
        identifier = str(row.get("indexId") or "")
        link = _DISCLOSURE_PATH.fullmatch(path)
        if row.get("stockCode") != symbol[:6] or row.get("contentType") != 4 or not link or not identifier.isdigit():
            raise MarketReadError("disclosure_payload_invalid")
        try:
            stamp = datetime.fromtimestamp(int(row["pubDate"]) / 1000, BEIJING)
        except (KeyError, ValueError, TypeError, OverflowError, OSError) as error:
            raise MarketReadError("disclosure_payload_invalid") from error
        if not since <= stamp.date() <= until:
            raise MarketReadError("disclosure_date_mismatch")
        title = " ".join(BeautifulSoup(str(row.get("mainContent") or ""), "html.parser").stripped_strings)
        variant = _variant(title)
        if not variant:
            complete = False
            continue
        if short_name := str(row.get("companyShortName") or "").strip():
            title = f"{short_name}：{title}"
        original = path.rsplit("/", 1)[-1].split(".")[0]
        same_filing = f"cninfo:{original}" if str(row.get("attachedId")) == original else None
        published = None if stamp.time() == time.min else stamp
        found.append(IrDisclosure(
            "szse_ir", identifier, symbol, title[:240], stamp.date(), published,
            f"https://static.cninfo.com.cn/{path}", precision="second" if published else "date",
            directory_url=f"{_SZ_IR}/ircs/company/companyDetail?stockcode={symbol[:6]}&orgId={issuer}",
            edition_of=same_filing, variant=variant,
        ))
    return found, complete


_SH_ABSOLUTE = re.compile(
    r"(\d{4})[年-](\d{1,2})[月-](\d{1,2})日?(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?"
)
_SH_RELATIVE = re.compile(r"(今天|昨天|前天)\s+(\d{2}):(\d{2})")
_SH_COMPANY_CODE = re.compile(r"""var stockCode\s*=\s*['"](\d{6})['"]""")
_SH_COMPANY_UID = re.compile(r"ajax/userfeeds\.do\?typeCode=company[^'\"]*\buid=(\d+)")
_SH_FEED_ID = re.compile(r"item-(\d+)")


def _feed_time(value: str, server_day: date | None) -> tuple[date, datetime | None, Precision]:
    """使用上证e互动页面展示的发帖时间，保留原始精度。"""
    if match := _SH_ABSOLUTE.fullmatch(value.strip()):
        year, month, day, hour, minute, second = match.groups()
        try:
            official_day = date(int(year), int(month), int(day))
            if hour is None or (hour == minute == "00" and second in (None, "00")):
                return official_day, None, "date"
            stamp = datetime.combine(official_day, time(int(hour), int(minute), int(second or 0)), BEIJING)
            return official_day, stamp, "second" if second is not None else "minute"
        except ValueError as error:
            raise MarketReadError("disclosure_date_mismatch") from error
    if server_day and (relative := _SH_RELATIVE.fullmatch(value.strip())):
        label, hour, minute = relative.groups()
        day = server_day - timedelta(days=("今天", "昨天", "前天").index(label))
        try:
            if hour == minute == "00":
                return day, None, "date"
            return day, datetime.combine(day, time(int(hour), int(minute)), BEIJING), "minute"
        except ValueError as error:
            raise MarketReadError("disclosure_date_mismatch") from error
    raise MarketReadError("disclosure_date_mismatch")


def _server_day(response: httpx.Response) -> date | None:
    stamp = response.headers.get("Date")
    if not stamp:
        return None
    try:
        parsed = parsedate_to_datetime(stamp).astimezone(BEIJING)
    except (TypeError, ValueError, OverflowError):
        return None
    # 公开页面可能经过缓存，只使用服务器当前返回头可靠指向的当日。
    today = _now().date()
    return parsed.date() if parsed.date() == today else None


def _sse_catalog(symbol: str, since: date, until: date) -> tuple[list[IrDisclosure], bool]:
    """查证沪市证券与公司发布账号的绑定，再按发布栏目定位正式附件。"""
    with _html_client(_SH_IR + "/") as client:
        company = _network(client, f"{_SH_IR}/company.do", "sse_ir", params={"stockcode": symbol[:6]})
        codes = set(_SH_COMPANY_CODE.findall(company.text))
        uids = set(_SH_COMPANY_UID.findall(company.text))
        if codes != {symbol[:6]} or len(uids) != 1:
            raise MarketReadError("disclosure_payload_invalid")
        uid = uids.pop()
        found: list[IrDisclosure] = []
        calibrated = True
        last_day: date | None = None
        for page in range(1, 13):
            response = _network(client, f"{_SH_IR}/ajax/userfeeds.do", "sse_ir", params={
                "typeCode": "company", "type": 30, "uid": uid, "pageSize": 10, "page": page,
            })
            soup = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
            items = soup.select(".m_feed_item")
            if not items:
                if "暂时没有上市公司发布" not in soup.get_text(strip=True):
                    raise MarketReadError("disclosure_payload_invalid")
                break
            rel_day = _server_day(response)
            for item in items:
                identity = _SH_FEED_ID.fullmatch(str(item.get("id") or ""))
                issuer = item.select_one(".m_feed_face a[uid]")
                avatar = item.select_one(".m_feed_face img[src]")
                if not identity or not issuer or issuer.get("uid") != uid or not avatar:
                    raise MarketReadError("disclosure_payload_invalid")
                if not str(avatar["src"]).replace("\\", "/").endswith(f"/company/{symbol[:6]}.png"):
                    raise MarketReadError("disclosure_payload_invalid")
                marker = item.select_one(".m_feed_from span")
                if marker is None:
                    calibrated = False
                    continue
                try:
                    day, published, precision = _feed_time(marker.get_text(" ", strip=True), rel_day)
                except MarketReadError:
                    calibrated = False
                    continue
                if last_day is not None and day > last_day:
                    calibrated = False
                last_day = day
                if day < since and calibrated:
                    return found, True
                if not since <= day <= until:
                    continue
                text = item.select_one(".m_feed_txt")
                if text is None:
                    calibrated = False
                    continue
                named = [a for a in text.select("a[href]") if _variant(a.get_text(" ", strip=True))]
                attachments = named or (text.select("a[href]") if _variant(text.get_text(" ", strip=True)) else [])
                for index, link in enumerate(attachments, 1):
                    title = link.get_text(" ", strip=True).removesuffix(".pdf").removesuffix(".PDF")
                    variant = _variant(title) or _variant(text.get_text(" ", strip=True))
                    url = urljoin(_SH_IR, str(link["href"]))
                    parsed = urlsplit(url)
                    if (not variant or parsed.scheme != "https" or parsed.netloc != "sns.sseinfo.com"
                            or not parsed.path.startswith("/resources/images/upload/")
                            or not parsed.path.lower().endswith(".pdf")):
                        calibrated = False
                        continue
                    found.append(IrDisclosure("sse_ir", f"{identity[1]}:{index}", symbol, title[:240],
                                              day, published, url, precision=precision,
                                              directory_url=str(response.url), variant=variant))
        # 栏目仅提供近期发布，空白页以前的历史范围没有独立覆盖证据。
        return found, False


def _fetch_catalog(source: str, symbol: str, since: date, until: date) -> tuple[list[IrDisclosure], bool]:
    """统一调研专项与普通公告源的逐页读取入口。"""
    if source == "cninfo":
        return read_public_capability(source, "ir_directory", lambda: _cninfo_catalog(symbol, since, until))
    if source == "szse_ir":
        return read_public_capability(source, "ir_directory", lambda: _szse_catalog(symbol, since, until))
    if source == "sse_ir":
        return read_public_capability(source, "ir_directory", lambda: _sse_catalog(symbol, since, until))
    ordinary, complete = fetch_stock_disclosures(source, symbol, since, until)
    return [_from_market(row, variant) for row in ordinary if (variant := _variant(row.title))], complete


def _sina_candidates(symbol: str, since: date, until: date) -> list[tuple[date, str, str]]:
    """只把新浪个股公告当作 PDF 定位线索，日期不赋予正式公开证据。"""
    rows: list[tuple[date, str, str]] = []
    latest_page = ""
    with _html_client(_SINA + "/") as client:
        for page in range(1, 9):
            response = _network(client, f"{_SINA}/corp/view/vCB_AllBulletin.php", "sina",
                                params={"stockid": symbol[:6], "Page": page})
            soup = BeautifulSoup(response.content, "html.parser")
            links = soup.select('a[href^="/corp/view/vCB_AllBulletinDetail.php?"]')
            key = str(links[0].get("href")) if links else ""
            if not key or key == latest_page:
                break
            latest_page = key
            oldest = until
            for link in links:
                url = urljoin(_SINA, str(link["href"]))
                params = parse_qs(urlsplit(url).query)
                day_text = str(link.previous_sibling or "").strip()
                match = re.search(r"(\d{4}-\d{2}-\d{2})\s*$", day_text)
                if params.get("stockid") != [symbol[:6]] or not match:
                    continue
                try:
                    day = date.fromisoformat(match[1])
                except ValueError as error:
                    raise MarketReadError("disclosure_date_mismatch") from error
                oldest = min(oldest, day)
                title = link.get_text(" ", strip=True)
                if since <= day <= until and _variant(title):
                    rows.append((day, title, url))
            if oldest < since:
                break
    return rows


def _find_sina_mirrors(article: IrDisclosure) -> list[str]:
    """按正式标的日期定位待校验的同版镜像地址。"""
    rows = read_public_capability(
        "sina", "ir_mirror_directory",
        lambda: _sina_candidates(article.code, article.disclosure_date, article.disclosure_date),
    )
    links = [url for _, title, url in rows if _title(title) == _title(article.title)]
    found: list[str] = []
    with _html_client(_SINA + "/") as client:
        for link in links:
            response = _network(client, link, "sina")
            soup = BeautifulSoup(response.content, "html.parser")
            identifier = parse_qs(urlsplit(link).query).get("id", [""])[0]
            for element in soup.select('a[href*="file.finance.sina.com.cn"]'):
                parsed = urlsplit(str(element["href"]))
                if (parsed.netloc == "file.finance.sina.com.cn" and identifier.isdigit()
                        and parsed.path.lower().endswith(f"/{identifier}.pdf")):
                    found.append(urlunsplit(("https", parsed.netloc, parsed.path, "", "")))
    return list(dict.fromkeys(found))


def _ir_document(document: EventDocument, article: IrDisclosure) -> IrDocument:
    return IrDocument(article, document.pages, document.document_hash, document.read_at, document.verification)


@lru_cache(maxsize=1)
def _ensure_ir_catalog() -> None:
    """复用普通公告的正文归档，仅补充活动专项目录的版本证据。"""
    _ensure_archive()
    db_pool.execute_write(_IR_CATALOG_SCHEMA)


def _read_ir_archive(symbol: str, since: date, cutoff: datetime, held_at: datetime, *,
                     explicit_cutoff: bool, local_only: bool) -> IrArchive:
    """还原已留存的目录元数据与原文，并保持严格本地的归档时点限制。"""
    if not local_only:
        _ensure_ir_catalog()
    stamp = _local_stamp(held_at)
    rows = _archive_query("""SELECT source,upstream_id,disclosure_date,published_at,precision_level,variant,title,url,
            directory_url,actual_url,linked_id,edition_of,observed_at,archived_at
            FROM trade_company_ir_catalog WHERE stock_code=%s AND disclosure_date BETWEEN %s AND %s
            AND observed_at<=%s AND archived_at<=%s""", (symbol, since, cutoff.date(), stamp, stamp))
    records = tuple(
        IrDisclosure(row["source"], row["upstream_id"], symbol, row["title"], row["disclosure_date"],
                     row["published_at"], row["url"], row["precision_level"], row["directory_url"],
                     row["actual_url"], _stamp(row["archived_at"]), _stamp(row["observed_at"]),
                     row["linked_id"], row["variant"], row["edition_of"])
        for row in rows
    )
    by_key = {_key(a): a for a in records}
    documents, covered, official_hashes = _read_archive(
        symbol, _ARCHIVE_TYPE, False, since, cutoff, held_at, local_only, explicit_cutoff,
    )
    documents = [
        _ir_document(doc, article)
        for doc in documents
        if (article := by_key.get(_key(doc.article))) is not None and article.url == doc.article.url
        and article.disclosure_date == doc.article.disclosure_date
    ]
    return IrArchive(records, tuple(documents),
                     tuple(c | {"category": "activity"} for c in covered), official_hashes=official_hashes)


def _write_ir_archive(symbol: str, records: list[IrDisclosure], documents: list[IrDocument],
                      coverage: list[_Receipt]) -> None:
    """保存正式目录，即使当次附件不可读也可按留存时点回看。"""
    if not (records or documents or coverage):
        return
    _ensure_ir_catalog()
    if records:
        archived_at = _local_stamp(_now())
        used_urls = {_key(doc.article): doc.article.actual_url for doc in documents}
        with db_pool.transaction(db_pool.get_conn()) as cursor:
            cursor.executemany("""INSERT INTO trade_company_ir_catalog
                (stock_code, source, upstream_id, disclosure_date, published_at, precision_level,
                 variant, title, url, directory_url, actual_url, linked_id, edition_of, observed_at, archived_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE actual_url=COALESCE(actual_url, VALUES(actual_url))""", [
                    (symbol, a.source, a.upstream_id, a.disclosure_date, _local_stamp(a.published_at),
                     _precision(a), a.variant, a.title, a.url, a.directory_url, used_urls.get(_key(a)),
                     a.linked_id, a.edition_of, _local_stamp(a.observed_at) or archived_at, archived_at)
                    for a in records
                ])
    _write_archive(symbol, _ARCHIVE_TYPE, False, list(documents), coverage)


def _catalog(source: str, symbol: str, since: date, cutoff: datetime, *, explicit_cutoff: bool,
             attempts: list[_Receipt], coverage: list[_Receipt]) -> list[IrDisclosure]:
    """按证券、窗口和精度过滤目录后，再将公开活动交给正文取证。"""
    until = cutoff.date()
    is_activity = source in {"szse_ir", "sse_ir"} or source == "cninfo" and symbol.endswith(".SZ")
    category = "activity" if is_activity else "notice"
    metadata = {"category": category, "from": since.isoformat(), "to": until.isoformat()}
    failed = False
    try:
        rows, complete = _fetch_catalog(source, symbol, since, until)
        if any(a.code != symbol or not since <= a.disclosure_date <= until for a in rows):
            raise MarketReadError("disclosure_payload_invalid")
    except MarketReadError as error:
        attempts.append(_attempt(source, "directory", "failed", reason=error.reason,
                                 attempted=error.attempted, **metadata))
        failed, complete, rows = True, False, []
    observed = _now()
    visible_through = cutoff if explicit_cutoff else observed
    visible = [
        replace(a, observed_at=observed) for a in rows
        if ir_visible(a, visible_through, explicit_cutoff=explicit_cutoff, observed_at=observed)
    ]
    uncertain = any(
        explicit_cutoff and is_activity and a.variant != "notice" and a.disclosure_date == until
        and _precision(a) != "second" and (a.published_at is None or _stamp(a.published_at) <= cutoff)
        and not ir_visible(a, cutoff, explicit_cutoff=True)
        for a in rows
    )
    complete = complete and not uncertain
    if not failed:
        attempts.append(_attempt(source, "directory", "ok" if complete else "partial",
                                 matches=len(visible), complete=complete, **metadata))
    coverage.append(_coverage(source, since, until, visible_through, observed, complete)
                    | {"category": category, "uncertain_precision": uncertain})
    return visible


def _verify_ir_pages(article: IrDisclosure, pages: tuple[str, ...]) -> None:
    """核对正式附件的证券与活动抬头，正文缺失会保留目录层证据。"""
    heading = re.sub(r"\s+", "", normalize("NFKC", "\n".join(pages[:2])))[:1900]
    if not heading:
        raise MarketReadError("disclosure_pdf_text_missing")
    # 调研问答及机构名单会提到境外上市和港股。公司的正式证券代码取自封面字段。
    if article.code[:6] not in _SECURITY_CODE.findall(heading) or "有限公司" not in heading:
        raise MarketReadError("disclosure_pdf_issuer_mismatch")
    pattern = _NOTICE if article.variant == "notice" else _RECORD
    if not pattern.search(heading):
        raise MarketReadError("ir_pdf_type_mismatch")


def _normalized_pages(pages: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(re.sub(r"\s+", "", normalize("NFKC", page)) for page in pages)


def _download_ir(article: IrDisclosure, url: str, actual_source: str, expected: set[str],
                 copy: IrDocument | None, verification: str) -> tuple[IrDocument | None, _Receipt]:
    """读取原文、核对公司及同版摘要，保留实际地址与失败原因。"""
    meta = {"upstream_id": article.upstream_id, "title": article.title, "url": url,
            "directory_url": article.directory_url, "publish_source": article.source,
            "disclosure_date": article.disclosure_date.isoformat(), "precision": _precision(article)}
    digest = ""
    try:
        raw = _pdf_bytes(url)
        digest = sha256(raw).hexdigest()
        compare_text = bool(expected and digest not in expected)
        if len(expected) > 1 or compare_text and copy is None:
            raise MarketReadError("disclosure_pdf_hash_conflict")
        try:
            pages = tuple(_page_texts(raw))
        except (PdfiumError, UnicodeError) as error:
            raise MarketReadError("disclosure_pdf_parse_failed") from error
        if not pages:
            raise MarketReadError("disclosure_pdf_text_missing")
        _verify_ir_pages(article, pages)
        if compare_text and copy is not None:
            if _normalized_pages(copy.pages) != _normalized_pages(pages):
                raise MarketReadError("disclosure_pdf_hash_conflict")
            verification = "content_match"
    except MarketReadError as error:
        return None, _attempt(actual_source, "pdf", "failed", reason=error.reason, attempted=error.attempted,
                              document_hash=digest or None, **meta)
    document = IrDocument(replace(article, actual_url=url), pages, digest, _now(), verification)
    receipt = _attempt(actual_source, "pdf", "ok", document_hash=digest, verification=verification, **meta)
    return document, receipt


def _same_edition(primary: IrDisclosure, other: IrDisclosure) -> bool:
    """由同一正式附件地址或明确跨源文件标识建立同版关系。"""
    if primary.code != other.code or primary.variant != other.variant:
        return False
    if primary.url == other.url:
        return True
    return other.edition_of == ":".join(_key(primary)) or primary.edition_of == ":".join(_key(other))


def _from_archive(copy: IrDocument, attempts: list[_Receipt]) -> IrDocument:
    attempts.append(_attempt("archive", "pdf", "ok", upstream_id=copy.article.upstream_id,
                             url=copy.article.url, document_hash=copy.document_hash,
                             verification="archived_same_edition"))
    return replace(copy, verification=f"archived:{copy.verification}")


def _reconcile_alternate(primary: IrDisclosure, alternate: IrDisclosure) -> IrDisclosure:
    """同版正式证明并存时沿用最早可以确认的公开时刻。"""
    if ir_public_boundary(alternate) < ir_public_boundary(primary):
        return replace(primary, disclosure_date=alternate.disclosure_date, published_at=alternate.published_at,
                       precision=alternate.precision, directory_url=alternate.directory_url)
    return primary


def _read_primary(article: IrDisclosure, archive: IrArchive,
                  copies: dict[_Key, IrDocument]) -> tuple[IrDocument | None, _Receipt, set[str]]:
    expected = archive.hashes.get(_key(article), set()) | archive.official_hashes.get(_identity(article), set())
    copy = copies.get(_key(article))
    if copy:
        expected.add(copy.document_hash)
    document, attempt = _download_ir(article, article.url, article.source, expected, copy, "official")
    return document, attempt, expected


def _rescue(article: IrDisclosure, alternatives: list[IrDisclosure], expected: set[str],
            copy: IrDocument | None, attempts: list[_Receipt]) -> IrDocument | None:
    """按正式同版、暖正文、正式摘要约束的镜像顺序处理原文缺口。"""
    for other in alternatives:
        if other.url == article.url or other.source == article.source or not _same_edition(article, other):
            continue
        reconciled = _reconcile_alternate(article, other)
        document, receipt = _download_ir(reconciled, other.url, other.source, expected, copy,
                                         "hash_match" if expected else "official_same_edition")
        attempts.append(receipt | {"alternate_upstream_id": other.upstream_id,
                                   "alternate_directory_url": other.directory_url,
                                   "alternate_published_at": other.published_at.isoformat() if other.published_at else None})
        if document:
            return document
        if receipt.get("reason") == "disclosure_pdf_hash_conflict":
            return None
    if copy:
        return _from_archive(copy, attempts)
    if len(expected) != 1:
        return None
    try:
        urls = _find_sina_mirrors(article)
    except MarketReadError as error:
        attempts.append(_attempt("sina", "directory", "failed", reason=error.reason, attempted=error.attempted))
        return None
    for url in urls:
        document, receipt = _download_ir(article, url, "sina", expected, None, "hash_match")
        attempts.append(receipt)
        if document:
            return document
    if not urls:
        attempts.append(_attempt("sina", "directory", "partial", reason="ir_mirror_not_found"))
    return None


def _archive_visible(article: IrDisclosure, cutoff: datetime, held_at: datetime, *,
                     local_only: bool, explicit_cutoff: bool) -> bool:
    if local_only and (article.archived_at is None or _stamp(article.archived_at) > held_at):
        return False
    if article.observed_at and _stamp(article.observed_at) > held_at:
        return False
    return ir_visible(article, cutoff, explicit_cutoff=explicit_cutoff)


def _active_coverage(coverage: list[_Receipt]) -> list[_Receipt]:
    return [row for row in coverage if row["category"] == "activity"]


def _edition_groups(rows: list[IrDisclosure]) -> list[list[IrDisclosure]]:
    """把官方明确同版的目录行合并到一个取证队列。"""
    references = {":".join(_key(a)): a.url for a in rows}
    groups: dict[str, list[IrDisclosure]] = defaultdict(list)
    for article in rows:
        canonical = references.get(article.edition_of or "", article.url)
        groups[canonical].append(article)
    return list(groups.values())


def _pending_leads(symbol: str, since: date, cutoff: datetime, attempts: list[_Receipt]) -> tuple[dict[str, str], ...]:
    """正式目录不可用时留待核线索，盘中同日线索留待公开时点确认。"""
    end = cutoff.date() if cutoff.time() == time.max else cutoff.date() - timedelta(days=1)
    if end < since:
        return ()
    try:
        rows = read_public_capability("sina", "ir_mirror_directory", lambda: _sina_candidates(symbol, since, end))
    except MarketReadError as error:
        attempts.append(_attempt("sina", "directory", "failed", reason=error.reason, attempted=error.attempted))
        return ()
    return tuple({"source": "sina", "title": title, "date": day.isoformat(), "url": url}
                 for day, title, url in rows[:8])


def read_ir_documents(symbol: str, since: date, cutoff: datetime, *, explicit_cutoff: bool,
                      local_only: bool) -> IrRead:
    """先确定截止可见目录，再按权威级别取一份可验证的同版正文。"""
    now = _now()
    cutoff = min(_stamp(cutoff), now)
    if not re.fullmatch(r"\d{6}\.(?:SZ|SH)", symbol) or since > cutoff.date():
        raise ValueError("机构调研证券或检索日期范围无效")
    held_at = cutoff if local_only and explicit_cutoff else now
    attempts: list[_Receipt] = []
    try:
        archive = _read_ir_archive(symbol, since, cutoff, held_at,
                                   explicit_cutoff=explicit_cutoff, local_only=local_only)
    except _ARCHIVE_ERRORS:
        attempts.append(_attempt("archive", "read", "failed", reason="disclosure_archive_unavailable"))
        archive = IrArchive()

    saved = {_key(a): a for a in archive.records if a.code == symbol and since <= a.disclosure_date
             and _archive_visible(a, cutoff, held_at, local_only=local_only, explicit_cutoff=explicit_cutoff)}
    copies = {_key(doc.article): _ir_document(doc, saved[_key(doc.article)]) for doc in archive.documents
              if _key(doc.article) in saved and _stamp(doc.read_at) <= held_at}
    coverage = list(archive.coverage)

    online: list[IrDisclosure] = []
    primary, alternative = ("cninfo", "szse_ir") if symbol.endswith(".SZ") else ("sse_ir", "cninfo")
    ordinary = "szse" if symbol.endswith(".SZ") else "sse"
    if not local_only:
        online = _catalog(primary, symbol, since, cutoff, explicit_cutoff=explicit_cutoff,
                          attempts=attempts, coverage=coverage)
        if (primary == "cninfo" and not coverage[-1]["complete"] and online
                and (cutoff.date() - since).days > 90):
            # 个别公司年度公告量超过上游分页上限时，缩短窗口继续核对。
            middle = since + (cutoff.date() - since) // 2
            for start, end in ((since, datetime.combine(middle, time.max, BEIJING)),
                               (middle + timedelta(days=1), cutoff)):
                online.extend(_catalog(primary, symbol, start, end, explicit_cutoff=explicit_cutoff,
                                       attempts=attempts, coverage=coverage))
        directory_complete = _covered(since, cutoff, _active_coverage(coverage))
        current_coverage = _active_coverage(coverage[len(archive.coverage):])
        archived_without_body = any(a.variant != "notice" and key not in copies for key, a in saved.items())
        if not directory_complete or (archived_without_body and not _covered(since, cutoff, current_coverage)):
            online.extend(_catalog(alternative, symbol, since, cutoff, explicit_cutoff=explicit_cutoff,
                                   attempts=attempts, coverage=coverage))
            online.extend(_catalog(ordinary, symbol, since, cutoff, explicit_cutoff=explicit_cutoff,
                                   attempts=attempts, coverage=coverage))

    fresh = {_key(a): a for a in online}
    groups = _edition_groups(list((saved | fresh).values()))
    result: list[IrDocument] = []
    retained: list[IrDisclosure] = []
    live: list[tuple[IrDisclosure, list[IrDisclosure]]] = []
    for group in groups:
        ordered = sorted(group, key=lambda a: (ir_public_boundary(a), a.source != primary))
        reference = ordered[0]
        candidates = [a for a in ordered if _key(a) in fresh]
        if candidates:
            live.append((candidates[0], ordered))
            continue
        ready = [copies[_key(a)] for a in ordered if _key(a) in copies]
        if not ready and not local_only:
            live.append((reference, ordered))
            continue
        retained.append(reference)
        if len({copy.document_hash for copy in ready}) == 1:
            result.append(_from_archive(ready[0], attempts))
        elif ready:
            attempts.append(_attempt("archive", "pdf", "failed", upstream_id=reference.upstream_id,
                                     reason="disclosure_pdf_hash_conflict"))

    new_documents: list[IrDocument] = []
    backup_days: dict[date, list[IrDisclosure]] = {}
    primary_reads = _PDF_POOL.map(lambda pair: _read_primary(pair[0], archive, copies), live)
    for (article, related), (document, receipt, expected) in zip(live, primary_reads, strict=True):
        attempts.append(receipt)
        if not document and receipt.get("reason") != "disclosure_pdf_hash_conflict":
            day = article.disclosure_date
            if day not in backup_days:
                other = alternative if article.source != alternative else primary
                if other not in {entry["source"] for entry in coverage if entry["category"] == "activity"}:
                    backup_days[day] = _catalog(
                        other, symbol, day, min(cutoff, datetime.combine(day, time.max, BEIJING)),
                        explicit_cutoff=explicit_cutoff, attempts=attempts, coverage=coverage,
                    )
                else:
                    backup_days[day] = []
            document = _rescue(article, [*related, *backup_days[day]], expected, copies.get(_key(article)), attempts)
        if document:
            result.append(document)
            retained.append(document.article)
            if document.verification != "content_match" and not document.verification.startswith("archived:"):
                new_documents.append(document)
        else:
            retained.append(article)

    complete = _covered(since, cutoff, _active_coverage(coverage))
    if local_only:
        attempts.append(_attempt("archive", "read", "ok" if complete else "partial", matches=len(result)))
    else:
        covered_online = [r for r in _active_coverage(coverage) if r["source"] != "archive" and r["complete"]]
        try:
            written = fresh | {_key(doc.article): doc.article for doc in new_documents}
            _write_ir_archive(symbol, list(written.values()), new_documents, covered_online)
        except _ARCHIVE_ERRORS:
            attempts.append(_attempt("archive", "write", "failed", reason="disclosure_archive_unavailable"))

    # 各正式载体可能已指向同一份原文，版内按校验值合并。
    unique_documents: dict[tuple[str, Variant], IrDocument] = {}
    equivalent: set[_Key] = set()
    for doc in sorted(result, key=lambda d: (ir_public_boundary(d.article), d.article.source != primary)):
        copy = unique_documents.setdefault((doc.document_hash, doc.article.variant), doc)
        if _key(copy.article) != _key(doc.article):
            equivalent.add(_key(doc.article))
    docs = tuple(unique_documents.values())
    records = tuple(a for a in retained if a.variant != "notice" and _key(a) not in equivalent)
    notices = tuple(a for a in retained if a.variant == "notice" and _key(a) not in equivalent)
    no_official_directory = not complete and not records and any(
        row.get("category") == "activity" and row.get("status") == "failed" for row in attempts
    )
    leads = _pending_leads(symbol, since, cutoff, attempts) if not local_only and no_official_directory else ()
    return IrRead(
        tuple(doc for doc in docs if doc.article.variant != "notice"),
        tuple(coverage), tuple(attempts), complete, notices, records,
        tuple(doc for doc in docs if doc.article.variant == "notice"), leads,
    )
