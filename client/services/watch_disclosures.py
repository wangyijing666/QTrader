"""关注证券公告、逐源游标和站内通知。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache
import logging
from threading import Lock

import httpx
from pymysql.err import OperationalError

from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.db_pool import get_connection
from client.services.local_db import get_db
from client.services.market_disclosure_sources import Disclosure, disclosure_hash, fetch_disclosures
from client.services.market_feed_status import ensure_feed_status, feed_statement, read_feed_status
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError
from client.services.market_aggregate import is_etf

logger = logging.getLogger(__name__)
_lock = Lock()
_DOCUMENT = """CREATE TABLE IF NOT EXISTS trade_disclosure_document (
    document_hash CHAR(64) PRIMARY KEY,
    title VARCHAR(240) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME NULL,
    received_at DATETIME NOT NULL,
    url VARCHAR(700) NOT NULL,
    INDEX idx_disclosure_document_date (disclosure_date,received_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_REFERENCE = """CREATE TABLE IF NOT EXISTS trade_disclosure_reference (
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    stock_code VARCHAR(24) NOT NULL,
    document_hash CHAR(64) NOT NULL,
    url VARCHAR(700) NOT NULL,
    fallback_reason VARCHAR(100) NULL,
    PRIMARY KEY (source,upstream_id,stock_code),
    INDEX idx_disclosure_reference_stock (stock_code,document_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_VENUES = {"SZ": "szse"}


@lru_cache(maxsize=1)
def ensure_watch_disclosures() -> None:
    """创建公告、来源索引及逐源覆盖记录。"""
    ensure_feed_status()
    db = get_db("live")
    db.execute_update(_DOCUMENT)
    db.execute_update(_REFERENCE)
    if not db.execute("SHOW COLUMNS FROM trade_disclosure_reference LIKE 'fallback_reason'"):
        try:
            db.execute_update("ALTER TABLE trade_disclosure_reference ADD COLUMN fallback_reason VARCHAR(100) NULL")
        except OperationalError as exc:
            if not exc.args or exc.args[0] != 1060:
                raise


def persist_disclosure_page(source: str, code: str, page: list[tuple[Disclosure, str]], now: datetime,
                            since: date, until: date, complete: bool, reason: str | None = None,
                            fallback_reason: str | None = None) -> None:
    """公告、关联、站内通知与成功游标使用同一事务提交。"""
    ensure_watch_disclosures()
    stamp = now.astimezone(BEIJING).replace(tzinfo=None)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for item, digest in page:
                cur.execute("""SELECT document_hash FROM trade_disclosure_reference
                    WHERE source=%s AND upstream_id=%s AND stock_code=%s FOR UPDATE""",
                    (source, item.upstream_id, item.code))
                prior = cur.fetchone()
                cur.execute("""INSERT IGNORE INTO trade_disclosure_document
                    (document_hash,title,disclosure_date,published_at,received_at,url)
                    VALUES (%s,%s,%s,%s,%s,%s)""",
                    (digest, item.title, item.disclosure_date, item.published_at, stamp, item.url))
                inserted = cur.rowcount == 1
                cur.execute("""INSERT INTO trade_disclosure_reference
                    (source,upstream_id,stock_code,document_hash,url,fallback_reason) VALUES (%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE document_hash=VALUES(document_hash),url=VALUES(url)""",
                    (source, item.upstream_id, item.code, digest, item.url, fallback_reason))
                if not inserted and item.published_at is not None:
                    cur.execute("UPDATE trade_disclosure_document SET published_at=%s "
                                "WHERE document_hash=%s AND published_at IS NULL", (item.published_at, digest))
                if inserted and not prior:
                    cur.execute("INSERT INTO app_notification (level,title,content,source) VALUES (%s,%s,%s,%s)",
                                ("info", item.title[:200],
                                 f"{item.code} {item.disclosure_date.isoformat()} {item.url}"[:1000],
                                 "market_disclosure"))
            status = ("available" if page else "empty") if complete else ("partial" if page else "source_unavailable")
            statement, args = feed_statement(
                source, "disclosure:" + code, now, status, cursor=until.isoformat() if complete else None,
                covered_from=datetime.combine(since, datetime.min.time()) if complete else None,
                covered_to=datetime.combine(until, datetime.min.time()) if complete else None,
                reason=reason,
            )
            cur.execute(statement, args)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _read_page(source: str, code: str, since: date, until: date, now: datetime,
               fallback_reason: str | None = None, *, coverage: dict | None = None) -> str | None:
    """复查已确认覆盖的末日，并保留整个连续覆盖区间。"""
    first_covered = since
    if coverage and coverage.get("covered_from") and coverage.get("covered_to"):
        prior_start = date.fromisoformat(coverage["covered_from"][:10])
        prior_end = date.fromisoformat(coverage["covered_to"][:10])
        if prior_start <= since <= prior_end <= until:
            first_covered = prior_start
            since = prior_end
    page: list[tuple[Disclosure, str]] = []
    issues = None
    try:
        entries, complete = fetch_disclosures(source, code, since, until)
        if not complete:
            issues = "source_coverage_partial"
        db = get_db("live")
        known = {(row["upstream_id"], row["url"]): row["document_hash"] for row in db.execute(
            "SELECT upstream_id,url,document_hash FROM trade_disclosure_reference WHERE source=%s AND stock_code=%s",
            (source, code))}
        for item in entries:
            try:
                digest = known.get((item.upstream_id, item.url)) or disclosure_hash(item.url)
            except MarketReadError as error:
                if error.reason == "source_excluded":
                    issues = error.reason
                    page.clear()
                    break
                issues = "disclosure_pdf_unavailable"
                continue
            page.append((item, digest))
    except (httpx.HTTPError, MarketReadError, ValueError, TypeError) as error:
        issues = error.reason if isinstance(error, MarketReadError) else "disclosure_source_unavailable"
    persist_disclosure_page(source, code, page, now, first_covered, until, issues is None, issues, fallback_reason)
    return issues


def collect_watch_disclosures(now: datetime | None = None) -> None:
    """独立于交易时段轮询关注证券，主源恢复后从其自身游标补采。"""
    now = now or datetime.now(BEIJING)
    if not _lock.acquire(blocking=False):
        return
    try:
        ensure_watch_disclosures()
        source = DataSourceManager().get_active()
        try:
            positions = source.get_positions()
        except (ValueError, RuntimeError, OSError):
            positions = None
        watch = get_db("live").execute("SELECT stock_code FROM trade_watchlist")
        codes = sorted({code for row in (positions or []) + watch
                        if (code := normalize_stock_code(row.get("stock_code", ""))) and not is_etf(code)})
        end = now.date()
        for code in codes:
            coverage = {row["source"]: row for row in read_feed_status("disclosure:" + code)}
            previously = coverage.get("cninfo", {}).get("cursor_id")
            try:
                since = date.fromisoformat(previously) if previously else end - timedelta(days=1)
            except ValueError:
                since = end - timedelta(days=1)
            if issue := _read_page("cninfo", code, since, end, now, coverage=coverage.get("cninfo")):
                vendor = _VENUES.get(code[7:])
                if vendor:
                    _read_page(vendor, code, since, end, now, fallback_reason=issue, coverage=coverage.get(vendor))
    finally:
        _lock.release()


def query_disclosures(code: str) -> dict:
    """读取证券关联的公告与各自来源的覆盖范围。"""
    ensure_watch_disclosures()
    rows = get_db("live").execute("""SELECT d.*,
        (SELECT GROUP_CONCAT(DISTINCT r.source ORDER BY r.source) FROM trade_disclosure_reference AS r
         WHERE r.document_hash=d.document_hash AND r.stock_code=%s) AS sources,
        (SELECT MAX(r.fallback_reason) FROM trade_disclosure_reference AS r
         WHERE r.document_hash=d.document_hash AND r.stock_code=%s) AS fallback_reason
        FROM trade_disclosure_document AS d
        WHERE EXISTS (SELECT 1 FROM trade_disclosure_reference AS r WHERE r.document_hash=d.document_hash AND r.stock_code=%s)
        ORDER BY d.disclosure_date DESC, d.published_at DESC, d.received_at DESC LIMIT 30""", (code, code, code))
    items = [{
        "id": row["document_hash"], "title": row["title"], "date": row["disclosure_date"].isoformat(),
        "published_at": row["published_at"].isoformat(sep=" ") if row["published_at"] else None,
        "received_at": row["received_at"].isoformat(sep=" "), "url": row["url"],
        "sources": (row["sources"] or "").split(","),
        "fallback_from": "cninfo" if row["fallback_reason"] else None, "fallback_reason": row["fallback_reason"],
    } for row in rows]
    return {"items": items, "coverage": read_feed_status("disclosure:" + code)}
