"""核验同窗涨跌解读使用的公告、新闻及其可见时点。"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import re
from typing import Any, Literal
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit

import httpx
from pypdfium2 import PdfDocument, PdfiumError
from pymysql import MySQLError
from requests import RequestException

from client.services.db_pool import execute_query
from client.services.market_disclosure_sources import Disclosure, disclosure_pdf, fetch_disclosures, parse_cninfo_rows
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import (
    MarketReadError, check_public_rate_limit, read_public_capability,
    require_public_ready, within_read_budget,
)
from client.services.news_service import fetch_stock_news
from client.services.operating_report_pdf import _PDF_LOCK
from client.services.plan_disclosures import _REFERER, read_cninfo_issuer

_OFFICIAL_TITLE = re.compile(r"异常波动|停复牌|停牌|复牌|重组|收购|终止|风险提示|处罚|立案|减持|增持|回购|分红|"
                             r"会计.{0,6}更正|业绩(预告|快报)|延期披露|中[标选]|战略合作|签署.{0,8}合同|澄清")
_KNOWN_TOPICS = re.compile(r"异常波动|停复牌|停牌|复牌|重组|收购|会计差错更正|会计更正|风险提示|行政处罚|立案|减持|增持|回购")
_NAMED_DEAL = re.compile(r"([\u4e00-\u9fff]{3,22})(?:这|那|该)(?:笔|项|次|桩)(?:老|旧|原|前次)?(?:交易|收购|并购|重组)")
_NOTICE_NO = re.compile(r"公告编号[:：]?\s*(\d{4})\s*(?:[/／‐–—－-]\s*)?(?:第\s*)?(\d{1,5})")
_CLAIM_NO = re.compile(r"(?<!\d)(\d{4})\s*[-－—/／]\s*(\d{1,5})(?!\d)")
_DATE = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
_RESUMPTION = re.compile(_DATE + r"[^。]{0,35}?(?:起|开始)停牌[^。]{0,100}?" + _DATE + r"[^。]{0,35}?(?:起|开始)复牌")
_CONTACT = re.compile(r"证券代码|证券简称|公告编号|本公司及|真实、准确|特此公告|董事会\s*\d{4}年")
_ARTICLE_ROUTE = re.compile(r"/(?:articles?|detail|commondetail|news|timeline|zixun|a)/|/doc-", re.I)
_ARTICLE_ID = re.compile(r"(?=[a-z0-9_-]*\d)[a-z0-9_-]{6,48}(?:\.s?html?)?", re.I)
_LIST_ROUTE = re.compile(r"/(?:list|index|quotes?|search|calendar|notices?|announcements?)(?:/|\.|$)", re.I)
_PUB_HEADER = re.compile(
    r"^[ \t]*(?:(?:发布时间|发表时间|发稿时间|发布于)[ \t]*[:：]?[ \t]*|来源[ \t]*[:：][^\d\n]{1,60})?"
    r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?[ T　]+(\d{1,2})[:：]([0-5]\d)(?:[:：]([0-5]\d))?"
    r"[ \t]*(?:(?:来源|作者|发布于)[ \t]*[:：][^\n]*)?$",
    re.M,
)
_PROVIDERS = {"cninfo": "巨潮资讯", "szse": "深交所", "sse": "上交所"}


@dataclass(frozen=True)
class MoveSource:
    """带原文身份与原始发布时间粒度的一条发现记录。"""

    kind: Literal["official", "news"]
    source: str
    title: str
    url: str
    day: date
    published_at: datetime | None = None
    received_at: datetime | None = None
    upstream_id: str = ""
    summary: str = ""

    @property
    def public_by(self) -> datetime:
        return self.published_at or datetime.combine(self.day, time.max, BEIJING)


@dataclass(frozen=True)
class NoticeText:
    """已从官方原件独立验明发行人的正文。"""

    notice_no: str | None
    text: str


def _stamp(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        current = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return current.astimezone(BEIJING) if current.tzinfo else current.replace(tzinfo=BEIJING)


def _clean(text: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _url(value: object) -> str:
    raw = str(value or "")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    return raw if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username else ""


def _as_official(row: Disclosure) -> MoveSource:
    return MoveSource("official", row.source, row.title, row.url, row.disclosure_date, _stamp(row.published_at),
                      upstream_id=row.upstream_id)


def _archived_official(symbol: str, start: date, end: date, cutoff: datetime) -> list[MoveSource]:
    rows = execute_query(
        """SELECT d.title,d.disclosure_date,d.published_at,d.received_at,r.url,r.source,r.upstream_id
           FROM trade_disclosure_document d JOIN trade_disclosure_reference r ON d.document_hash=r.document_hash
           WHERE r.stock_code=%s AND d.disclosure_date BETWEEN %s AND %s AND d.received_at<=%s
           ORDER BY d.disclosure_date DESC LIMIT 180""",
        (symbol, start, end, cutoff.replace(tzinfo=None)),
    )
    return [MoveSource("official", row["source"], row["title"], row["url"], row["disclosure_date"],
                       _stamp(row["published_at"]), _stamp(row["received_at"]), row["upstream_id"]) for row in rows]


def _news_item(row: dict[str, Any], source: str) -> MoveSource | None:
    stamp = _stamp(row.get("published_at"))
    url = _url(row.get("url"))
    title = str(row.get("title") or "").strip()
    if not stamp or not url or not title:
        return None
    summary = " ".join(str(row.get("body") or "").split())[:350]
    return MoveSource("news", str(row.get("source") or source), title, url, stamp.date(),
                      stamp if stamp.time() != time.min else None, _stamp(row.get("received_at")), summary=summary)


def _mentions(item: MoveSource, name: str, symbol: str) -> bool:
    text = _clean(f"{item.title}{item.summary}")
    subject = re.sub(r"^\*?ST", "", _clean(name), flags=re.I)
    return bool((subject and subject in text) or re.search(rf"(?<!\d){symbol[:6]}(?!\d)", text))


def _archived_news(symbol: str, name: str, start: date, cutoff: datetime, held_by: datetime,
                   source: str) -> list[MoveSource]:
    """直接从现有新闻归档读取指定窗口，不触发采集或建表。"""
    lo = datetime.combine(start, time.min)
    hi = cutoff.replace(tzinfo=None)
    held = held_by.replace(tzinfo=None)
    if source == "stock_news_archive":
        rows = execute_query(
            """SELECT n.title,n.source,n.source_url AS url,n.published_at,n.created_at AS received_at, LEFT(n.content,1200) AS body
               FROM trade_stock_news n WHERE (n.stock_code=%s OR EXISTS
               (SELECT 1 FROM trade_stock_news_link l WHERE l.news_id=n.id AND l.stock_code=%s))
               AND n.published_at BETWEEN %s AND %s AND n.created_at<=%s
               ORDER BY n.published_at DESC LIMIT 30""", (symbol, symbol, lo, hi, held),
        )
    else:
        rows = execute_query(
            """SELECT title,url,published_at,first_seen_at AS received_at,LEFT(body,1200) AS body
               FROM impact_news_item WHERE published_at BETWEEN %s AND %s AND first_seen_at<=%s
               AND (%s<>'' AND (INSTR(title,%s)>0 OR INSTR(body,%s)>0)
               OR INSTR(title,%s)>0 OR INSTR(body,%s)>0)
               ORDER BY published_at DESC LIMIT 30""",
            (lo, hi, held, name, name, name, symbol[:6], symbol[:6]),
        )
    label = "财联社公开电报" if source == "cls_archive" else "个股新闻归档"
    return [item for row in rows if (item := _news_item(row, label)) is not None
            and item.summary and _mentions(item, name, symbol)]


def _attempt(source: str, status: str, *, count: int | None = None,
             reason: str | None = None) -> dict[str, Any]:
    return {"source": source, "status": status, **({"count": count} if count is not None else {}),
            **({"reason": reason} if reason else {})}


def _read_directory(source: str, symbol: str, start: date, end: date) -> tuple[list[Disclosure], bool]:
    return within_read_budget(lambda: fetch_disclosures(source, symbol, start, end), 6.0)


def _backup(symbol: str) -> str:
    return "szse" if symbol.endswith(".SZ") else "sse"


def _official_directory(symbol: str, start: date, end: date) -> tuple[list[MoveSource], bool, list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    results: list[MoveSource] = []
    for source in ("cninfo", _backup(symbol)):
        try:
            rows, complete = _read_directory(source, symbol, start, end)
            if any(row.code != symbol or not start <= row.disclosure_date <= end for row in rows):
                raise MarketReadError("disclosure_payload_invalid")
        except MarketReadError as error:
            attempts.append(_attempt(source, "unavailable", reason=error.reason))
            continue
        attempts.append(_attempt(source, "available" if complete else "partial", count=len(rows)))
        results.extend(_as_official(row) for row in rows)
        if complete:
            return results, True, attempts
    return results, False, attempts


def _target_announcements(symbol: str, claim: str, end: date) -> list[Disclosure]:
    """对指名交易的重启或进展查询追溯旧版正式公告。"""
    if not _subject_phrase(claim) or not (_NAMED_DEAL.search(_clean(claim))
                                       or re.search(r"重启|重新|再次|恢复|进展|新消息", claim)):
        return []
    start = end - timedelta(days=365 * 3)

    def fetch() -> list[Disclosure]:
        require_public_ready("cninfo")
        try:
            with httpx.Client(base_url="https://www.cninfo.com.cn", timeout=4, headers={"Referer": _REFERER}) as client:
                issuer = read_cninfo_issuer(client, symbol[:6])
                resp = client.post("/new/hisAnnouncement/query", data={
                    "pageNum": 1, "pageSize": 25, "tabName": "fulltext", "stock": f"{symbol[:6]},{issuer}",
                    "seDate": f"{start}~{end}", "searchkey": "终止",
                })
                check_public_rate_limit("cninfo", resp.status_code, resp.headers.get("Retry-After", ""))
                resp.raise_for_status()
                payload = resp.json()
        except httpx.HTTPError as error:
            raise MarketReadError("source_unavailable") from error
        except ValueError as error:
            raise MarketReadError("disclosure_payload_invalid") from error
        if not isinstance(payload, dict) or "announcements" not in payload:
            raise MarketReadError("disclosure_payload_invalid")
        rows = payload["announcements"] or []
        if not isinstance(rows, list):
            raise MarketReadError("disclosure_payload_invalid")
        return parse_cninfo_rows(symbol, start, end, rows)

    return within_read_budget(lambda: read_public_capability("cninfo", "disclosures", fetch), 5.0)


def _subject_phrase(claim: str | None) -> str | None:
    """从原问提取用于核验公告正文的交易对象名称。"""
    if not claim:
        return None
    if named := _NAMED_DEAL.search(_clean(claim)):
        return re.sub(r"^(?:是不是因为|是不是|是否因为|是否|因为|关于|是)+", "", named[1]) or None
    match = re.search(r"(?:收购|并购)(?:了)?([\u4e00-\u9fff]{3,22})", _clean(claim))
    return re.sub(r"(?:了(?:吗|么)?|吗|呢)$", "", match[1]) if match else None


def _claim_topics(claim: str | None) -> list[str]:
    topics = _KNOWN_TOPICS.findall(claim or "")
    return ["会计差错更正" if term == "会计更正" else term for term in topics]


def _wanted_no(claim: str | None) -> tuple[int, int] | None:
    match = _CLAIM_NO.search(claim or "")
    return (int(match[1]), int(match[2])) if match else None


def _read_notice(url: str, symbol: str) -> NoticeText:
    raw = within_read_budget(lambda: disclosure_pdf(url), 5.0)
    parts = []
    try:
        with _PDF_LOCK, PdfDocument(raw) as document:
            for index in range(min(3, len(document))):
                page = document[index]
                text_page = page.get_textpage()
                try:
                    parts.append(text_page.get_text_bounded())
                finally:
                    text_page.close()
                    page.close()
    except PdfiumError as error:
        raise MarketReadError("disclosure_pdf_invalid") from error
    if not parts or not re.search(rf"(?<!\d){symbol[:6]}(?!\d)", _clean(parts[0][:960])):
        raise MarketReadError("disclosure_document_identity_mismatch")
    text = "\n".join(parts)[:20000]
    number = _NOTICE_NO.search(_clean(parts[0][:960]))
    return NoticeText(f"{number[1]}-{number[2]}" if number else None, text)


def _notice_excerpt(notice: NoticeText, topics: list[str]) -> str:
    lines = re.split(r"(?<=。)", " ".join(notice.text.split()))
    useful = [line.strip() for line in lines if len(line) >= 18 and not _CONTACT.search(line)]
    relevant = [line for line in useful if any(term in _clean(line) for term in topics)]
    return " ".join((relevant or useful or lines)[:2])[:320]


def _verified_notice(item: MoveSource, symbol: str) -> tuple[NoticeText | None, MoveSource, list[dict[str, Any]]]:
    try:
        return _read_notice(item.url, symbol), item, []
    except MarketReadError as error:
        traces = [_attempt(item.source + "_pdf", "unavailable", reason=error.reason)]
    if not item.upstream_id or item.source != "cninfo":
        return None, item, traces
    backup = _backup(symbol)
    try:
        rows, _ = _read_directory(backup, symbol, item.day, item.day)
        mirrors = [row for row in rows if row.upstream_id == item.upstream_id
                   and row.code == symbol and row.disclosure_date == item.day]
        if len(mirrors) != 1:
            raise MarketReadError("same_version_mirror_missing", attempted=False)
        verified = _read_notice(mirrors[0].url, symbol)
        traces.append(_attempt(backup + "_same_version_pdf", "available", count=1))
        # 同版索引中的不同上界不提前本次已确定的可见时点。
        return verified, replace(item, url=mirrors[0].url, source=backup), traces
    except MarketReadError as error:
        traces.append(_attempt(backup + "_same_version_pdf", "unavailable", reason=error.reason))
        return None, item, traces


def _resumption(notice: NoticeText, item: MoveSource) -> dict[str, Any] | None:
    matched = _RESUMPTION.search(_clean(notice.text))
    if not matched:
        return None
    try:
        halted, resumed = (date(*(int(piece) for piece in matched.groups()[start:start + 3])) for start in (0, 3))
    except ValueError:
        return None
    if not halted <= resumed:
        return None
    return {"suspended_on": str(halted), "resumed_on": str(resumed), "public_by": item.public_by.isoformat(),
            "evidence_url": item.url, "notice_no": notice.notice_no}


def _from_eastmoney(symbol: str, name: str) -> list[MoveSource]:
    raw = fetch_stock_news(symbol, page_size=30, stock_name=name)
    return [item for row in raw.get("items", []) if (item := _news_item({
        **row, "published_at": row.get("time"), "body": row.get("content"),
    }, "东方财富新闻索引")) is not None and item.summary and _mentions(item, name, symbol)]


def _article_url(value: object) -> str:
    """只接收带独立稿件标识的原文链接，排除列表、行情及公告转录页。"""
    url = _url(value)
    if not url:
        return ""
    page = urlsplit(url)
    path = page.path.rstrip("/")
    leaf = path.rsplit("/", 1)[-1]
    pagination = {key.lower() for key in parse_qs(page.query, keep_blank_values=True)}
    if _LIST_ROUTE.search(path) or pagination & {"page", "pageno", "pageindex", "pagenum"}:
        return ""
    if re.fullmatch(r"(?:19|20)\d{6}", leaf.split(".")[0]):
        return ""
    return url if _ARTICLE_ROUTE.search(path) and _ARTICLE_ID.fullmatch(leaf) else ""


def _from_public_search(symbol: str, name: str, start: date, cutoff: datetime,
                        observation_day: date | None = None) -> list[MoveSource]:
    """接纳可从单篇报道页核实发布时间的公开补查结果。"""
    from client.tools.search_tool import search_deepseek_news

    focus = observation_day or cutoff.date()
    raw = search_deepseek_news(f"{name or symbol} {symbol[:6]} {focus.year}年{focus.month}月{focus.day}日 股价 涨跌 新闻 "
                               f"after:{start - timedelta(days=1)} before:{cutoff.date() + timedelta(days=1)}", 5)
    if raw.get("ok") is not True:
        raise MarketReadError(str(raw.get("reason_code") or "public_search_unavailable"))
    items: list[MoveSource] = []
    for row in (raw.get("data") or {}).get("results", []):
        url = _article_url(row.get("url"))
        body = row.get("raw_content")
        if not url or not isinstance(body, str) or not (match := _PUB_HEADER.search(body[:900])):
            continue
        try:
            published = datetime(int(match[1]), int(match[2]), int(match[3]), int(match[4]), int(match[5]),
                                 int(match[6] or 0), tzinfo=BEIJING)
        except ValueError:
            continue
        item = _news_item({**row, "url": url, "body": body, "published_at": published}, "公开原文索引")
        if item and _mentions(item, name, symbol):
            items.append(item)
    return items


def _public_news(symbol: str, name: str, start: date, cutoff: datetime,
                 local: list[MoveSource], observation_day: date | None = None,
                 ) -> tuple[list[MoveSource], dict[str, Any], list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    items: list[MoveSource] = []
    calls = (("eastmoney_stock_news", lambda: _from_eastmoney(symbol, name), 4.0),
             ("public_news_search", lambda: _from_public_search(symbol, name, start, cutoff, observation_day), 5.0))
    for source, read, budget in calls:
        if source == "public_news_search" and any(start <= item.day and item.public_by <= cutoff
                                                 for item in [*local, *items]):
            break
        try:
            rows = within_read_budget(read, budget)
        except (MarketReadError, RequestException, ValueError, OSError) as error:
            attempts.append(_attempt(source, "unavailable", reason=getattr(error, "reason", "source_unavailable")))
            continue
        matches = [item for item in rows if start <= item.day <= cutoff.date()]
        items.extend(matches)
        attempts.append(_attempt(source, "partial", count=len(matches), reason="not_exhaustive"))
    return items, {"status": "partial" if local or items else "unavailable", "complete": False}, attempts


def _dedupe(rows: list[MoveSource]) -> list[MoveSource]:
    results: dict[tuple[Any, ...], MoveSource] = {}
    titles = set()
    for item in rows:
        if not _url(item.url):
            continue
        key = (item.kind, item.day, item.upstream_id) if item.upstream_id else (item.kind, item.url)
        if item.kind == "news":
            title_key = (item.day, _clean(item.title))
            if title_key in titles:
                continue
            titles.add(title_key)
        results.setdefault(key, item)
    return list(results.values())


def _timing(item: MoveSource, start: datetime, cutoff: datetime) -> str:
    if item.public_by > cutoff:
        if item.published_at or item.day > cutoff.date():
            return "later"
        return "uncertain"
    earliest = item.published_at or datetime.combine(item.day, time.min, BEIJING)
    if earliest < start < item.public_by:
        return "uncertain"
    return "before" if item.public_by <= start else "within"


def _priority(item: MoveSource, topics: list[str], wanted: tuple[int, int] | None,
              tracked: set[str]) -> tuple[int, int, datetime]:
    title = _clean(item.title)
    targeted = item.url in tracked
    if targeted:
        match = 2 if re.search("关于终止本次|关于终止重大资产重组事项", title) else 1
    else:
        match = 4 * bool(wanted and "风险提示" in title) + 4 * any(term in title for term in topics)
        match += 3 * ("停复牌" in title) + 1 * bool(_OFFICIAL_TITLE.search(title))
    return (match, 1 if item.kind == "official" else 0, item.public_by)


def _event(item: MoveSource, stage: str, notice: NoticeText | None, topics: list[str]) -> dict[str, Any]:
    summary = _notice_excerpt(notice, topics) if notice else item.summary
    if item.kind == "official" and not notice:
        summary = "仅核到公告索引，正文未取得。"
    grade = ("context" if stage in {"context", "later", "uncertain"} else
             "verified_fact" if notice else "index_only" if item.kind == "official" else "reported_clue")
    return {"kind": item.kind, "title": item.title, "url": item.url, "source": _PROVIDERS.get(item.source, item.source),
            "published_at": item.published_at.isoformat() if item.published_at else str(item.day),
            "public_by": item.public_by.isoformat(), "time_precision": "datetime" if item.published_at else "date",
            "received_at": item.received_at.isoformat() if item.received_at else None,
            "summary": summary, "timing": stage, "evidence_grade": grade, "verified_body": notice is not None,
            "notice_no": notice.notice_no if notice else None, "upstream_id": item.upstream_id or None}


def _claim_result(claim: str | None, documents: list[tuple[dict[str, Any], NoticeText]], strict: bool) -> dict[str, Any] | None:
    if not claim:
        return None
    wanted = _wanted_no(claim)
    topics = _claim_topics(claim)
    subject = _subject_phrase(claim)
    for event, notice in sorted(documents, key=lambda pair: (pair[0]["timing"] == "later", pair[0]["timing"] == "context")):
        body = _clean(notice.text)
        if wanted:
            number = _wanted_no(notice.notice_no)
            if number != wanted or event["timing"] == "uncertain":
                continue
        elif subject:
            if subject in body and "终止" in _clean(event["title"]) and event["timing"] == "context":
                event["claim_state"] = "prior_terminated"
                return {"state": "prior_terminated", "summary": f"正式公告确认前次涉及{subject}的交易已终止。"
                        "截至所问时点，未核到这笔交易有新的正式进展。",
                        "evidence_url": event["url"]}
            if subject not in body or not any(topic in body for topic in (topics or ("收购", "并购", "重组"))):
                continue
        elif not any(term in _clean(event["title"]) and term in body for term in topics):
            continue
        if event["timing"] == "later":
            event["claim_state"] = "after_close"
            return {"state": "after_close", "summary": f"已核到正式公告《{event['title']}》，"
                    "其可核验的公开日期或时间晚于所问观察结束时点，归入盘后材料。", "evidence_url": event["url"]}
        event["claim_state"] = "verified_disclosure"
        return {"state": "verified_disclosure", "summary": f"已核到与所问事项相关的正式公告，《{event['title']}》。"
                "公告内容与股价反应的联系仍需按时点及行情核对。", "evidence_url": event["url"]}
    return {"state": "unverified_at_cutoff" if strict else "unverified",
            "summary": ("在所问截止时点，未核到能支持该说法的已公开原文。"
                        if strict else "本次未核到足以确认所问说法的正式原文。"), "evidence_url": None}


def read_stock_move_evidence(symbol: str, name: str, start: date, observation_end: datetime, *,
                             now: datetime, known_at: datetime | None, local_only: bool, claim: str | None,
                             window_start: datetime | None = None) -> dict[str, Any]:
    """先筛可见时间，再读取有限原件；盘后材料独立留存。"""
    if not re.fullmatch(r"\d{6}\.(SZ|SH)", symbol):
        raise ValueError("公告解读只接受已识别的沪深证券代码")
    now = now.astimezone(BEIJING)
    observation_end = observation_end.astimezone(BEIJING)
    strict = known_at is not None
    cutoff = min(observation_end, now, known_at.astimezone(BEIJING) if known_at else now)
    left = (window_start or datetime.combine(observation_end.date(), time(9, 30), BEIJING)).astimezone(BEIJING)
    end = min(now.date(), observation_end.date() + timedelta(days=1))
    discover_until = cutoff if strict else min(now, datetime.combine(end, time.max, BEIJING))
    held_by = cutoff if strict and local_only else now
    attempts: list[dict[str, Any]] = []
    official: list[MoveSource] = []
    media: list[MoveSource] = []
    for source, reader in (
        ("disclosure_archive", lambda: _archived_official(symbol, start, end, held_by)),
        ("stock_news_archive", lambda: _archived_news(symbol, name, start, discover_until, held_by, "stock_news_archive")),
        ("cls_archive", lambda: _archived_news(symbol, name, start, discover_until, held_by, "cls_archive")),
    ):
        try:
            rows = reader()
        except MySQLError:
            attempts.append(_attempt(source, "unavailable", reason="archive_unavailable"))
            continue
        (official if source == "disclosure_archive" else media).extend(rows)
        attempts.append(_attempt(source, "partial", count=len(rows), reason="coverage_unproven"))

    complete = False
    tracked: set[str] = set()
    if not local_only and start <= cutoff.date():
        with ThreadPoolExecutor(max_workers=2) as pool:
            public_job = pool.submit(_public_news, symbol, name, start, discover_until, list(media), observation_end.date())
            found, complete, receipts = _official_directory(symbol, start, end)
            official = [*found, *official]
            attempts.extend(receipts)
            if claim:
                try:
                    old_rows = [_as_official(row) for row in _target_announcements(symbol, claim, cutoff.date())]
                except MarketReadError as error:
                    attempts.append(_attempt("cninfo_claim_index", "unavailable", reason=error.reason))
                else:
                    tracked = {row.url for row in old_rows if row.day < start}
                    official.extend(row for row in old_rows if row.url in tracked and "终止" in row.title)
                    if old_rows:
                        attempts.append(_attempt("cninfo_claim_index", "available", count=len(old_rows)))
            public, news_coverage, receipts = public_job.result()
        media.extend(public)
        attempts.extend(receipts)
    else:
        news_coverage = {"status": "partial" if media else "unavailable", "complete": False}

    topics = _claim_topics(claim)
    wanted = _wanted_no(claim)
    excluded: Counter[str] = Counter()
    candidates: list[tuple[MoveSource, str]] = []
    for item in _dedupe([*official, *media]):
        if item.day > now.date() or (item.published_at and item.published_at > now):
            continue
        stage = _timing(item, left, cutoff)
        if strict and stage in {"later", "uncertain"}:
            excluded[stage] += 1
            continue
        if item.url in tracked:
            stage = "context"
        candidates.append((item, stage))
    complete = complete and not excluded["uncertain"] and not any(
        item.kind == "official" and stage == "uncertain" and item.public_by > cutoff for item, stage in candidates)
    attach = [item for item, stage in candidates if item.kind == "official" and
              (topics or wanted or _OFFICIAL_TITLE.search(item.title)) and (stage != "later" or not strict)]
    attach.sort(key=lambda item: _priority(item, topics, wanted, tracked), reverse=True)
    docs: dict[str, tuple[NoticeText | None, MoveSource]] = {}
    if attach and not local_only:
        with ThreadPoolExecutor(max_workers=3) as pool:
            current = [item for item in attach if item.url not in tracked]
            older = [item for item in attach if item.url in tracked][:2]
            selected = [*current[:6 - len(older)], *older]
            for item, result in zip(selected, pool.map(lambda row: _verified_notice(row, symbol), selected), strict=True):
                notice, actual, receipts = result
                docs[item.url] = (notice, actual)
                attempts.extend(receipts)
                complete = complete and notice is not None

    events: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    documents: list[tuple[dict[str, Any], NoticeText]] = []
    resumption = None
    ordered = sorted(candidates, key=lambda entry: _priority(entry[0], topics, wanted, tracked), reverse=True)
    for item, stage in ordered:
        notice, actual = docs.get(item.url, (None, item))
        if item.kind == "official" and item not in attach:
            continue
        if stage == "context" and (not notice or not (subject := _subject_phrase(claim)) or subject not in _clean(notice.text)):
            continue
        event = _event(actual, stage, notice, topics)
        (after if stage == "later" else events).append(event)
        if notice:
            documents.append((event, notice))
            if resumption is None and stage != "later":
                resumption = _resumption(notice, actual)
    claim_result = _claim_result(claim, documents, strict)
    if claim_result and claim_result["evidence_url"]:
        chosen = claim_result["evidence_url"]
        events = [row for row in events if row["timing"] != "context" or row["url"] == chosen]
        events.sort(key=lambda row: row["url"] != chosen)
        after.sort(key=lambda row: row["url"] != chosen)
    return {
        "events": events[:3], "after_close": after[:3], "coverage": {
            "official": {"status": "complete" if complete else "partial" if official else "unavailable",
                         "complete": complete, "from": start.isoformat(), "through": cutoff.isoformat()},
            "news": {**news_coverage, "from": start.isoformat(), "through": cutoff.isoformat()},
        },
        "attempts": attempts, "excluded": dict(excluded), "claim_result": claim_result, "resumption": resumption,
    }
