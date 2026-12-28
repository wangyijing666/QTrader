"""SPEC 114 只读报价的时效、切换及来源契约。"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Event
from typing import Any, Iterator
from unittest.mock import Mock

import pytest

from client.services.market_read_budget import MarketReadError, public_response, read_public_capability
from client.services.market_public_quotes import parse_sina_quotes, parse_tencent_quotes
from client.services.market_quote_time import BEIJING, quote_context
from client.services.readonly_quotes import QuoteReader, refresh_quote_status

SH = "600519.SH"
SZ = "399001.SZ"
NOW = datetime(2026, 11, 26, 10, 1, 30, tzinfo=BEIJING)


class Calendar:
    """固定市场交易日及核验状态。"""

    def __init__(self, known: bool = True) -> None:
        self.known = known

    def is_degraded(self, day: Any) -> bool:
        return not self.known

    def is_trading_day(self, day: Any) -> bool:
        return day.weekday() < 5

    def previous_trading_day(self, day: date) -> date:
        previous = day - timedelta(days=1)
        while not self.is_trading_day(previous):
            previous -= timedelta(days=1)
        return previous


class Source:
    """可控制连接状态和响应内容的测试取数源。"""

    def __init__(self, data: dict[str, dict], *, active: bool = True,
                 enabled: bool = True) -> None:
        self.data = data
        self.active = active
        self.quote_enabled = enabled
        self.calls: list[list[str]] = []

    def check_connection(self) -> bool:
        return self.active

    def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict]:
        self.calls.append(codes)
        return {code: self.data[code] for code in codes if code in self.data}


def _quote(code: str, seconds: int = 5, **values: Any) -> dict:
    return {"code": code, "name": code, "last_price": 10.2, "last_close": 10,
            "as_of": (NOW - timedelta(seconds=seconds)).isoformat(),
            "source": "qmt_shared", **values}


def test_partial_batch_reads_public_sources_only_for_missing_codes() -> None:
    calls: list[tuple[str, list[str]]] = []

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        calls.append(("tencent", codes))
        return {SZ: {"code": SZ, "last_price": 10.2, "trade_date": "2026-11-26",
                     "source_updated_at": NOW.isoformat()}}

    def sina(codes: list[str], timeout: float) -> dict[str, dict]:
        calls.append(("sina", codes))
        return {SZ: _quote(SZ, 8)}

    source = Source({SH: _quote(SH)})
    reader = QuoteReader((("tencent", tencent), ("sina", sina)), clock=lambda: NOW,
                         calendar=Calendar)
    result = reader.read(source, [SH, SZ])
    assert source.calls == [[SH, SZ]]
    assert calls == [("tencent", [SZ]), ("sina", [SZ])]
    assert result["missing_codes"] == []
    assert result["data"][SH]["source"] == "qmt_shared"
    assert result["data"][SZ]["source"] == "sina"
    assert result["data"][SZ]["status"] == "live"
    assert result["data"][SZ]["fallback_from"] == "qmt_shared"
    assert result["data"][SZ]["fallback_reason"] == "quote_unavailable"


def test_registered_index_uses_its_canonical_quote_name() -> None:
    """上游名称为空时，以已核验的完整代码区分同号指数与股票。"""
    source = Source({"000001.SH": {**_quote("000001.SH"), "name": ""},
                     "000001.SZ": {**_quote("000001.SZ"), "name": "平安银行"}})
    data = QuoteReader((), clock=lambda: NOW, calendar=Calendar).read(source, ["000001.SH", "000001.SZ"])["data"]
    assert data["000001.SH"]["name"] == "上证指数"
    assert data["000001.SH"]["instrument_kind"] == "index"
    assert data["000001.SZ"]["name"] == "平安银行" and "instrument_kind" not in data["000001.SZ"]


def test_same_quote_requests_share_one_active_source_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """同参数的两个调用共享一次在途数据源请求。"""
    from client.services import readonly_quotes

    started, joined, release = Event(), Event(), Event()

    class ObservedFuture(Future):
        def result(self, timeout: float | None = None) -> Any:
            joined.set()
            return super().result(timeout)

    class SlowSource(Source):
        def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict]:
            started.set()
            assert release.wait(3)
            return super().get_realtime_quotes(codes)

    monkeypatch.setattr(readonly_quotes, "Future", ObservedFuture)
    source = SlowSource({SH: _quote(SH), SZ: _quote(SZ)})
    reader = QuoteReader((), clock=lambda: NOW, calendar=Calendar)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(reader.read, source, [SH, SZ])
        try:
            assert started.wait(2)
            second = workers.submit(reader.read, source, [SH, SZ])
            assert joined.wait(2)
        finally:
            release.set()
        assert first.result(timeout=3) == second.result(timeout=3)
    assert source.calls == [[SH, SZ]]


def test_shared_quote_preserves_close_check_in_waiting_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    """无轨迹的页面先取数时，后到的对话沿用同一份核验并记录其复用。"""
    from client.services import readonly_quotes

    started, joined, release = Event(), Event(), Event()
    day = date(2026, 11, 26)
    reads: list[tuple[list[str], date]] = []
    evidence: list[tuple[str, str, dict, dict]] = []

    class ObservedFuture(Future):
        def result(self, timeout: float | None = None) -> Any:
            joined.set()
            return super().result(timeout)

    @contextmanager
    def capture(kind: str, name: str, *, inputs: dict, **fields: Any) -> Iterator[Mock | None]:
        if kind == "data_read":
            yield None
            return
        span = Mock()
        yield span
        evidence.append((kind, name, inputs, span.finish.call_args.args[0]))

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {SH: {"code": SH, "last_price": 10.2, "trade_date": day.isoformat(),
                     "source_updated_at": "2026-11-26T16:14:53+08:00"}}

    def closing_prices(codes: list[str], trade_date: date) -> dict[str, Decimal]:
        reads.append((codes, trade_date))
        started.set()
        assert release.wait(3)
        return {SH: Decimal("10.20")}

    monkeypatch.setattr(readonly_quotes, "Future", ObservedFuture)
    monkeypatch.setattr(readonly_quotes.observe, "span", capture)
    source = Source({}, active=False)
    reader = QuoteReader((("tencent", tencent),), clock=lambda: NOW.replace(hour=17), calendar=Calendar,
                         closing_prices=closing_prices)

    with ThreadPoolExecutor(max_workers=2) as workers:
        page = workers.submit(reader.read, source, [SH])
        try:
            assert started.wait(2)
            agent = workers.submit(reader.read, source, [SH])
            assert joined.wait(2)
        finally:
            release.set()
        first, second = page.result(timeout=3), agent.result(timeout=3)

    assert first == second
    assert second["data"][SH]["status"] == "verified_close"
    assert reads == [([SH], day)]
    assert evidence == [("data_reuse", "mysql_daily_close", {"trade_date": day.isoformat(), "quotes": {SH: 10.2}},
                         {SH: {"archive_close": "10.20", "matched": True}})]


def test_qmt_response_after_deadline_cannot_replace_selected_source() -> None:
    """主源逾期后返回的结果不写入本次选源及后续缓存。"""
    started, release, finished = Event(), Event(), Event()
    public_reads = []

    class LateSource(Source):
        def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict]:
            started.set()
            assert release.wait(3)
            data = super().get_realtime_quotes(codes)
            finished.set()
            return data

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        public_reads.append(codes)
        return {SH: _quote(SH, 8, last_price=10.1)} if len(public_reads) == 1 else {}

    source = LateSource({SH: _quote(SH, 1, last_price=10.8)})
    reader = QuoteReader((("tencent", tencent),), clock=lambda: NOW, calendar=Calendar, budget=1.1)
    try:
        selected = reader.read(source, [SH])["data"][SH]
        assert started.is_set() and not finished.is_set()
        assert selected["source"] == "tencent" and selected["fallback_reason"] == "source_timeout"
    finally:
        release.set()

    assert finished.wait(2)
    source.active = False
    cached = reader.read(source, [SH])["data"][SH]
    assert cached["cached"] and cached["source"] == "tencent" and cached["last_price"] == 10.1
    assert public_reads == [[SH], [SH]] and source.calls == [[SH]]


def test_recovered_qmt_waits_for_a_snapshot_at_least_as_recent_as_backup() -> None:
    """在线回切按同口径源时间比较，等时点快照可恢复主源。"""
    backup = _quote(SH, 2, last_price=10.1)
    calls = []

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        calls.append(codes)
        return {SH: backup}

    source = Source({SH: _quote(SH, 8, last_price=10.2)}, active=False)
    reader = QuoteReader((("tencent", tencent),), clock=lambda: NOW, calendar=Calendar)
    assert reader.read(source, [SH])["data"][SH]["source"] == "tencent"

    source.active = True
    older = reader.read(source, [SH])["data"][SH]
    assert older["source"] == "tencent" and older["last_price"] == 10.1
    assert older["fallback_reason"] == "quote_older_than_displayed"

    source.data[SH] = _quote(SH, 2, last_price=10.3)
    restored = reader.read(source, [SH])["data"][SH]
    assert restored["source"] == "qmt_shared" and restored["last_price"] == 10.3
    assert restored["as_of"] == backup["as_of"] and calls == [[SH], [SH]]


@pytest.mark.parametrize("enabled", [False, True])
def test_preopen_latest_trade_date_precedes_much_older_closed_quotes(enabled: bool) -> None:
    """凌晨仍按上一交易日选源，较早的任一收盘价不挡住当天对照参考。"""
    before_open = datetime(2026, 11, 27, 0, 30, tzinfo=BEIJING)
    old = _quote(SH, as_of="2026-10-30T15:00:00+08:00", last_price=10.1)
    source = Source({SH: old}, enabled=enabled)

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {SH: {"code": SH, "last_price": 12.0, "trade_date": "2026-11-26",
                     "source_updated_at": "2026-11-26T16:15:00+08:00"}}

    reader = QuoteReader((("tencent", tencent),), clock=lambda: before_open, calendar=Calendar,
                         history=lambda _codes, _timeout: {SH: old})
    item = reader.read(source, [SH])["data"][SH]
    assert item["source"] == "tencent" and item["trade_date"] == "2026-11-26"
    assert item["status"] == "unknown_time" and item["as_of"] is None
    assert item["fallback_reason"] == ("quote_stale" if enabled else "qmt_disabled")


def test_tencent_close_is_checked_against_exact_stock_and_index_archives(monkeypatch: pytest.MonkeyPatch) -> None:
    """休市的同价报价保留腾讯出处和网页更新时间，归档核查按标的分表批量读取。"""
    from client.services import db_pool, readonly_quotes
    from client.services.qmt_fallback import archived_daily_closes

    close_day = date(2026, 11, 26)
    now = NOW.replace(day=27, hour=0)
    published = "2026-11-26T16:14:53+08:00"
    calls: list[tuple[str, tuple[Any, ...]]] = []

    def query(sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "trade_date=%s" in sql and "data_source='tdx'" in sql
        calls.append((sql, args))
        return [{"code": code, "close_price": Decimal("10.20")} for code in args[1:]]

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {code: {"code": code, "last_price": 10.2, "trade_date": close_day.isoformat(),
                       "source_updated_at": published} for code in codes}

    monkeypatch.setattr(db_pool, "execute_query", query)
    monkeypatch.setattr(readonly_quotes, "get_calendar", Calendar)
    reader = QuoteReader((("tencent", tencent),), clock=lambda: now, calendar=Calendar,
                         closing_prices=archived_daily_closes)

    result = reader.read(Source({}, active=False), [SH, SZ, "000001.SH"])["data"]

    assert len(calls) == 2
    assert {args for _, args in calls} == {(close_day, SH), (close_day, SZ, "000001.SH")}
    assert any("FROM trade_stock_daily" in sql and args == (close_day, SH) for sql, args in calls)
    assert any("FROM review_index_daily" in sql and args == (close_day, SZ, "000001.SH") for sql, args in calls)
    for row in result.values():
        assert row["status"] == "verified_close" and row["as_of"] is None
        assert row["source_updated_at"] == published and row["source"] == "tencent"
        assert row["close_verification"] == {"source": "mysql", "data_source": "tdx",
                                             "trade_date": close_day.isoformat(), "close_price": "10.20"}
        assert refresh_quote_status(row, now)["status"] == "verified_close"
        opened = refresh_quote_status(row, now.replace(hour=10))
        assert opened["status"] == "unknown_time" and "close_verification" not in opened


@pytest.mark.parametrize(("hour", "trade_date", "published", "price", "known", "reads_archive"), [
    (17, "2026-11-26", "2026-11-26T16:14:53+08:00", Decimal("10.21"), True, True),
    (17, "2026-11-26", "2026-11-26T16:14:53+08:00", None, True, True),
    (17, "2026-11-25", "2026-11-25T16:14:53+08:00", Decimal("10.20"), True, False),
    (12, "2026-11-26", "2026-11-26T11:31:00+08:00", Decimal("10.20"), True, False),
    (17, "2026-11-26", "2026-11-26T18:00:00+08:00", Decimal("10.20"), True, False),
    (17, "2026-11-26", "2026-11-26T16:14:53+08:00", Decimal("10.20"), False, False),
])
def test_unproven_public_close_remains_a_reference(hour: int, trade_date: str, published: str,
                                                   price: Decimal | None, known: bool, reads_archive: bool) -> None:
    """价格不符、缺档、日期不符、未收盘、未来时点及未核实日历均保留参考价。"""
    archive_reads: list[date] = []

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {SH: {"code": SH, "last_price": 10.2, "trade_date": trade_date, "source_updated_at": published}}

    def closing_prices(codes: list[str], day: date) -> dict[str, Decimal]:
        archive_reads.append(day)
        return {SH: price} if price is not None else {}

    reader = QuoteReader((("tencent", tencent),), clock=lambda: NOW.replace(hour=hour),
                         calendar=lambda: Calendar(known), closing_prices=closing_prices)
    row = reader.read(Source({}, active=False), [SH])["data"][SH]

    assert row["status"] == "unknown_time" and row["as_of"] is None
    assert row["source_updated_at"] == published and "close_verification" not in row
    assert archive_reads == ([date(2026, 11, 26)] if reads_archive else [])


def test_same_target_day_archive_precedes_only_web_reference() -> None:
    """盘前归档确有同日源时间时，优先显示该日可核对的快照。"""
    before_open = datetime(2026, 11, 27, 0, 30, tzinfo=BEIJING)
    source = Source({}, enabled=False)

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {SH: {"code": SH, "last_price": 12.0, "trade_date": "2026-11-26",
                     "source_updated_at": "2026-11-26T16:15:00+08:00"}}

    reader = QuoteReader((("tencent", tencent),), clock=lambda: before_open, calendar=Calendar,
                         history=lambda _codes, _timeout: {
                             SH: _quote(SH, as_of="2026-11-26T15:00:00+08:00"),
                         })
    item = reader.read(source, [SH])["data"][SH]
    assert item["source"] == "tdx_file" and item["as_of"] == "2026-11-26T15:00:00+08:00"


def test_stale_verified_quote_precedes_only_web_update_time() -> None:
    source = Source({SH: _quote(SH, 90)})

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {SH: {"code": SH, "last_price": 12, "trade_date": "2026-11-26",
                     "source_updated_at": NOW.isoformat()}}

    reader = QuoteReader((("tencent", tencent),), clock=lambda: NOW, calendar=Calendar)
    selected = reader.read(source, [SH])["data"][SH]
    assert selected["source"] == "qmt_shared"
    assert selected["status"] == "stale"
    assert selected["as_of"] == _quote(SH, 90)["as_of"]


def test_disabled_qmt_reports_reason_and_can_return_reference() -> None:
    source = Source({}, active=False, enabled=False)

    def tencent(codes: list[str], timeout: float) -> dict[str, dict]:
        return {SH: {"code": SH, "last_price": 12, "trade_date": "2026-11-26",
                     "source_updated_at": NOW.isoformat()}}

    reader = QuoteReader((("tencent", tencent),), clock=lambda: NOW, calendar=Calendar)
    selected = reader.read(source, [SH])["data"][SH]
    assert source.calls == []
    assert selected["status"] == "unknown_time" and selected["as_of"] is None
    assert selected["fallback_reason"] == "qmt_disabled"


def test_closed_or_unknown_calendar_and_wrong_code_are_explicit() -> None:
    closed = NOW.replace(hour=12)
    reader = QuoteReader((), clock=lambda: closed, calendar=Calendar)
    result = reader.read(Source({SH: _quote(SZ)}), [SH])
    assert result["market_open"] is False
    assert result["missing_reasons"] == {SH: "quote_symbol_mismatch"}
    reader = QuoteReader((), clock=lambda: NOW, calendar=lambda: Calendar(known=False))
    quote = reader.read(Source({SH: _quote(SH)}), [SH])["data"][SH]
    assert quote["status"] == "unknown_session" and quote["market_open"] is None
    assert quote_context(closed, Calendar())["market_open"] is False


def test_all_sources_unavailable_at_quote_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    """主备与历史都无法供数时，各入口如实报告缺口，并停止请求已退出的渠道。"""
    from flask import Flask

    from client.app import market_api
    from client.services import market_read_budget, market_ws, readonly_quotes
    from client.tools import market_tools

    requests: list[tuple[str, list[str]]] = []

    def tencent(codes: list[str], _timeout: float) -> dict[str, dict]:
        requests.append(("tencent", codes))
        raise MarketReadError("source_timeout")

    def sina(codes: list[str], _timeout: float) -> dict[str, dict]:
        requests.append(("sina", codes))
        raise MarketReadError("source_payload_invalid")

    def history(codes: list[str], _timeout: float) -> dict[str, dict]:
        requests.append(("history", codes))
        return {}

    source = Source({}, active=False)
    reader = QuoteReader((("tencent", tencent), ("sina", sina)), clock=lambda: NOW,
                         calendar=Calendar, history=history)
    monkeypatch.setattr(market_read_budget, "_CAPABILITY_FAILURES", {})
    monkeypatch.setattr(market_api, "_get_source", lambda: source)
    monkeypatch.setattr(market_tools, "_get_source", lambda: source)
    monkeypatch.setattr(market_api, "quote_reader", reader)
    monkeypatch.setattr(market_ws, "quote_reader", reader)
    monkeypatch.setattr(readonly_quotes, "quote_reader", reader)
    app = Flask(__name__)
    app.register_blueprint(market_api.market_bp, url_prefix="/api/local/market")

    with app.test_client() as client:
        rest = client.get("/api/local/market/quote", query_string={"code": SH}).get_json()
        batch = client.get("/api/local/market/quotes", query_string={"codes": SH}).get_json()
    socket = market_ws._read_socket_quotes(source, [SH])[SH]
    from client.services.stock_indicators import fin_base_stock_indicator_query
    monkeypatch.setattr("client.tools.deps._get_source", lambda: source)
    tool = fin_base_stock_indicator_query([{"symbols": [SH], "metrics": ["open"]}])["results"][0]

    assert rest["data"] is None
    assert batch["data"] == {} and batch["missing_codes"] == [SH]
    assert batch["missing_reasons"] == {SH: "quote_source_unavailable"}
    assert tool["status"] == "unavailable" and tool["value"] is None and "quote_source_unavailable" in tool["reason"]
    for result in (rest, socket):
        assert result["status"] == "source_unavailable" and result["reason_code"] == "quote_source_unavailable"
        assert result["as_of"] is None and "last_price" not in result
    assert requests == [(name, [SH]) for name in ("tencent", "sina", "history") * 3 + ("history",)]


def test_lunch_cache_shows_last_known_quote_and_current_disconnect() -> None:
    current = NOW
    source = Source({SH: _quote(SH)})
    reader = QuoteReader((), clock=lambda: current, calendar=Calendar)
    assert reader.read(source, [SH])["data"][SH]["status"] == "live"

    current = NOW.replace(hour=12, minute=0)
    source.active = False
    result = reader.read(source, [SH])["data"][SH]
    assert result["market_open"] is False and result["status"] == "market_closed"
    assert result["cached"] and result["source_reason"] == "quote_source_unavailable"
    assert result["as_of"] == _quote(SH)["as_of"]


def test_web_quote_adapters_keep_market_identity_and_time_basis() -> None:
    fields = ["1", "贵州茅台", "600519", "1469.00", "1440.00", "1447.00"]
    fields.extend([""] * 24)
    fields.append("20261126161500")
    tencent = parse_tencent_quotes('v_sh600519="' + "~".join(fields) + '";', [SH, SZ])
    assert tencent[SH]["last_price"] == 1469 and "as_of" not in tencent[SH]
    assert tencent[SH]["source_updated_at"].startswith("2026-11-26T16:15:")
    assert SZ not in tencent
    fields = ["贵州茅台", "1447", "1440", "1469", "1470", "1430", "1", "2", "20", "300"]
    fields.extend(["0"] * 20)
    fields.extend(["2026-11-26", "15:34:59", "00"])
    sina = parse_sina_quotes('var hq_str_sh600519="' + ",".join(fields) + '";', [SH])
    assert sina[SH]["last_price"] == 1469 and sina[SH]["trade_date"] == "2026-11-26"
    assert "as_of" not in sina[SH]


@pytest.mark.parametrize("case, reason", [
    ("valid", None), ("unadjusted", "no_daily_closes"), ("wrong_code", "source_invalid_payload"),
    ("wrong_day", "source_invalid_payload"), ("invalid_high", "source_invalid_payload"),
    ("negative_volume", "source_invalid_payload"),
])
def test_public_stock_daily_validates_tencent_identity_dates_and_ohlcv(
    monkeypatch: pytest.MonkeyPatch, case: str, reason: str | None,
) -> None:
    """一次请求只有一个标的，标的、价格口径和日期无法核验时返回明确原因。"""
    from types import SimpleNamespace
    from client.services import market_public_quotes

    symbol = "sz002384"
    row = ["2026-12-04", "90.88", "80.58", "92.66", "80.54", "1781636.0"]
    if case == "wrong_day":
        row[0] = "2026-12-07"
    if case == "invalid_high":
        row[3] = "90.87"
    if case == "negative_volume":
        row[5] = "-1"
    field = "day" if case == "unadjusted" else "qfqday"
    declared = "000001" if case == "wrong_code" else "002384"
    requests_seen: list[dict[str, str]] = []

    def fetch(_url: str, _timeout: float, *, upstream: str, params: dict[str, str]) -> Any:
        assert upstream == "tencent"
        requests_seen.append(params)
        payload = {"code": 0, "data": {symbol: {field: [row], "qt": {symbol: ["51", "东山精密", declared]}}}}
        return SimpleNamespace(json=lambda: payload)

    monkeypatch.setattr(market_public_quotes, "public_response", fetch)
    value = market_public_quotes.get_public_stock_daily("002384.SZ", "2026-12-04", "2026-12-04")
    assert requests_seen == [{"param": "sz002384,day,2026-12-04,2026-12-04,500,qfq"}]
    assert value.get("reason_code") == reason
    if reason is None:
        assert value["data"] == {"code": "002384.SZ", "period": "1d", "source": "腾讯财经", "dividend_type": "前复权", "volume_unit": "手",
                                 "dates": ["2026-12-04"], "as_of": "2026-12-04", "open": [90.88], "close": [80.58],
                                 "high": [92.66], "low": [80.54], "volume": [1781636.0]}


def test_public_rate_limit_is_shared_by_quote_and_minute_entrances(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests
    from client.services import market_read_budget

    calls = []
    monkeypatch.setattr(market_read_budget, "_PUBLIC_LIMITS", {})

    def upstream(url: str, **_options: Any) -> requests.Response:
        calls.append(url)
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "20"
        return response

    monkeypatch.setattr(market_read_budget.requests, "get", upstream)
    with pytest.raises(MarketReadError, match="source_rate_limited") as first:
        public_response("https://qt.gtimg.cn/q=sh600519", 1, upstream="tencent")
    with pytest.raises(MarketReadError, match="source_rate_limited") as second:
        public_response("https://web.ifzq.gtimg.cn/appstock/app/minute/query", 1, upstream="tencent")
    assert len(calls) == 1 and 0 < second.value.retry_after <= first.value.retry_after


def test_repeated_bad_returns_exclude_only_the_failed_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import market_read_budget

    monkeypatch.setattr(market_read_budget, "_CAPABILITY_FAILURES", {})
    calls: list[str] = []

    def invalid() -> dict:
        calls.append("read")
        raise MarketReadError("source_payload_invalid")

    for reason in ("source_payload_invalid", "source_payload_invalid", "source_excluded", "source_excluded"):
        with pytest.raises(MarketReadError, match=reason):
            read_public_capability("tencent", "quotes", invalid)
    assert calls == ["read", "read", "read"]
    assert read_public_capability("tencent", "intraday", lambda: {"records": []}) == {"records": []}


def test_success_resets_failures_and_skipped_calls_do_not_increase_them(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import market_read_budget

    monkeypatch.setattr(market_read_budget, "_CAPABILITY_FAILURES", {})

    def timeout() -> None:
        raise MarketReadError("source_timeout")

    def paused() -> None:
        raise MarketReadError("source_rate_limited", attempted=False)

    for _ in range(2):
        with pytest.raises(MarketReadError, match="source_timeout"):
            read_public_capability("sina", "quotes", timeout)
    with pytest.raises(MarketReadError, match="source_rate_limited"):
        read_public_capability("sina", "quotes", paused)
    assert read_public_capability("sina", "quotes", lambda: {}) == {}
    with pytest.raises(MarketReadError, match="source_timeout"):
        read_public_capability("sina", "quotes", timeout)


def test_quoted_cache_is_no_longer_eligible_after_provider_is_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import market_read_budget, readonly_quotes

    monkeypatch.setattr(market_read_budget, "_CAPABILITY_FAILURES", {})
    monkeypatch.setattr(readonly_quotes, "get_calendar", Calendar)
    reads = 0

    def vendor(_codes: list[str], _timeout: float) -> dict[str, dict]:
        nonlocal reads
        reads += 1
        if reads == 1:
            return {SH: _quote(SH)}
        raise MarketReadError("source_payload_invalid")

    reader = QuoteReader((("tencent", vendor),), clock=lambda: NOW, calendar=Calendar)
    source = Source({}, enabled=False)
    cached = reader.read(source, [SH])["data"][SH]
    assert cached["source"] == "tencent"
    for _ in range(3):
        reader.read(source, [SH])
    assert reader.read(source, [SH])["missing_codes"] == [SH]
    assert reads == 4
    refreshed = refresh_quote_status(cached, NOW)
    assert refreshed["reason_code"] == "source_excluded" and "last_price" not in refreshed
