"""财联社公开电报接力，仅以可核验的标识、发布时间与证券标签入库。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from html import unescape
import json
import re
from urllib.parse import urlsplit

from pymysql.err import OperationalError

from client.services.local_db import get_db
from client.services.market_feed_status import ensure_feed_status, feed_statement
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError, public_response, read_public_capability

_CREATE = """CREATE TABLE IF NOT EXISTS trade_fast_news_backup (
    news_id VARCHAR(32) PRIMARY KEY,
    published_at DATETIME NOT NULL,
    received_at DATETIME NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    url VARCHAR(700) NOT NULL,
    stock_codes JSON NOT NULL,
    fallback_reason VARCHAR(100) NULL,
    INDEX idx_fast_news_backup_time (published_at, news_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_INSERT = """INSERT INTO trade_fast_news_backup
(news_id,published_at,received_at,title,summary,url,stock_codes,fallback_reason)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE news_id=news_id"""
_CLS_MARKER = re.compile(r"__NEXT_DATA__\s*=")
_SYMBOL = re.compile(r"(sh|sz|bj)(\d{6})", re.IGNORECASE)
_SCOPE = "fast_news"


@dataclass(frozen=True)
class PublicNews:
    """一次公开电报读取的实际覆盖范围。"""

    items: list[dict]
    cursor: str | None
    covered_from: datetime | None
    covered_to: datetime | None


def _plain(value: object) -> str:
    return unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()


def _stock_codes(rows: object, targets: set[str]) -> list[str]:
    if not isinstance(rows, list):
        return []
    codes = set()
    for row in rows:
        raw = next((row.get(key) for key in ("stock_code", "secu_code", "code", "symbol")
                    if row.get(key)), "") if isinstance(row, dict) else row
        raw = str(raw or "")
        match = _SYMBOL.fullmatch(raw)
        if match:
            raw = f"{match[2]}.{match[1].upper()}"
        if raw.upper() in targets:
            codes.add(raw.upper())
    return sorted(codes)


def _eastmoney_original(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        link = urlsplit(value)
    except ValueError:
        return None
    if link.scheme in {"https", "http"} and link.hostname and link.hostname.endswith(".eastmoney.com"):
        match = re.fullmatch(r"/a/([0-9]+)\.html", link.path)
        if match:
            return f"https://finance.eastmoney.com/a/{match[1]}.html"
    return None


def cls_rolling_rows(html: str) -> list:
    """解析财联社公开页面的滚动列表。"""
    match = _CLS_MARKER.search(html)
    if not match:
        raise MarketReadError("source_payload_invalid")
    try:
        root, _ = json.JSONDecoder().raw_decode(html[match.end():].lstrip())
        rows = root["props"]["initialState"]["roll_data"]
    except (ValueError, TypeError, KeyError) as error:
        raise MarketReadError("source_payload_invalid") from error
    if not isinstance(rows, list) or not rows:
        raise MarketReadError("source_payload_invalid")
    return rows


def parse_cls_public(html: str, targets: set[str], cutoff: datetime) -> PublicNews:
    """读取公开页面的结构化列表，缺少有效覆盖时显式报告。"""
    rows = cls_rolling_rows(html)
    by_id: dict[str, dict] = {}
    has_valid_item = False
    for row in rows:
        if not isinstance(row, dict) or row.get("is_ad"):
            continue
        identifier = str(row.get("id") or "")
        if re.fullmatch(r"[1-9][0-9]{0,25}", identifier) is None or type(row.get("ctime")) not in (int, float):
            continue
        try:
            published = datetime.fromtimestamp(row["ctime"], BEIJING)
        except (ValueError, OSError, OverflowError):
            continue
        title = _plain(row.get("title"))
        brief = _plain(row.get("brief") or row.get("content"))
        if not title and not brief:
            continue
        has_valid_item = True
        if published > cutoff:
            continue
        by_id.setdefault(identifier, {
            "news_id": f"cls:{identifier}", "published_at": published.replace(tzinfo=None),
            "title": title or brief[:100], "summary": brief,
            "url": _eastmoney_original(row.get("shareurl")) or f"https://www.cls.cn/detail/{identifier}",
            "stock_codes": _stock_codes(row.get("stock_list"), targets),
        })
    if not has_valid_item:
        raise MarketReadError("source_payload_invalid")
    ordered = sorted(by_id.values(), key=lambda item: item["published_at"], reverse=True)
    if not ordered:
        return PublicNews([], None, None, None)
    return PublicNews(ordered, ordered[0]["news_id"].split(":", 1)[1],
                      ordered[-1]["published_at"], ordered[0]["published_at"])


@lru_cache(maxsize=1)
def ensure_news_backup() -> None:
    """创建站内备源记录表。"""
    ensure_feed_status()
    db = get_db("live")
    db.execute_update(_CREATE)
    if not db.execute("SHOW COLUMNS FROM trade_fast_news_backup LIKE 'fallback_reason'"):
        try:
            db.execute_update("ALTER TABLE trade_fast_news_backup ADD COLUMN fallback_reason VARCHAR(100) NULL")
        except OperationalError as exc:
            if not exc.args or exc.args[0] != 1060:
                raise


def collect_cls_news(targets: set[str], cutoff: datetime, since: datetime, *,
                     reason: str = "source_coverage_partial") -> int:
    """采集东方财富缺口中的电报，并独立记录实际可覆盖的范围。"""
    ensure_news_backup()
    db = get_db("live")
    def read() -> PublicNews:
        response = public_response("https://m.cls.cn/telegraph", 5.0)
        try:
            return parse_cls_public(response.content.decode("utf-8"), targets, cutoff)
        except UnicodeError as error:
            raise MarketReadError("source_payload_invalid") from error

    try:
        feed = read_public_capability("cls", _SCOPE, read)
    except MarketReadError as error:
        checked_at = datetime.now(BEIJING)
        db.execute_tx([feed_statement("cls", _SCOPE, checked_at, "source_unavailable", reason=error.reason)])
        return 0
    checked_at = datetime.now(BEIJING)
    scope = since.astimezone(BEIJING).replace(tzinfo=None)
    selected = [item for item in feed.items if item["published_at"] >= scope]
    complete = feed.covered_from is not None and feed.covered_from <= scope
    status = "partial"
    if complete:
        status = "available" if selected else "empty"
    records = [
        (_INSERT, (item["news_id"], item["published_at"], checked_at.replace(tzinfo=None),
                   item["title"], item["summary"], item["url"], json.dumps(item["stock_codes"]), reason))
        for item in selected
    ]
    records.append(feed_statement("cls", _SCOPE, checked_at, status, cursor=feed.cursor,
                                  covered_from=feed.covered_from, covered_to=feed.covered_to,
                                  reason=None if complete else "source_coverage_partial"))
    db.execute_tx(records)
    return len(selected)


def query_backup_news(code: str | None = None) -> list[dict]:
    """仅在证券标签确认时显示在该证券详情；公共市场页可查询全流。"""
    ensure_news_backup()
    where = "WHERE JSON_CONTAINS(stock_codes, %s)" if code else ""
    args = (json.dumps(code),) if code else ()
    rows = get_db("live").execute(
        f"""SELECT news_id,published_at,received_at,title,summary,url,fallback_reason FROM trade_fast_news_backup
        {where} ORDER BY published_at DESC,news_id DESC LIMIT 20""", args)
    return [{**row, "source": "cls", "fallback_from": "eastmoney",
             "published_at": row["published_at"].isoformat(sep=" ", timespec="seconds"),
             "received_at": row["received_at"].isoformat(sep=" ", timespec="seconds")}
            for row in rows]
