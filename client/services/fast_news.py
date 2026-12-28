"""东方财富快讯：盘中匹配关注标的，按新闻 ID 增量入库。"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time
from html import unescape
from functools import lru_cache
import json
import logging
import re
from threading import Event, Lock
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests
from pymysql.err import MySQLError, OperationalError

from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress
from client.services.local_db import get_db
from client.services.market_feed_status import ensure_feed_status, feed_statement
from client.services.market_news_backup import collect_cls_news, query_backup_news
from client.services.market_read_budget import (
    MarketReadError, check_public_rate_limit, public_source_excluded, read_public_capability, require_public_ready,
)
from client.services.trading_calendar import is_degraded, is_trading_day

logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
FEED_URL = "https://np-weblist.eastmoney.com/comm/web/getFastNewsZhibo"
PAGE_SIZE = 100
MAX_PAGES = 12
_START = time(9)
_END = time(16)
_collect_lock = Lock()
_history_lock = Lock()


@dataclass(frozen=True)
class FastNews:
    """一条快讯及其命中的全部关注标的。"""

    news_id: str
    published_at: datetime
    title: str
    summary: str
    stock_codes: tuple[str, ...]


@dataclass(frozen=True)
class FastNewsScan:
    """一轮读取结果，包含可用于下一轮的流头与覆盖情况。"""

    head_id: str | None
    items: tuple[FastNews, ...]
    pages: int
    caught_up: bool
    next_cursor: str = ""


@dataclass(frozen=True)
class FastNewsGap:
    """未扫完的范围，使用当时的关注列表与发布时间上界。"""
    cutoff: str
    codes: list[str]
    stop_id: str | None
    cursor: str = ""
    scope_verified: bool = True
    position_codes: list[str] | None = None
    watchlist_codes: list[str] | None = None
    observed_head_id: str | None = None
    seeking_head: bool = False
    since: str | None = None


@dataclass
class FastNewsProgress:
    """当日最新已读位置，以及独立保存的历史缺口。"""
    head_id: str | None
    pending: list[FastNewsGap]
    latest_window: FastNewsGap | None = None


def _fetch_page(session: requests.Session, cursor: str) -> tuple[list[dict[str, Any]], str]:
    require_public_ready("eastmoney")
    response = session.get(
        FEED_URL,
        params={
            "client": "web", "biz": "web_724", "sortEnd": cursor,
            "pageSize": PAGE_SIZE, "req_trace": uuid4().hex,
        },
        headers={"Referer": "https://kuaixun.eastmoney.com/qqyh.html"},
        timeout=(4, 6),
    )
    check_public_rate_limit("eastmoney", response.status_code, response.headers.get("Retry-After", ""))
    response.raise_for_status()
    payload = response.json()
    if str(payload.get("code")) != "1":
        raise ValueError("东方财富快讯未返回成功状态")
    data = payload["data"]
    rows = data["fastNewsList"]
    if not isinstance(rows, list):
        raise ValueError("东方财富快讯列表格式异常")
    return rows, str(data.get("sortEnd") or "")


def _plain_text(value: str | None) -> str:
    return unescape(re.sub(r"<[^>]+>", "", value or "")).strip()


def _security_tags(codes: set[str]) -> dict[str, str]:
    tags = {}
    markets = {"SH": "1", "SZ": "0", "BJ": "0"}
    for raw in codes:
        code = normalize_stock_code(raw)
        if code and (market := markets.get(code[7:])):
            tags[f"{market}.{code[:6]}"] = code
    return tags


def scan_fast_news(codes: set[str], now: datetime, after_id: str | None = None,
                   *, cursor: str = "", since: datetime | None = None) -> FastNewsScan:
    """从指定位置回扫到上次快讯 ID 或当日开盘，最多十二页，不落库。"""
    tags = _security_tags(codes)
    if not tags:
        return FastNewsScan(None, (), 0, True)

    def read() -> FastNewsScan:
        try:
            return _scan_fast_news(tags, now, after_id, cursor, since)
        except requests.RequestException as error:
            raise MarketReadError("source_unavailable") from error
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise MarketReadError("source_payload_invalid") from error

    return read_public_capability("eastmoney", "fast_news", read)


def _scan_fast_news(tags: dict[str, str], now: datetime, after_id: str | None, cursor: str,
                    since: datetime | None) -> FastNewsScan:
    cutoff = now.astimezone(SHANGHAI)
    start = since or datetime.combine(cutoff.date(), _START, SHANGHAI)
    items: dict[str, FastNews] = {}
    head_id = None
    seen_cursors = {cursor}
    with requests.Session() as session:
        for page in range(1, MAX_PAGES + 1):
            rows, next_cursor = _fetch_page(session, cursor)
            before_open = False
            for row in rows:
                news_id = str(row["code"])
                if not re.fullmatch(r"[0-9]{1,32}", news_id):
                    raise ValueError("东方财富快讯 ID 格式异常")
                published = datetime.fromisoformat(row["showTime"])
                published = (published.astimezone(SHANGHAI) if published.tzinfo
                             else published.replace(tzinfo=SHANGHAI))
                if published > cutoff:
                    continue
                if head_id is None and published >= start:
                    head_id = news_id
                if news_id == after_id:
                    return FastNewsScan(head_id, tuple(items.values()), page, True)
                if published < start:
                    before_open = True
                    continue
                matched = tuple(sorted({tags[tag] for tag in row.get("stockList") or [] if tag in tags}))
                if matched:
                    title, summary = _plain_text(row.get("title")), _plain_text(row.get("summary"))
                    if title or summary:
                        items.setdefault(news_id, FastNews(
                            news_id, published.replace(tzinfo=None), title, summary, matched,
                        ))
            if before_open:
                return FastNewsScan(head_id, tuple(items.values()), page, True)
            if not rows or not next_cursor:
                return FastNewsScan(head_id, tuple(items.values()), page, False, cursor)
            if next_cursor in seen_cursors:
                raise ValueError("东方财富快讯分页游标未推进")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
    return FastNewsScan(head_id, tuple(items.values()), MAX_PAGES, False, cursor)


_INSERT = """INSERT INTO trade_fast_news (news_id, published_at, title, summary, stock_codes, received_at)
VALUES (%s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE news_id = news_id"""


@lru_cache(maxsize=1)
def _ensure_receipts() -> None:
    """为存量快讯保留未知入库时间，新条目记录真实写入时间。"""
    ensure_feed_status()
    db = get_db("live")
    if not db.execute("SHOW COLUMNS FROM trade_fast_news LIKE 'received_at'"):
        try:
            db.execute_update("ALTER TABLE trade_fast_news ADD COLUMN received_at DATETIME NULL")
        except OperationalError as error:
            if not error.args or error.args[0] != 1060:
                raise


def _insert_args(item: FastNews, received_at: datetime) -> tuple[Any, ...]:
    return (item.news_id, item.published_at, item.title, item.summary,
            json.dumps(item.stock_codes), received_at.replace(tzinfo=None))


def _load_progress(now: datetime) -> FastNewsProgress:
    rows = get_db("live").execute(
        "SELECT head_id, pending, latest_window FROM trade_fast_news_progress WHERE trade_date = %s",
        (now.date(),),
    )
    if not rows:
        return FastNewsProgress(None, [])
    row = rows[0]
    window = FastNewsGap(**json.loads(row["latest_window"])) if row["latest_window"] else None
    return FastNewsProgress(row["head_id"], [FastNewsGap(**gap) for gap in json.loads(row["pending"])], window)


def _save_progress(now: datetime, progress: FastNewsProgress, items: tuple[FastNews, ...] = (),
                   *, received_at: datetime | None = None) -> None:
    """快讯和游标在同一事务提交，写库失败不会跳过新闻。"""
    _ensure_receipts()
    covered = not progress.pending and bool(progress.latest_window)
    reason = "watch_scope_partial" if any(not gap.scope_verified for gap in progress.pending) else (
        "source_coverage_partial" if progress.pending else None
    )
    status = ("available" if items else "empty") if covered else "partial"
    boundary = datetime.fromisoformat(progress.latest_window.cutoff).replace(tzinfo=None) if covered else None
    receipt = received_at or now
    statements = [(_INSERT, _insert_args(item, receipt)) for item in items]
    if receipt.date() == now.date():
        statements.append(feed_statement("eastmoney", "fast_news", receipt, status, cursor=progress.head_id,
                          covered_from=datetime.combine(now.date(), _START) if covered else None,
                          covered_to=boundary, reason=reason))
    get_db("live").execute_tx([*statements,
        ("""INSERT INTO trade_fast_news_progress (trade_date, head_id, pending, latest_window)
        VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE head_id = VALUES(head_id),
        pending = VALUES(pending), latest_window = VALUES(latest_window)""",
         (now.date(), progress.head_id, json.dumps([asdict(gap) for gap in progress.pending]),
          json.dumps(asdict(progress.latest_window)) if progress.latest_window else None)),
    ])


def query_fast_news(code: str | None) -> list[dict[str, Any]]:
    """查询已收录的主备快讯，同时保留原文、发布时间和采集时间。"""
    _ensure_receipts()
    where = "WHERE JSON_CONTAINS(stock_codes, %s)" if code else ""
    rows = get_db("live").execute(
        f"""SELECT news_id,published_at,received_at,title,summary FROM trade_fast_news
        {where} ORDER BY published_at DESC,news_id DESC LIMIT 20""",
        (json.dumps(code),) if code else (),
    )
    primary = [{
        "news_id": row["news_id"], "published_at": row["published_at"].isoformat(sep=" ", timespec="seconds"),
        "received_at": row["received_at"].isoformat(sep=" ", timespec="seconds") if row["received_at"] else None,
        "title": row["title"], "summary": row["summary"], "source": "eastmoney",
        "url": f'https://finance.eastmoney.com/a/{row["news_id"]}.html',
    } for row in rows]
    by_original = {row["url"]: {**row, "sources": ["eastmoney"]} for row in primary}
    for row in query_backup_news(code):
        existing = by_original.get(row["url"])
        if existing is None:
            by_original[row["url"]] = {**row, "sources": ["cls"]}
        else:
            existing["sources"] = list(dict.fromkeys([*existing["sources"], "cls"]))
    return sorted(by_original.values(), key=lambda row: row["published_at"], reverse=True)[:10]


def _scope_codes(rows: list[dict] | None) -> list[str] | None:
    if rows is None:
        return None
    return sorted({code for row in rows if (code := normalize_stock_code(row.get("stock_code", "")))})


def collect_fast_news_tick(*, now: datetime | None = None) -> None:
    """盘中匹配当时的关注范围，并记录未完成的扫描。"""
    now = now or datetime.now(SHANGHAI)
    minute = now.time().replace(second=0, microsecond=0)
    if not _START <= minute <= _END:
        return
    if is_degraded(now.date()):
        raise RuntimeError("交易日历未就绪，跳过本轮快讯采集")
    if not is_trading_day(now.date()):
        return
    with _collect_lock:
        try:
            positions = _scope_codes(DataSourceManager().get_active().get_positions())
        except (OSError, RuntimeError, ValueError, MySQLError):
            positions = None
        try:
            watchlist = _scope_codes(get_db("live").execute("SELECT stock_code FROM trade_watchlist"))
        except (OSError, RuntimeError, ValueError, MySQLError):
            watchlist = None
        codes = sorted(set(positions or ()) | set(watchlist or ()))
        progress = _load_progress(now)
        attempt = FastNewsGap(now.isoformat(), codes, progress.head_id,
                              scope_verified=positions is not None and watchlist is not None,
                              position_codes=positions, watchlist_codes=watchlist)
        if not codes:
            if not attempt.scope_verified:
                progress.pending.append(attempt)
            progress.latest_window = attempt
            _save_progress(now, progress)
            return
        # 相同范围的失败重试由本轮覆盖，已有非空游标的独立缺口保持不变。
        previous = [gap for gap in progress.pending
                    if gap.cursor or not gap.scope_verified or gap.codes != codes or gap.stop_id != progress.head_id]
        _save_progress(now, FastNewsProgress(progress.head_id, [*previous, attempt], attempt))
        beginning = datetime.combine(now.date(), _START, SHANGHAI)
        try:
            result = scan_fast_news(set(codes), now, progress.head_id)
        except MarketReadError as error:
            get_db("live").execute_tx([feed_statement("eastmoney", "fast_news", now, "source_unavailable",
                                                       reason=error.reason)])
            collect_cls_news(set(codes), now, beginning, reason=error.reason)
            if error.reason == "source_excluded":
                return
            raise
        attempt = replace(attempt, observed_head_id=result.head_id)
        if result.caught_up and attempt.scope_verified:
            previous = [gap for gap in previous if not gap.scope_verified or gap.codes != codes
                        or gap.stop_id != progress.head_id or datetime.fromisoformat(gap.cutoff) > now]
        else:
            previous.append(replace(attempt, cursor=result.next_cursor))
            logger.warning("东方财富快讯：关注范围或扫描未完整，保留缺口")
        head = progress.head_id
        if not previous and attempt.observed_head_id:
            head = attempt.observed_head_id
        _save_progress(now, FastNewsProgress(head, previous, attempt), result.items)
        if not result.caught_up:
            collect_cls_news(set(codes), now, beginning)
        if result.items:
            logger.info("东方财富快讯：匹配 %d 条，扫描 %d 页", len(result.items), result.pages)


def _closing_gap(progress: FastNewsProgress, close: datetime, now: datetime) -> FastNewsGap | None:
    """收尾轮缺失时沿用当天最后记录的范围，同时保留范围是否已核实。"""
    last = progress.latest_window
    if (now < close or not last or datetime.fromisoformat(last.cutoff) >= close
            or (last.scope_verified and not last.codes)):
        return None
    return replace(last, cutoff=close.isoformat(), cursor="", stop_id=progress.head_id,
                   observed_head_id=None, seeking_head=False, since=last.cutoff)


def watch_backfill_coverage(day: date, *, now: datetime | None = None) -> dict[str, Any]:
    """只读预览所选日期已归档的关注范围和可续扫缺口。"""
    now = now or datetime.now(SHANGHAI)
    if day > now.date():
        raise ValueError("补采日期不能晚于北京时间今天")
    close = datetime.combine(day, _END, SHANGHAI)
    progress = _load_progress(close)
    last = progress.latest_window
    tail = _closing_gap(progress, close, now)
    pending = [*progress.pending, tail] if tail else progress.pending
    unknown = sum(not gap.scope_verified for gap in pending)
    reason = ""
    if not last and not pending:
        reason = "当天没有归档的持仓和自选范围，无法补采关注快讯。"
    elif unknown:
        reason = f"{unknown} 段的历史持仓或自选范围未核实，这些时段暂时无法补采。"
    elif not pending:
        reason = "已记录的时段没有待补缺口。"
    return {"trade_date": day.isoformat(), "cutoff": last.cutoff if last else None,
            "watch_count": len(last.codes) if last and last.scope_verified else None,
            "pending_windows": len(pending) - unknown, "unverified_windows": unknown,
            "tail_missing": tail is not None, "can_backfill": len(pending) > unknown, "reason": reason}


def _backfill_segment(stamp: datetime, progress: FastNewsProgress, now: datetime, *,
                      receipt_clock: Callable[[], datetime] | None = None,
                      visited: set[tuple[str, str | None, tuple[str, ...], str]] | None = None) -> tuple[int, int, bool]:
    """最多扫描十二页，原文和新的游标在同一事务里落库。"""
    close = datetime.combine(stamp.date(), _END, SHANGHAI)
    tail = _closing_gap(progress, close, now)
    if tail and tail.scope_verified:
        progress.pending.append(tail)
        progress.latest_window = tail
        _save_progress(stamp, progress, **({"received_at": now} if receipt_clock else {}))
    candidate = next((i for i, gap in enumerate(progress.pending) if gap.scope_verified), None)
    if candidate is None:
        return 0, 0, False
    gap = progress.pending[candidate]
    if visited is not None:
        position = (gap.cutoff, gap.stop_id, tuple(gap.codes), gap.cursor)
        if position in visited:
            return 0, 0, False
        visited.add(position)
    bounds = {"since": datetime.fromisoformat(gap.since)} if gap.since else {}
    result = scan_fast_news(set(gap.codes), datetime.fromisoformat(gap.cutoff), gap.stop_id, cursor=gap.cursor, **bounds)
    seeking = not gap.cursor or gap.seeking_head
    observed = gap.observed_head_id or (result.head_id if seeking else None)
    if result.caught_up:
        del progress.pending[candidate]
    else:
        progress.pending[candidate] = replace(gap, cursor=result.next_cursor, observed_head_id=observed,
                                              seeking_head=seeking and observed is None)
    latest = progress.latest_window
    if latest and latest.cutoff == gap.cutoff and observed:
        progress.latest_window = latest = replace(latest, observed_head_id=observed)
    if not progress.pending and latest and latest.scope_verified and latest.observed_head_id:
        progress.head_id = latest.observed_head_id
    _save_progress(stamp, progress, result.items, **({"received_at": receipt_clock()} if receipt_clock else {}))
    logger.info("东方财富快讯补扫：匹配 %d 条，剩余缺口 %d 段", len(result.items), len(progress.pending))
    advanced = result.caught_up or bool(result.next_cursor and result.next_cursor != gap.cursor)
    return len(result.items), result.pages, advanced


def backfill_fast_news_gaps(*, now: datetime | None = None) -> None:
    """盘后定时只重试当日的一段缺口。"""
    now = now or datetime.now(SHANGHAI)
    if now.time() <= time(15, 0, 59) or public_source_excluded("eastmoney", "fast_news"):
        return
    with _collect_lock:
        _backfill_segment(now, _load_progress(now), now)


def backfill_watch_day(day: date, cancel: Event, *, now: datetime | None = None,
                       progress_update: CollectionProgressCallback | None = None) -> dict[str, Any]:
    """手动续跑目标日可核实的缺口，来源无法继续或用户停止时保留断点。"""
    def clock() -> datetime:
        return now or datetime.now(SHANGHAI)

    stamp = datetime.combine(day, _END, SHANGHAI)
    coverage = watch_backfill_coverage(day, now=clock())
    matched = pages = 0
    visited: set[tuple[str, str | None, tuple[str, ...], str]] = set()
    reason = ""
    while coverage["can_backfill"] and not cancel.is_set():
        publish_collection_progress(progress_update, "补扫当日关注快讯", "天", total=1, current=day.isoformat(),
                                    metrics={"已扫描": (pages, "页"), "匹配快讯": (matched, "条"),
                                             "可补区间": (coverage["pending_windows"], "段")})
        if public_source_excluded("eastmoney", "fast_news"):
            reason = "东方财富快讯源当前已停用，缺口保留待续。"
            break
        with (_collect_lock if day == clock().date() else _history_lock):
            progress = _load_progress(stamp)
            try:
                count, scanned, advanced = _backfill_segment(stamp, progress, clock(), receipt_clock=clock,
                                                             visited=visited)
            except MarketReadError as error:
                reason = f"快讯来源未完成扫描（{error.reason}），缺口保留待续。"
                break
        matched += count
        pages += scanned
        coverage = watch_backfill_coverage(day, now=clock())
        if coverage["can_backfill"] and not advanced:
            reason = "快讯来源未返回更早的分页，缺口保留待续。"
            break
    coverage = watch_backfill_coverage(day, now=clock())
    remaining = coverage["pending_windows"] + coverage["unverified_windows"]
    incomplete = bool(remaining or coverage["cutoff"] is None)
    return {"matched": matched, "pages": pages, "remaining_windows": remaining,
            "unverified_windows": coverage["unverified_windows"],
            "cancelled": cancel.is_set(), "postponed": incomplete and not cancel.is_set(),
            "reason": reason or (coverage["reason"] if incomplete else None)}
