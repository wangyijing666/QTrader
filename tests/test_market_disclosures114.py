"""公告按日期和标的核验、跨源去重与事务游标。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from client.services import market_disclosure_sources, watch_disclosures
from client.services.db_pool import DB_CONFIG
from client.services.market_disclosure_sources import parse_szse_rows
from client.services.market_feed_status import feed_statement, read_feed_status
from client.services.watch_disclosures import persist_disclosure_page, query_disclosures
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError
from client.services.local_db import get_db

DAY = date(2026, 11, 26)


def test_rejected_exchange_channels_are_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_client(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("已弃用的公告渠道不得发起请求")

    monkeypatch.setattr(market_disclosure_sources.httpx, "Client", unexpected_client)
    for source, code in (("bse", "920001.BJ"), ("sse", "600519.SH")):
        with pytest.raises(MarketReadError, match="source_excluded"):
            market_disclosure_sources.fetch_disclosures(source, code, DAY, DAY)
    for host in ("www.sse.com.cn", "static.sse.com.cn"):
        with pytest.raises(MarketReadError, match="source_excluded"):
            market_disclosure_sources.disclosure_hash(f"https://{host}/disclosure/a.pdf")


@pytest.mark.parametrize("prior_start_offset, expected_fetch_offset", [(-3, -1), (-1, -2)])
def test_venue_resumes_only_previously_covered_part_of_primary_gap(
    monkeypatch: pytest.MonkeyPatch, prior_start_offset: int, expected_fetch_offset: int,
) -> None:
    """备源仅跳过已有连续覆盖的区间，并重查上次边界日。"""
    prior_start = DAY + timedelta(days=prior_start_offset)
    prior_end = DAY - timedelta(days=1)
    since = DAY - timedelta(days=2)
    now = datetime(2026, 11, 26, 17, tzinfo=BEIJING)
    reads = []
    saved = []

    class EmptyReferences:
        def execute(self, _sql: str, _params: tuple) -> list[dict]:
            return []

    def fetch(source: str, code: str, begin: date, end: date) -> tuple[list, bool]:
        reads.append((source, code, begin, end))
        return [], True

    monkeypatch.setattr(watch_disclosures, "get_db", lambda _mode: EmptyReferences())
    monkeypatch.setattr(watch_disclosures, "fetch_disclosures", fetch)
    monkeypatch.setattr(watch_disclosures, "persist_disclosure_page", lambda *args: saved.append(args))

    issue = watch_disclosures._read_page("szse", "000002.SZ", since, DAY, now, "source_unavailable",
                                        coverage={"covered_from": prior_start.isoformat(),
                                                  "covered_to": prior_end.isoformat()})

    assert issue is None
    assert reads == [("szse", "000002.SZ", DAY + timedelta(days=expected_fetch_offset), DAY)]
    assert saved[0][4] == min(prior_start, since) and saved[0][5] == DAY


def test_disclosures_merge_positions_and_watchlist_once_per_stock(monkeypatch: pytest.MonkeyPatch) -> None:
    """持仓和自选只对同一股票采集一次，主源正常无新增时保留现有来源顺序。"""
    now = datetime(2026, 11, 26, 17, tzinfo=BEIJING)
    reads: list[tuple[str, str]] = []

    class WatchScope:
        def get_active(self) -> WatchScope:
            return self

        def get_positions(self) -> list[dict[str, str]]:
            return [{"stock_code": "000001.SZ"}, {"stock_code": "000002.SZ"}]

        def execute(self, _sql: str) -> list[dict[str, str]]:
            return [{"stock_code": "000002.SZ"}, {"stock_code": "600519.SH"}, {"stock_code": "510300.SH"}]

    def read_page(source: str, code: str, since: date, until: date, checked_at: datetime,
                  *, coverage: dict | None = None) -> str | None:
        assert (since, until, checked_at, coverage) == (DAY - timedelta(days=1), DAY, now, None)
        reads.append((source, code))
        return None

    monkeypatch.setattr(watch_disclosures, "ensure_watch_disclosures", lambda: None)
    monkeypatch.setattr(watch_disclosures, "DataSourceManager", WatchScope)
    monkeypatch.setattr(watch_disclosures, "get_db", lambda _mode: WatchScope())
    monkeypatch.setattr(watch_disclosures, "read_feed_status", lambda _scope: [])
    monkeypatch.setattr(watch_disclosures, "_read_page", read_page)

    watch_disclosures.collect_watch_disclosures(now)

    assert reads == [("cninfo", "000001.SZ"), ("cninfo", "000002.SZ"), ("cninfo", "600519.SH")]


def test_excluded_disclosure_coverage_no_longer_counts() -> None:
    assert str(DB_CONFIG["database"]).endswith("_test")
    scope = f"disclosure:{uuid4().hex[:8]}.SH"
    now = datetime(2026, 11, 26, 17, tzinfo=BEIJING)
    read_feed_status(scope)
    db = get_db("live")
    try:
        db.execute_tx([feed_statement("sse", scope, now, "available", cursor=DAY.isoformat(),
                                       covered_from=now, covered_to=now)])
        coverage = read_feed_status(scope)[0]
        assert coverage["status"] == "source_unavailable" and coverage["reason"] == "source_excluded"
        assert coverage["covered_from"] is None and coverage["covered_to"] is None
        assert coverage["cursor_id"] == DAY.isoformat()
    finally:
        db.execute_update("DELETE FROM trade_market_feed_status WHERE scope=%s", (scope,))


def test_szse_parser_keeps_verified_code_and_time_precision() -> None:
    sz = parse_szse_rows("000001.SZ", DAY, DAY, [{
        "secCode": ["000001"], "annId": "1234", "title": "平安银行公告",
        "publishTime": "2026-11-26 00:00:00",
        "attachPath": "/disc/disk03/finalpage/2026-11-26/x.PDF",
    }])
    assert sz[0].published_at is None
    assert sz[0].url.startswith("https://disc.static.szse.cn/")


def test_two_venue_records_for_same_pdf_create_one_notification() -> None:
    assert str(DB_CONFIG["database"]).endswith("_test")
    nonce = uuid4().hex
    digest = sha256(nonce.encode()).hexdigest()
    title = "测试公告" + nonce
    code = "001999.SZ"
    now = datetime(2026, 11, 26, 17, tzinfo=BEIJING)
    sz = parse_szse_rows(code, DAY, DAY, [{
        "secCode": ["001999"], "annId": nonce, "title": title,
        "publishTime": "2026-11-26 00:00:00",
        "attachPath": "/disc/disk03/finalpage/2026-11-26/" + nonce + ".PDF",
    }])[0]
    alt = type(sz)("cninfo", nonce + "c", code, title, DAY, None,
                   "https://static.cninfo.com.cn/finalpage/2026-11-26/1234.pdf")
    db = get_db("live")
    try:
        persist_disclosure_page("cninfo", code, [(alt, digest)], now, DAY, DAY, True)
        persist_disclosure_page("szse", code, [(sz, digest)], now, DAY, DAY, True)
        items = [item for item in query_disclosures(code)["items"] if item["title"] == title]
        assert len(items) == 1 and set(items[0]["sources"]) == {"cninfo", "szse"}
        assert db.execute("SELECT COUNT(*) n FROM app_notification WHERE title=%s", (title,))[0]["n"] == 1
    finally:
        db.execute_update("DELETE FROM trade_disclosure_reference WHERE document_hash=%s", (digest,))
        db.execute_update("DELETE FROM trade_disclosure_document WHERE document_hash=%s", (digest,))
        db.execute_update("DELETE FROM app_notification WHERE title=%s", (title,))
        db.execute_update("DELETE FROM trade_market_feed_status WHERE scope=%s", ("disclosure:" + code,))


def test_disclosure_transaction_rolls_back_notice_and_cursor_on_write_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert str(DB_CONFIG["database"]).endswith("_test")
    nonce = uuid4().hex
    digest = sha256(nonce.encode()).hexdigest()
    code = "001997.SZ"
    now = datetime(2026, 11, 26, 17, tzinfo=BEIJING)
    item = parse_szse_rows(code, DAY, DAY, [{
        "secCode": ["001997"], "annId": nonce, "title": nonce, "publishTime": "2026-11-26 00:00:00",
        "attachPath": "/disc/disk03/finalpage/2026-11-26/" + nonce + ".PDF",
    }])[0]
    open_connection = watch_disclosures.get_connection

    class FailingConnection:
        def __init__(self) -> None:
            self.real = open_connection()

        def cursor(self):
            from contextlib import contextmanager

            @contextmanager
            def broken_insert():
                with self.real.cursor() as cursor:
                    execute = cursor.execute

                    def reject_notice(sql: str, params: tuple = ()):
                        if sql.startswith("INSERT INTO app_notification"):
                            raise RuntimeError("通知写入中断")
                        return execute(sql, params)

                    cursor.execute = reject_notice
                    yield cursor

            return broken_insert()

        def rollback(self) -> None:
            self.real.rollback()

        def close(self) -> None:
            self.real.close()

    db = get_db("live")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(watch_disclosures, "get_connection", FailingConnection)
            with pytest.raises(RuntimeError, match="通知写入中断"):
                persist_disclosure_page("szse", code, [(item, digest)], now, DAY, DAY, True)
        assert query_disclosures(code) == {"items": [], "coverage": []}
        persist_disclosure_page("szse", code, [(item, digest)], now, DAY, DAY, True)
        result = query_disclosures(code)
        assert len(result["items"]) == 1 and result["coverage"][0]["cursor_id"] == DAY.isoformat()
    finally:
        db.execute_update("DELETE FROM trade_disclosure_reference WHERE document_hash=%s", (digest,))
        db.execute_update("DELETE FROM trade_disclosure_document WHERE document_hash=%s", (digest,))
        db.execute_update("DELETE FROM app_notification WHERE title=%s", (nonce,))
        db.execute_update("DELETE FROM trade_market_feed_status WHERE scope=%s", ("disclosure:" + code,))
