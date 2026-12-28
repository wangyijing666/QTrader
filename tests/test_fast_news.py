"""验证关注股快讯的匹配、增量边界及持久化。"""

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import requests
from flask import Flask

from client.services import fast_news


def test_scan_matches_only_security_tags_and_stops_at_previous_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """只匹配真实证券标签，去掉重复 ID，并在上轮流头停止。"""
    calls = []
    rows = [
        {"code": "10", "showTime": "2026-11-12 13:04:00", "title": "<b>测试快讯</b>",
         "stockList": ["1.510910", "0.002409", "90.BK0506", "1.600001"]},
        {"code": "9", "showTime": "2026-11-12 13:03:00", "title": "提到了 002409",
         "stockList": ["90.BK0506", "1.002409"]},
        {"code": "8", "showTime": "2026-11-12 12:43:00", "summary": "午间资讯",
         "stockList": ["0.002409"]},
    ]

    def fetch(_session: requests.Session, cursor: str) -> tuple[list[dict[str, Any]], str]:
        calls.append(cursor)
        if not cursor:
            return rows, "next"
        return [rows[2], {**rows[0], "code": "7"}, {**rows[0], "code": "6"}], "older"

    monkeypatch.setattr(fast_news, "_fetch_page", fetch)
    now = datetime(2026, 11, 12, 13, 5, tzinfo=fast_news.SHANGHAI)
    result = fast_news.scan_fast_news({"510910.SH", "002409.SZ"}, now, after_id="7")

    assert calls == ["", "next"]
    assert result.caught_up and result.head_id == "10"
    assert [(r.news_id, r.stock_codes) for r in result.items] == [
        ("10", ("002409.SZ", "510910.SH")), ("8", ("002409.SZ",)),
    ]
    assert result.items[0].title == "测试快讯"


def test_scan_reports_unconfirmed_coverage_at_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """在未找到流头或开盘时间时，达到页数上限必须报告覆盖未确认。"""
    monkeypatch.setattr(fast_news, "MAX_PAGES", 1)
    monkeypatch.setattr(fast_news, "_fetch_page", lambda *_args: (
        [{"code": "10", "showTime": "2026-11-12 10:04:00", "title": "快讯", "stockList": []}],
        "next",
    ))
    now = datetime(2026, 11, 12, 10, 5, tzinfo=fast_news.SHANGHAI)

    result = fast_news.scan_fast_news({"002409.SZ"}, now, after_id="7")

    assert not result.caught_up and result.head_id == "10" and result.pages == 1
    assert result.next_cursor == "next"


@pytest.mark.parametrize("hour,minute", [(8, 59), (16, 1), (18, 0)])
def test_tick_skips_outside_market_session(monkeypatch: pytest.MonkeyPatch, hour: int, minute: int) -> None:
    """首期采集窗口之外不读取关注标的或快讯。"""
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 11, 12, hour, minute, tzinfo=tz)

    def forbidden() -> Any:
        pytest.fail("非交易时段读取了持仓")

    monkeypatch.setattr(fast_news, "datetime", FixedClock)
    monkeypatch.setattr(fast_news, "DataSourceManager", forbidden)

    fast_news.collect_fast_news_tick()


def test_tick_does_not_advance_after_storage_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """入库失败不会前移快讯流头。"""
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 11, 12, 13, 5, tzinfo=tz)

    class Source:
        def get_active(self) -> "Source":
            return self

        def get_positions(self) -> list[dict[str, str]]:
            return [{"stock_code": "510910.SH"}]

        def execute(self, _sql: str) -> list[dict[str, str]]:
            return [{"stock_code": "002409.SZ"}]

    def scan(codes: set[str], _now: datetime, after_id: str | None) -> fast_news.FastNewsScan:
        assert codes == {"510910.SH", "002409.SZ"}
        assert after_id == "old"
        return fast_news.FastNewsScan("new", (), 1, True)

    saved = []

    def save(_now: datetime, progress: fast_news.FastNewsProgress,
             _items: tuple[fast_news.FastNews, ...] = ()) -> None:
        if progress.head_id == "new":
            raise RuntimeError("数据库不可用")
        saved.append(progress)

    monkeypatch.setattr(fast_news, "datetime", FixedClock)
    monkeypatch.setattr(fast_news, "is_degraded", lambda _day: False)
    monkeypatch.setattr(fast_news, "is_trading_day", lambda _day: True)
    monkeypatch.setattr(fast_news, "DataSourceManager", Source)
    monkeypatch.setattr(fast_news, "get_db", lambda _mode: Source())
    monkeypatch.setattr(fast_news, "_load_progress", lambda _now: fast_news.FastNewsProgress("old", []))
    monkeypatch.setattr(fast_news, "scan_fast_news", scan)
    monkeypatch.setattr(fast_news, "_save_progress", save)

    with pytest.raises(RuntimeError, match="数据库不可用"):
        fast_news.collect_fast_news_tick()

    assert saved[0].head_id == "old"
    assert saved[0].pending[0].stop_id == "old"


@pytest.mark.parametrize("hour,minute,missing", [
    (9, 10, "positions"), (11, 45, "watchlist"), (15, 10, "positions"), (16, 0, "watchlist"),
])
def test_extended_window_keeps_last_complete_head_if_scope_is_partial(
    monkeypatch: pytest.MonkeyPatch, hour: int, minute: int, missing: str,
) -> None:
    now = datetime(2026, 11, 26, hour, minute, 4, tzinfo=fast_news.SHANGHAI)
    expected = ["002409.SZ"] if missing == "positions" else ["600519.SH"]

    class Source:
        def get_active(self) -> "Source":
            return self

        def get_positions(self) -> list[dict] | None:
            return None if missing == "positions" else [{"stock_code": "600519.SH"}]

        def execute(self, _query: str) -> list[dict]:
            if missing == "watchlist":
                raise RuntimeError("自选范围读取失败")
            return [{"stock_code": "002409.SZ"}]

    def scan(codes: set[str], cutoff: datetime, head_id: str | None) -> fast_news.FastNewsScan:
        assert codes == set(expected)
        assert cutoff == now and head_id == "old"
        return fast_news.FastNewsScan("new", (), 1, True)

    changes = []

    def save(_stamp: datetime, progress: fast_news.FastNewsProgress,
             _items: tuple[fast_news.FastNews, ...] = ()) -> None:
        changes.append(progress)

    monkeypatch.setattr(fast_news, "is_degraded", lambda _day: False)
    monkeypatch.setattr(fast_news, "is_trading_day", lambda _day: True)
    monkeypatch.setattr(fast_news, "DataSourceManager", Source)
    monkeypatch.setattr(fast_news, "get_db", lambda _mode: Source())
    monkeypatch.setattr(fast_news, "_load_progress", lambda _stamp: fast_news.FastNewsProgress("old", []))
    monkeypatch.setattr(fast_news, "_save_progress", save)
    monkeypatch.setattr(fast_news, "scan_fast_news", scan)
    fast_news.collect_fast_news_tick(now=now)

    progress = changes[-1]
    assert progress.head_id == "old" and len(progress.pending) == 1
    gap = progress.pending[0]
    assert gap.position_codes == (None if missing == "positions" else expected)
    assert gap.watchlist_codes == (None if missing == "watchlist" else expected)


def test_recovered_primary_resumes_its_own_head_after_cls_takes_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """财联社接力时保留东方财富的缺口，后者恢复后从自己的流头回扫。"""
    now = datetime(2026, 11, 26, 11, 45, tzinfo=fast_news.SHANGHAI)
    code = "000001.SZ"
    progress = fast_news.FastNewsProgress("old", [])
    scans: list[datetime] = []
    backups: list[tuple[set[str], datetime, datetime, str]] = []

    class WatchScope:
        def get_active(self) -> "WatchScope":
            return self

        def get_positions(self) -> list[dict[str, str]]:
            return [{"stock_code": code}]

        def execute(self, _query: str) -> list[dict[str, str]]:
            return []

        def execute_tx(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
            assert statements == [fast_news.feed_statement("eastmoney", "fast_news", now, "source_unavailable",
                                                            reason="source_timeout")]

    def save(_checked_at: datetime, state: fast_news.FastNewsProgress,
             _items: tuple[fast_news.FastNews, ...] = ()) -> None:
        nonlocal progress
        progress = state

    def scan(codes: set[str], cutoff: datetime, head: str | None) -> fast_news.FastNewsScan:
        assert codes == {code} and head == "old"
        scans.append(cutoff)
        if cutoff == now:
            raise fast_news.MarketReadError("source_timeout")
        return fast_news.FastNewsScan("new", (), 1, True)

    def backup(targets: set[str], cutoff: datetime, since: datetime, *, reason: str) -> int:
        backups.append((targets, cutoff, since, reason))
        return 0

    monkeypatch.setattr(fast_news, "is_degraded", lambda _day: False)
    monkeypatch.setattr(fast_news, "is_trading_day", lambda _day: True)
    monkeypatch.setattr(fast_news, "DataSourceManager", WatchScope)
    monkeypatch.setattr(fast_news, "get_db", lambda _mode: WatchScope())
    monkeypatch.setattr(fast_news, "_load_progress", lambda _stamp: progress)
    monkeypatch.setattr(fast_news, "_save_progress", save)
    monkeypatch.setattr(fast_news, "scan_fast_news", scan)
    monkeypatch.setattr(fast_news, "collect_cls_news", backup)

    with pytest.raises(fast_news.MarketReadError, match="source_timeout"):
        fast_news.collect_fast_news_tick(now=now)
    assert progress.head_id == "old" and progress.pending[0].stop_id == "old"
    assert backups == [({code}, now, now.replace(hour=9, minute=0), "source_timeout")]

    later = now + timedelta(minutes=2)
    fast_news.collect_fast_news_tick(now=later)

    assert progress.head_id == "new" and progress.pending == []
    assert scans == [now, later] and len(backups) == 1


def test_backfill_uses_saved_scope_and_does_not_fetch_when_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘后从记录的分页位置继续，只按盘中记录的关注范围与时间补扫。"""
    now = datetime(2026, 11, 12, 15, 5, tzinfo=fast_news.SHANGHAI)
    cutoff = now.replace(minute=0)
    pending = fast_news.FastNewsGap(cutoff.isoformat(), ["002409.SZ"], "old", "saved")
    progress = fast_news.FastNewsProgress("new", [pending], pending)
    calls = []

    def scan(codes: set[str], at: datetime, after_id: str | None, *, cursor: str) -> fast_news.FastNewsScan:
        calls.append((codes, at, after_id, cursor))
        return fast_news.FastNewsScan("ignored", (), 1, True)

    def save(_now: datetime, state: fast_news.FastNewsProgress,
             _items: tuple[fast_news.FastNews, ...] = ()) -> None:
        progress.pending = state.pending
        assert state.head_id == "new"

    monkeypatch.setattr(fast_news, "_load_progress", lambda _now: progress)
    monkeypatch.setattr(fast_news, "_save_progress", save)
    monkeypatch.setattr(fast_news, "scan_fast_news", scan)
    fast_news.backfill_fast_news_gaps(now=now)
    fast_news.backfill_fast_news_gaps(now=now)
    assert calls == [({"002409.SZ"}, cutoff, "old", "saved")]
    assert not progress.pending


def test_backfill_advances_head_after_completing_last_verified_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """续页完成后以先前已实际看到的流头提交完整覆盖。"""
    now = datetime(2026, 11, 26, 15, 5, tzinfo=fast_news.SHANGHAI)
    cutoff = now.replace(minute=4)
    pending = fast_news.FastNewsGap(
        cutoff.isoformat(), ["002409.SZ"], "old", "saved", observed_head_id="newest",
    )
    progress = fast_news.FastNewsProgress("old", [pending], pending)
    saved = []
    monkeypatch.setattr(fast_news, "_load_progress", lambda _now: progress)
    monkeypatch.setattr(fast_news, "scan_fast_news", lambda *_args, **_kwargs:
                        fast_news.FastNewsScan("older_page", (), 1, True))
    monkeypatch.setattr(fast_news, "_save_progress", lambda _now, state, _items: saved.append(state))

    fast_news.backfill_fast_news_gaps(now=now)

    assert len(saved) == 1 and saved[0].head_id == "newest" and not saved[0].pending


def test_full_rescan_clears_overlapping_verified_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """同标的同游标的更晚完整扫描覆盖之前的可确认缺口。"""
    now = datetime(2026, 11, 26, 12, 5, tzinfo=fast_news.SHANGHAI)
    pending = fast_news.FastNewsGap(now.replace(minute=3).isoformat(), ["002409.SZ"], "old", "saved")

    class Source:
        def get_active(self) -> "Source":
            return self

        def get_positions(self) -> list[dict[str, str]]:
            return [{"stock_code": "002409.SZ"}]

        def execute(self, _query: str) -> list[dict[str, str]]:
            return []

    saved = []
    monkeypatch.setattr(fast_news, "is_degraded", lambda _day: False)
    monkeypatch.setattr(fast_news, "is_trading_day", lambda _day: True)
    monkeypatch.setattr(fast_news, "DataSourceManager", Source)
    monkeypatch.setattr(fast_news, "get_db", lambda _mode: Source())
    monkeypatch.setattr(fast_news, "_load_progress", lambda _now: fast_news.FastNewsProgress("old", [pending]))
    monkeypatch.setattr(fast_news, "scan_fast_news", lambda *_args:
                        fast_news.FastNewsScan("newest", (), 1, True))
    monkeypatch.setattr(fast_news, "_save_progress", lambda _now, state, _items=(): saved.append(state))

    fast_news.collect_fast_news_tick(now=now)

    assert saved[-1].head_id == "newest" and not saved[-1].pending


def test_mysql_rolls_back_fast_news_and_coverage_if_progress_write_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """进度写入中断时回滚快讯和覆盖记录，按原流头重试后一起提交。"""
    from pymysql.err import MySQLError

    from client.services.db_pool import DB_CONFIG
    from client.services.market_feed_status import feed_statement, read_feed_status

    assert str(DB_CONFIG["database"]).endswith("_test")
    nonce = uuid4().hex
    scope = f"news_test:{nonce[:14]}"
    news_id = str(uuid4().int)[:24]
    now = datetime(2001, 1, 4, 10, 0, tzinfo=fast_news.SHANGHAI)
    earlier = now.replace(minute=0, hour=9)
    codes = ["000001.SZ"]
    old = fast_news.FastNewsProgress(nonce, [], fast_news.FastNewsGap(earlier.isoformat(), codes, None))
    latest = fast_news.FastNewsProgress(news_id, [], fast_news.FastNewsGap(now.isoformat(), codes, old.head_id))
    item = fast_news.FastNews(news_id, now.replace(tzinfo=None), "测试标题", "测试摘要", tuple(codes))
    db = fast_news.get_db("live")
    execute_tx = db.execute_tx

    def scoped_statement(source: str, _scope: str, checked_at: datetime, status: str,
                         **kwargs: Any) -> tuple[str, tuple[Any, ...]]:
        return feed_statement(source, scope, checked_at, status, **kwargs)

    def fail_progress_write(statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        assert statements[-1][0].startswith("INSERT INTO trade_fast_news_progress")
        execute_tx([*statements[:-1], ("SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'fast news interrupted'", ())])

    monkeypatch.setattr(fast_news, "feed_statement", scoped_statement)
    fast_news._ensure_receipts()
    assert fast_news._load_progress(now).head_id is None
    try:
        fast_news._save_progress(earlier, old)
        previous_coverage = read_feed_status(scope)
        assert previous_coverage[0]["cursor_id"] == old.head_id
        with monkeypatch.context() as patch:
            patch.setattr(db, "execute_tx", fail_progress_write)
            with pytest.raises(MySQLError, match="fast news interrupted"):
                fast_news._save_progress(now, latest, (item,))

        assert fast_news._load_progress(now) == old
        assert read_feed_status(scope) == previous_coverage
        assert db.execute("SELECT news_id FROM trade_fast_news WHERE news_id = %s", (news_id,)) == []

        fast_news._save_progress(now, latest, (item,))

        assert fast_news._load_progress(now) == latest
        assert read_feed_status(scope)[0]["cursor_id"] == news_id
        assert db.execute("SELECT news_id FROM trade_fast_news WHERE news_id = %s", (news_id,)) == [{"news_id": news_id}]
    finally:
        db.execute_update("DELETE FROM trade_fast_news WHERE news_id = %s", (news_id,))
        db.execute_update("DELETE FROM trade_fast_news_progress WHERE trade_date = %s AND head_id IN (%s, %s)",
                          (now.date(), old.head_id, news_id))
        db.execute_update("DELETE FROM trade_market_feed_status WHERE scope = %s", (scope,))


def test_mysql_dedup_and_api_visibility() -> None:
    """同一 ID 重放仍只保留一行，可按各关联标的读取，其他标的不可见。"""
    from client.app.market_api import market_bp
    from client.services.db_pool import DB_CONFIG

    assert str(DB_CONFIG["database"]).endswith("_test")
    db = fast_news.get_db()
    news_id = str(uuid4().int)[:24]
    now = datetime(2000, 1, 3, 10, 0, tzinfo=fast_news.SHANGHAI)
    item = fast_news.FastNews(news_id, now.replace(tzinfo=None), "测试标题", "测试摘要", ("001999.SZ", "600998.SH"))
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    try:
        progress = fast_news.FastNewsProgress(news_id, [])
        fast_news._save_progress(now, progress, (item,))
        fast_news._save_progress(now, progress, (item,))
        assert fast_news._load_progress(now) == progress

        rows = db.execute("SELECT news_id FROM trade_fast_news WHERE news_id = %s", (news_id,))
        assert rows == [{"news_id": news_id}]
        with app.test_client() as client:
            for code in item.stock_codes:
                payload = client.get("/api/local/market/news/fast", query_string={"code": code}).json
                assert news_id in {r["news_id"] for r in payload["data"]["items"]}
            other = client.get("/api/local/market/news/fast", query_string={"code": "600999.SH"}).json
            assert news_id not in {r["news_id"] for r in other["data"]["items"]}
            assert client.get("/api/local/market/news/fast").status_code == 400
    finally:
        db.execute_update("DELETE FROM trade_fast_news WHERE news_id = %s", (news_id,))
        db.execute_update("DELETE FROM trade_fast_news_progress WHERE trade_date = %s AND head_id = %s", (now.date(), news_id))
