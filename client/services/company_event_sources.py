"""上市公司事项的公告目录、正式原文及同版归档取证。"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import re
from typing import Any
from unicodedata import normalize

from pymysql import MySQLError
from pypdfium2 import PdfiumError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from client.services import db_pool
from client.services.company_event_contract import EventDocument, EventRead, EventType
from client.services.market_disclosure_sources import Disclosure, disclosure_pdf, fetch_stock_disclosures as fetch_disclosures
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError
from client.services.operating_report_pdf import _page_texts

_DocKey = tuple[str, str, date, str]
_ReadResult = tuple[EventDocument | None, dict[str, Any], str | None]
_ARCHIVE_ERRORS = (MySQLError, PoolTimeout)
_PDF_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="company-event-pdf")

_BUYBACK = re.compile(r"回购.{0,12}(?:股份|股票)|(?:股份|股票).{0,10}回购|注销已回购")
_DIVIDEND = re.compile(r"分红|权益分派|利润分配|股息|派息|现金红利")
_FOREIGN = re.compile(r"(?:纯)?H股|境外上市外资股|港股", re.I)
_A_SHARES = re.compile(r"A股|人民币普通股", re.I)
_INCENTIVES = re.compile(r"限制性股票|股权激励|员工持股计划|股票期权")
_NOISE = re.compile(r"前(?:十|10)(?:名|大)|债权人|法律意见书|核查意见|独立董事|议案(?:资料|附件)|会议资料|提示性公告")
_RESOLUTION = re.compile(r"股东(?:大)?会决议")
_REPORT = re.compile(r"20\d{2}年?(?:半年度报告|年度报告|第?[一三](?:季度报告|季报))"
                     r"(?:全文)?(?:[(]?(?:修订版|更正后|更正版|更新版|更新后|修订后)[)])?$")
_RESULT = re.compile(r"回购.*(?:实施结果|实施完毕|完成|届满)|(?:实施结果|实施完毕|完成).*回购")
_SECURITY_CODE = re.compile(r"(?:证券|股票|公司)代码:?(\d{6})(?!\d)")
_FOREIGN_BODY = re.compile(r"H股(?:实施|股份回购|股息|股东)|港元|港币|境外上市外资股", re.I)

_DOCUMENTS_SCHEMA = """CREATE TABLE IF NOT EXISTS trade_company_event_document (
    stock_code VARCHAR(24) NOT NULL,
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    document_hash CHAR(64) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME(6) NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NULL,
    title VARCHAR(240) NOT NULL,
    url VARCHAR(700) NOT NULL,
    pages LONGTEXT NOT NULL,
    verification VARCHAR(32) NOT NULL,
    PRIMARY KEY (stock_code,source,upstream_id,document_hash),
    INDEX idx_company_event_document_day (stock_code,disclosure_date,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_COVERAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS trade_company_event_coverage (
    stock_code VARCHAR(24) NOT NULL,
    event_type VARCHAR(24) NOT NULL,
    include_periodic TINYINT NOT NULL,
    source VARCHAR(24) NOT NULL,
    covered_from DATE NOT NULL,
    covered_through DATETIME(6) NOT NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NULL,
    PRIMARY KEY (stock_code,event_type,include_periodic,source,covered_from,covered_through,read_at),
    INDEX idx_company_event_coverage_time (stock_code,event_type,include_periodic,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""


def _now() -> datetime:
    return datetime.now(BEIJING)


def _stamp(value: datetime) -> datetime:
    return value.astimezone(BEIJING) if value.tzinfo else value.replace(tzinfo=BEIJING)


def _local_stamp(value: datetime | None) -> datetime | None:
    return _stamp(value).replace(tzinfo=None) if value else None


def _title(value: str) -> str:
    compact = re.sub(r"\s+", "", normalize("NFKC", value))
    return re.sub(r"^[\u3400-\u9fffA-Z0-9*]{1,16}:", "", compact)


def _identity(article: Disclosure) -> _DocKey:
    return article.code, article.upstream_id, article.disclosure_date, _title(article.title)


def _visible(article: Disclosure, since: date, cutoff: datetime, explicit_cutoff: bool) -> bool:
    day = article.disclosure_date
    if not since <= day <= cutoff.date():
        return False
    if article.published_at and article.published_at.time() != time.min:
        return _stamp(article.published_at) <= cutoff
    return day < cutoff.date() or not explicit_cutoff or cutoff.time() == time.max


def _select(articles: list[Disclosure], event_type: EventType, include_periodic: bool) -> list[Disclosure]:
    """先按事项及股类限制正文候选，再定向打开回购完成后的定期报告。"""
    main, resolutions, periodic = [], [], []
    for article in articles:
        title = _title(article.title)
        if _FOREIGN.search(title) and not _A_SHARES.search(title):
            continue
        if _NOISE.search(title):
            continue
        buyback = _BUYBACK.search(title) and not re.search(r"回购(?:专用)?(?:证券)?账户|回购协议", title)
        if event_type == "buyback" and buyback and not _INCENTIVES.search(title):
            main.append(article)
        elif event_type == "cash_dividend" and _DIVIDEND.search(title) and not buyback:
            main.append(article)
        elif _RESOLUTION.search(title):
            resolutions.append(article)
        elif include_periodic and event_type == "buyback" and _REPORT.search(title):
            periodic.append(article)

    if main:
        first = min(a.disclosure_date for a in main)
        main.extend(a for a in resolutions if a.disclosure_date >= first)
    if periodic:
        results = [a.disclosure_date for a in main if _RESULT.search(_title(a.title))]
        if results:
            candidates = [a for a in periodic if a.disclosure_date >= min(results)]
            main.extend(candidates)
    unique = {_identity(article): article for article in reversed(main)}
    return sorted(unique.values(), key=lambda a: (a.disclosure_date, a.upstream_id))


def _attempt(source: str, kind: str, status: str, **fields: Any) -> dict[str, Any]:
    return {"source": source, "kind": kind, "status": status, **fields}


def _coverage(source: str, since: date, until: date, cutoff: datetime, observed: datetime,
              complete: bool) -> dict[str, Any]:
    return {"source": source, "from": since.isoformat(), "to": until.isoformat(), "complete": complete,
            "through": min(cutoff, observed, datetime.combine(until, time.max, BEIJING)).isoformat(),
            "observed_at": observed.isoformat()}


def _covered(since: date, cutoff: datetime, coverage: list[dict[str, Any]]) -> bool:
    cursor = datetime.combine(since, time.min, BEIJING)
    for item in sorted(coverage, key=lambda entry: entry["from"]):
        if not item["complete"]:
            continue
        if date.fromisoformat(item["from"]) > cursor.date():
            break
        end = datetime.fromisoformat(item["through"])
        if end >= cutoff:
            return True
        if end >= cursor:
            cursor = end + timedelta(microseconds=1)
    return False


def _catalog(source: str, symbol: str, since: date, until: date, cutoff: datetime,
             attempts: list[dict[str, Any]], coverage: list[dict[str, Any]] | None) -> tuple[list[Disclosure], bool]:
    kind = "directory" if coverage is not None else "same_edition_directory"
    scope = {"from": since.isoformat(), "to": until.isoformat()}
    try:
        rows, complete = fetch_disclosures(source, symbol, since, until)
        if any(a.code != symbol or not since <= a.disclosure_date <= until for a in rows):
            raise MarketReadError("disclosure_payload_invalid")
    except MarketReadError as error:
        attempts.append(_attempt(source, kind, "failed", reason=error.reason, attempted=error.attempted, **scope))
        rows, complete = [], False
    else:
        attempts.append(_attempt(source, kind, "ok" if complete else "partial",
                                 complete=complete, matches=len(rows), **scope))
    if coverage is not None:
        coverage.append(_coverage(source, since, until, cutoff, _now(), complete))
    return rows, complete


def _online_catalog(symbol: str, since: date, until: date, cutoff: datetime, coverage: list[dict[str, Any]],
                    attempts: list[dict[str, Any]]) -> list[Disclosure]:
    primary, complete = _catalog("cninfo", symbol, since, until, cutoff, attempts, coverage)
    backup = []
    if not complete and symbol.endswith(".SZ"):
        backup, complete = _catalog("szse", symbol, since, until, cutoff, attempts, coverage)
    if not complete and since < until and max(len(primary), len(backup)) >= 300:
        middle = since + (until - since) // 2
        primary += _online_catalog(symbol, since, middle, cutoff, coverage, attempts)
        backup += _online_catalog(symbol, middle + timedelta(days=1), until, cutoff, coverage, attempts)
    return [*primary, *backup]


def _verify_pages(article: Disclosure, pages: tuple[str, ...]) -> None:
    compact = re.sub(r"\s+", "", normalize("NFKC", "\n".join(pages[:3])))
    if not compact:
        raise MarketReadError("disclosure_pdf_text_missing")
    if article.code[:6] not in _SECURITY_CODE.findall(compact) or "有限公司" not in compact:
        raise MarketReadError("disclosure_pdf_issuer_mismatch")
    if _FOREIGN_BODY.search(compact) and not _A_SHARES.search(compact):
        raise MarketReadError("disclosure_pdf_class_mismatch")


def _download(article: Disclosure, expected: set[str], verification: str = "official", *,
              expected_pages: tuple[str, ...] = ()) -> _ReadResult:
    digest = None
    metadata = {"upstream_id": article.upstream_id, "url": article.url}
    try:
        raw = disclosure_pdf(article.url)
        digest = sha256(raw).hexdigest()
        compare_text = bool(expected and expected != {digest})
        if compare_text and not expected_pages:
            raise MarketReadError("disclosure_pdf_hash_conflict")
        try:
            pages = tuple(_page_texts(raw))
        except (PdfiumError, UnicodeError) as error:
            raise MarketReadError("disclosure_pdf_parse_failed") from error
        _verify_pages(article, pages)
        if compare_text:
            compact = tuple(re.sub(r"\s+", "", normalize("NFKC", page)) for page in pages)
            known = tuple(re.sub(r"\s+", "", normalize("NFKC", page)) for page in expected_pages)
            if compact != known:
                raise MarketReadError("disclosure_pdf_hash_conflict")
            verification = "content_match"
    except MarketReadError as error:
        if digest:
            metadata["document_hash"] = digest
        return None, _attempt(article.source, "pdf", "failed", reason=error.reason,
                              attempted=error.attempted, **metadata), digest
    document = EventDocument(article, pages, digest, _now(), verification)
    return document, _attempt(article.source, "pdf", "ok", verification=verification,
                              document_hash=digest, **metadata), digest


def _archive_query(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    try:
        return db_pool.execute_query(sql, params)
    except MySQLError as error:
        if error.args and (error.args[0] == 1146 or (error.args[0] == 1054 and "archived_at" in str(error))):
            return []
        raise


def _row_article(row: dict[str, Any], symbol: str) -> Disclosure:
    return Disclosure(row["source"], row["upstream_id"], symbol, row["title"], row["disclosure_date"],
                      _stamp(row["published_at"]) if row["published_at"] else None, row["url"])


def _read_archive(symbol: str, event_type: str, include_periodic: bool, since: date, cutoff: datetime,
                  held_at: datetime, local_only: bool, explicit_cutoff: bool
                  ) -> tuple[list[EventDocument], list[dict[str, Any]], dict[_DocKey, set[str]]]:
    """读取该证券实际留存的正文与覆盖，并核对关注公告已有的同版摘要。"""
    if not local_only:
        _ensure_archive()
    at, until = _local_stamp(held_at), cutoff.date()
    params = (symbol, since, until, at)
    last_date_only = until - timedelta(days=1) if explicit_cutoff and cutoff.time() < time.max else until
    publication_bounds = (_local_stamp(cutoff), last_date_only)
    archive_bound = "archived_at<=%s" if local_only and explicit_cutoff else "(archived_at IS NULL OR archived_at<=%s)"
    docs = _archive_query(f"""SELECT source,upstream_id,title,disclosure_date,published_at,url,document_hash,
                pages,read_at,verification FROM trade_company_event_document WHERE stock_code=%s
                AND disclosure_date BETWEEN %s AND %s AND read_at<=%s AND {archive_bound}
                AND (published_at<=%s OR (published_at IS NULL AND disclosure_date<=%s)) ORDER BY read_at""",
                          (*params, at, *publication_bounds))
    stored = _archive_query(f"""SELECT source,covered_from,covered_through,read_at,archived_at
                FROM trade_company_event_coverage WHERE stock_code=%s AND event_type=%s AND include_periodic=%s
                AND covered_from<=%s AND covered_through>=%s AND read_at<=%s AND {archive_bound}
                ORDER BY archived_at,read_at""",
                            (symbol, event_type, include_periodic, until, since, at, at))
    watched = _archive_query("""SELECT r.source,r.upstream_id,d.title,d.disclosure_date,d.published_at,
                r.url,d.document_hash FROM trade_disclosure_document d INNER JOIN trade_disclosure_reference r
                ON d.document_hash=r.document_hash WHERE r.stock_code=%s
                AND d.disclosure_date BETWEEN %s AND %s AND d.received_at<=%s
                AND (d.published_at<=%s OR (d.published_at IS NULL AND d.disclosure_date<=%s))""",
                             (*params, *publication_bounds))

    hashes: dict[_DocKey, set[str]] = defaultdict(set)
    for row in [*docs, *watched]:
        hashes[_identity(_row_article(row, symbol))].add(row["document_hash"])
    documents = [EventDocument(_row_article(row, symbol), tuple(json.loads(row["pages"])),
                               row["document_hash"], _stamp(row["read_at"]), row["verification"]) for row in docs]
    coverage = {}
    for row in stored:
        through = min(cutoff, _stamp(row["covered_through"]))
        receipt = {**_coverage("archive", max(since, row["covered_from"]), through.date(),
                                through, _stamp(row["read_at"]), True),
                   "original_source": row["source"],
                   "archived_at": _stamp(row["archived_at"]).isoformat() if row["archived_at"] else None}
        coverage.setdefault((receipt["original_source"], receipt["from"], receipt["through"]), receipt)
    return documents, list(coverage.values()), hashes


@lru_cache(maxsize=1)
def _ensure_archive() -> None:
    db_pool.execute_write(_DOCUMENTS_SCHEMA)
    db_pool.execute_write(_COVERAGE_SCHEMA)
    for table in ("trade_company_event_document", "trade_company_event_coverage"):
        columns = db_pool.execute_query("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME='archived_at'""", (table,))
        if not columns:
            try:
                db_pool.execute_write(f"ALTER TABLE {table} ADD COLUMN archived_at DATETIME(6) NULL AFTER read_at")
            except MySQLError as error:
                if not error.args or error.args[0] != 1060:
                    raise


def _write_archive(symbol: str, event_type: str, include_periodic: bool, documents: list[EventDocument],
                   coverage: list[dict[str, Any]]) -> None:
    """在同个事务中保存已核实 PDF 页文本和具备正文的目录覆盖窗口。"""
    if not (documents or coverage):
        return
    _ensure_archive()
    with db_pool.transaction(db_pool.get_conn()) as cursor:
        archived_at = _local_stamp(_now())
        if documents:
            rows = []
            for doc in documents:
                a = doc.article
                rows.append(
                    (symbol, a.source, a.upstream_id, doc.document_hash, a.disclosure_date, _local_stamp(a.published_at),
                     _local_stamp(doc.read_at), archived_at, a.title, a.url, json.dumps(doc.pages, ensure_ascii=False),
                     doc.verification)
                )
            cursor.executemany("""INSERT INTO trade_company_event_document
                (stock_code,source,upstream_id,document_hash,disclosure_date,published_at,read_at,archived_at,
                 title,url,pages,verification) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE archived_at=COALESCE(archived_at,VALUES(archived_at))""", rows)
        if coverage:
            cursor.executemany("""INSERT IGNORE INTO trade_company_event_coverage
                (stock_code,event_type,include_periodic,source,covered_from,covered_through,read_at,archived_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", [
                    (symbol, event_type, include_periodic, row["source"], row["from"],
                     _local_stamp(datetime.fromisoformat(row["through"])),
                     _local_stamp(datetime.fromisoformat(row["observed_at"])), archived_at) for row in coverage
                ])


def _use_archive(doc: EventDocument, attempts: list[dict[str, Any]]) -> EventDocument:
    attempts.append(_attempt("archive", "pdf", "ok", upstream_id=doc.article.upstream_id,
                             document_hash=doc.document_hash, verification="archived_same_edition",
                             original_verification=doc.verification))
    return replace(doc, verification=f"archived:{doc.verification}")


def _read_online_documents(candidates: list[Disclosure], cutoff: datetime, known_hashes: dict[_DocKey, set[str]],
                           archive: dict[_DocKey, EventDocument], attempts: list[dict[str, Any]]
                           ) -> tuple[list[EventDocument], set[date]]:
    verified, incomplete = [], set()
    mirror_rows: dict[date, dict[_DocKey, Disclosure]] = {}
    main_reads = _PDF_POOL.map(lambda a: _download(a, known_hashes.get(_identity(a), set())), candidates)
    for article, (document, attempt, digest) in zip(candidates, main_reads):
        key, day = _identity(article), article.disclosure_date
        attempts.append(attempt)
        conflict = attempt.get("reason") == "disclosure_pdf_hash_conflict"
        if document is None and not conflict and article.source == "cninfo" and article.code.endswith(".SZ"):
            if day not in mirror_rows:
                rows, _ = _catalog("szse", article.code, day, day, cutoff, attempts, None)
                mirror_rows[day] = {_identity(a): a for a in rows}
            alternate = mirror_rows[day].get(key)
            if alternate:
                expected = set(known_hashes.get(key, ()))
                if digest:
                    expected.add(digest)
                document, switch, _ = _download(replace(alternate, published_at=article.published_at), expected,
                                                 "hash_match" if expected else "catalog_match")
                attempts.append(switch | {"matched_against": "cninfo"})
                conflict = switch.get("reason") == "disclosure_pdf_hash_conflict"
            else:
                attempts.append(_attempt("szse", "pdf", "skipped", upstream_id=article.upstream_id,
                                         reason="disclosure_catalog_no_exact_match"))
        if document is None and not conflict and (copy := archive.get(key)):
            if not digest or digest == copy.document_hash:
                document = _use_archive(copy, attempts)
        if document is None:
            incomplete.add(day)
        else:
            verified.append(document)
    return verified, incomplete


def read_event_documents(symbol: str, event_type: EventType, since: date, cutoff: datetime, *,
                         local_only: bool, explicit_cutoff: bool, include_periodic: bool = False) -> EventRead:
    """先核对可见目录，再读取正式正文并保留实际覆盖、证据版本及来源回执。"""
    cutoff = _stamp(cutoff)
    if since > cutoff.date():
        raise ValueError("公告检索起点晚于截止日")
    attempts: list[dict[str, Any]] = []
    held_at = cutoff if local_only and explicit_cutoff else _now()
    try:
        stored, coverage, known_hashes = _read_archive(
            symbol, event_type, include_periodic, since, cutoff, held_at, local_only, explicit_cutoff
        )
    except _ARCHIVE_ERRORS:
        stored, coverage, known_hashes = [], [], {}
        attempts.append(_attempt("archive", "read", "failed", reason="disclosure_archive_unavailable"))
    stored_by_key = {_identity(doc.article): doc for doc in reversed(stored)
                     if doc.read_at <= held_at and _visible(doc.article, since, cutoff, explicit_cutoff)}
    conflicts = {key for key in stored_by_key if len(known_hashes.get(key, ())) > 1}
    archive = {key: doc for key, doc in stored_by_key.items() if key not in conflicts}
    if local_only:
        selected = _select([doc.article for doc in stored_by_key.values()], event_type, include_periodic)
        docs = tuple(_use_archive(doc, attempts) for a in selected if (doc := archive.get(_identity(a))))
        complete = len(docs) == len(selected) and _covered(since, cutoff, coverage)
        attempts.extend(_attempt("archive", "pdf", "failed", upstream_id=a.upstream_id,
                                 reason="disclosure_pdf_hash_conflict") for a in selected if _identity(a) in conflicts)
        attempts.append(_attempt("archive", "read", "ok" if complete else "partial", matches=len(docs)))
        return EventRead(docs, tuple(coverage), tuple(attempts), complete)

    current: list[dict[str, Any]] = []
    rows = _online_catalog(symbol, since, cutoff.date(), cutoff, current, attempts)
    visible = [a for a in rows if _visible(a, since, cutoff, explicit_cutoff)]
    for key, doc in stored_by_key.items():
        day = doc.article.disclosure_date
        through = min(cutoff, datetime.combine(day, time.max, BEIJING))
        if not _covered(day, through, current) and not any(_identity(a) == key for a in visible):
            visible.append(doc.article)
    candidates = _select(visible, event_type, include_periodic)
    online_keys = {_identity(a) for a in rows}
    online = [a for a in candidates if _identity(a) in online_keys]
    documents, failed_dates = _read_online_documents(online, cutoff, known_hashes, archive, attempts)
    offline = []
    for a in candidates:
        key = _identity(a)
        if key not in online_keys and key in conflicts:
            failed_dates.add(a.disclosure_date)
            attempts.append(_attempt("archive", "pdf", "failed", upstream_id=a.upstream_id,
                                     reason="disclosure_pdf_hash_conflict"))
        if key not in online_keys and key in archive:
            offline.append(_use_archive(archive[key], attempts))
    covered = [entry for entry in current if entry["complete"] and not any(
        entry["from"] <= day.isoformat() <= entry["to"] for day in failed_dates
    )]
    try:
        _write_archive(symbol, event_type, include_periodic,
                       [doc for doc in documents if not doc.verification.startswith("archived:")], covered)
    except _ARCHIVE_ERRORS:
        attempts.append(_attempt("archive", "write", "failed", reason="disclosure_archive_unavailable"))
    complete = not failed_dates and _covered(since, cutoff, [*current, *coverage])
    documents.extend(offline)
    return EventRead(tuple(documents), tuple([*current, *coverage]), tuple(attempts), complete)
