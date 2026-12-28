"""免费资金流、股指期现与竞价观测的口径验证。"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from client.services.market_auction import auction_source_at, decode_auction
from client.services.market_funds import parse_fund_minutes, parse_sector_funds
from client.services.market_index_futures import calculate_basis, parse_index_future
from client.services.market_quote_time import BEIJING

_NOW = datetime(2026, 11, 26, 15, 31, tzinfo=BEIJING)


@pytest.mark.unit
def test_fund_minutes_keep_yuan_and_keep_zero_distinct_from_missing() -> None:
    rows = parse_fund_minutes({
        "code": "600519", "market": 1,
        "klines": [
            "2026-11-26 14:59,0,-,4,20,-20",
            "2026-11-26 15:00,288492399,-165474,-288326912,341643114,-53150715",
            "2026-11-26 15:01,10,10,10,10,10",
            "2026-11-27 09:31,10,10,10,10,10",
        ],
    }, "600519.SH", _NOW)
    assert [row["main_cny"] for row in rows] == [0, 288492399]
    assert rows[0]["small_cny"] is None and rows[0]["large_cny"] == 20


@pytest.mark.unit
def test_sector_ranking_keeps_a_zero_and_exposes_missing() -> None:
    rows = parse_sector_funds({"diff": [
        {"f12": "BK0459", "f14": "元件", "f62": 0},
        {"f12": "BK0458", "f14": "其他", "f62": "-", "f124": 0},
    ]}, _NOW)
    assert rows[0]["main_cny"] == 0
    assert rows[1]["main_cny"] is None
    assert rows[0]["source_updated_at"] is None


@pytest.mark.unit
def test_index_future_names_contract_and_only_aligns_the_same_minute() -> None:
    fields = [""] * 38
    fields[3], fields[36], fields[37] = "3849.800", "2026-11-26", "15:00:00"
    item = parse_index_future('var hq_str_nf_IF2612="' + ",".join(fields) + '";', "IF2612", _NOW)
    assert item["price"] == 3849.8
    assert item["as_of"] == "2026-11-26T15:00:00+08:00"

    spot = {"stock_code": "000300.SH", "as_of": "2026-11-26T15:00:10+08:00", "price": 3850}
    assert calculate_basis(item, spot) == -0.2
    assert calculate_basis(item, {**spot, "as_of": "2026-11-26T14:59:59+08:00"}) is None
    assert calculate_basis(item, {**spot, "as_of": "2026-11-25T15:00:10+08:00"}) is None
    assert calculate_basis(item, {**spot, "stock_code": "000001.SH"}) is None


@pytest.mark.unit
def test_retired_eastmoney_funds_do_not_request_the_source(monkeypatch) -> None:
    from client.services import market_funds

    def unexpected_read(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("已弃用的资金流不得发起请求")

    monkeypatch.setattr(market_funds, "_load", unexpected_read)
    for code in ("600519.SH", None):
        result = market_funds.read_market_funds(code)
        assert result["status"] == "source_unavailable"
        assert result["reason"] == "source_excluded"
        assert result["items"] == []


@pytest.mark.unit
@pytest.mark.parametrize("code", ["600519.SH", "000001.SZ"])
def test_auction_observation_requires_verified_source_fields_and_fresh_time(code: str) -> None:
    now = datetime(2026, 11, 26, 9, 20, tzinfo=BEIJING)
    tick = {"time": int(now.timestamp() * 1000), "lastClose": 10, "openInt": 12,
            "askPrice": [10.2], "bidPrice": [10.2], "bidVol": [120, 0], "askVol": [120, 6]}
    stamp = auction_source_at(tick, now)
    assert stamp == now
    assert auction_source_at(tick, now + timedelta(seconds=40)) is None
    assert decode_auction(tick, stamp, code, frozenset()) is None
    fields = frozenset({"auction_price", "last_close", "source_at"})
    assert decode_auction({**tick, "openInt": 13}, stamp, code, fields) is None
    assert decode_auction({**tick, "openInt": 14}, stamp, code, fields) is None
    assert decode_auction({**tick, "openInt": None}, stamp, code, fields) is None
    assert decode_auction(tick, stamp.replace(minute=25), code, fields) is None
    item = decode_auction(tick, stamp, code, fields)
    assert item is not None and item["auction_price"] == 10.2 and item["matched_volume"] is None
    item = decode_auction(tick, stamp, code, fields | {"matched_volume", "unmatched_volume"})
    assert item is not None and item["matched_volume"] == 120 and item["unmatched_buy"] == 0


@pytest.mark.unit
@pytest.mark.parametrize(("mode", "expected"), [
    ("empty", ("available", None)),
    ("unknown", ("partial", "auction_positions_unavailable")),
    ("timeout", ("partial", "auction_positions_unavailable")),
])
def test_auction_discloses_unverified_holdings(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: tuple[str, str | None],
) -> None:
    """两只固定样本都命中时仍区分已核实空仓、无法读取与超时。"""
    from client.services import market_auction

    now = datetime(2026, 11, 26, 9, 20, tzinfo=BEIJING)
    writes: list = []

    class Source:
        quote_enabled = True

        def check_connection(self) -> bool:
            return True

        def get_position_volumes(self) -> dict[str, int] | None:
            if mode == "timeout":
                raise TimeoutError("持仓超时")
            return {} if mode == "empty" else None

        def get_market_ticks(self, codes: list[str]) -> dict:
            return {code: {"time": int(now.timestamp() * 1000)} for code in codes}

    calendar = SimpleNamespace(is_degraded=lambda _: False, is_trading_day=lambda _: True)
    monkeypatch.setattr(market_auction, "get_calendar", lambda: calendar)
    monkeypatch.setattr(market_auction, "ensure_market_auction", lambda: None)
    monkeypatch.setattr(market_auction, "QmtSharedSource", Source)
    monkeypatch.setattr(market_auction, "DataSourceManager", lambda: SimpleNamespace(get_active=Source))
    monkeypatch.setattr(market_auction, "get_db", lambda _: SimpleNamespace(execute_tx=writes.extend))

    market_auction.collect_auction_observations(now=now)

    assert len(writes) == 3 and writes[-1][1][-2:] == expected


@pytest.mark.integration
def test_auction_api_reads_whole_observed_range_after_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    """用测试库验证各阶段观测可以回查，后续采样保留当天最早可信源时点。"""
    from flask import Flask

    from client.app.market_api import market_bp
    from client.services import market_auction
    from client.services.db_pool import DB_CONFIG
    from client.services.local_db import get_db

    assert str(DB_CONFIG["database"]).endswith("_test")
    match = datetime(2001, 1, 8, 9, 15, 10, tzinfo=BEIJING)
    result = match.replace(minute=25, second=0)
    updated = result + timedelta(seconds=5)
    day = match.date()
    scope = f"auction:{day.isoformat()}"
    code = "600519.SH"

    class AuctionSource:
        quote_enabled = True
        stamp = match
        requested: list[str] = []

        def check_connection(self) -> bool:
            return True

        def get_position_volumes(self) -> dict[str, int]:
            return {"600036.SH": 100, code: 200, "600000.SH": 0}

        def get_market_ticks(self, codes: list[str]) -> dict:
            self.requested = codes
            tick = {"time": int(self.stamp.timestamp() * 1000), "lastClose": 10,
                    "bidPrice": [10.2], "askPrice": [10.2], "openInt": 12}
            if self.stamp == result:
                tick.update(openInt=13, open=10.3, lastPrice=10.3, volume=200)
            return {code: tick}

    source = AuctionSource()
    calendar = SimpleNamespace(is_degraded=lambda _day: False, is_trading_day=lambda _day: True)
    monkeypatch.setattr(market_auction, "get_calendar", lambda: calendar)
    monkeypatch.setattr(market_auction, "QmtSharedSource", AuctionSource)
    monkeypatch.setattr(market_auction, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
    monkeypatch.setattr(market_auction, "_VERIFIED_FIELDS", {})
    market_auction.ensure_market_auction()
    db = get_db("live")
    assert db.execute("SELECT stock_code FROM trade_market_auction_observation WHERE trade_date=%s", (day,)) == []
    assert db.execute("SELECT source FROM trade_market_feed_status WHERE scope=%s", (scope,)) == []
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")

    try:
        market_auction.collect_auction_observations(now=match + timedelta(seconds=2))
        market_auction.collect_auction_observations(now=match + timedelta(seconds=4))
        assert set(source.requested) == {code, "000001.SZ", "600036.SH"}
        source.stamp = result
        market_auction.collect_auction_observations(now=updated)

        with app.test_client() as client:
            response = client.get("/api/local/market/auction", query_string={"date": day.isoformat()})
            data = response.get_json()["data"]
            path = "/api/local/market/auction"
            series = client.get(path, query_string={"code": "600519", "date": day.isoformat()}).get_json()["data"]
            other = client.get(path, query_string={"code": "600036.SH", "date": day.isoformat()}).get_json()["data"]

        assert series["status"] == "available" and series["trade_date"] == day.isoformat()
        assert series["points"] == [{"source_at": match.isoformat(), "price": 10.2}]
        assert series["opening_match"] == {"source_at": result.isoformat(), "price": 10.3}
        assert series["refresh_after_seconds"] is None
        assert other["status"] == "no_observations" and other["points"] == []

        assert data["status"] == "field_verification_pending" and data["items"] == []
        assert data["samples"] == [{
            "stock_code": code, "samples": 3, "valid_timed_samples": 3, "open_result_samples": 1,
            "last_source_at": result.isoformat(), "last_observed_at": updated.isoformat(),
            "observed_fields": ["askPrice", "bidPrice", "lastClose", "lastPrice", "open", "openInt", "volume"],
        }]
        coverage, = data["coverage"]
        assert coverage["status"] == "partial"
        assert coverage["covered_from"] == match.replace(tzinfo=None).isoformat(sep=" ")
        assert coverage["covered_to"] == result.replace(tzinfo=None).isoformat(sep=" ")
    finally:
        db.execute_update("DELETE FROM trade_market_auction_observation WHERE trade_date=%s", (day,))
        db.execute_update("DELETE FROM trade_market_feed_status WHERE scope=%s", (scope,))


@pytest.mark.integration
def test_open_stock_detail_samples_a_nonholding_symbol_during_auction(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘前查看普通个股时从当前 QMT 读一次并入库，近期已采样则复用。"""
    from client.services import market_auction
    from client.services.db_pool import DB_CONFIG
    from client.services.local_db import get_db

    assert str(DB_CONFIG["database"]).endswith("_test")
    day = date(2001, 1, 9)
    now = datetime(2001, 1, 9, 9, 20, 10, tzinfo=BEIJING)
    stamp = now - timedelta(seconds=2)
    code = "601318.SH"

    class PublicQuoteSource:
        quote_enabled = True
        read_count = 0

        def check_connection(self) -> bool:
            return True

        def get_market_ticks(self, codes: list[str], *, strict: bool = False) -> dict:
            assert codes == [code] and strict
            self.read_count += 1
            return {code: {"time": int(stamp.timestamp() * 1000), "openInt": 12, "lastClose": 10,
                           "bidPrice": [10.2], "askPrice": [10.2]}}

    source = PublicQuoteSource()
    calendar = SimpleNamespace(is_degraded=lambda _day: False, is_trading_day=lambda _day: True)
    monkeypatch.setattr(market_auction, "get_calendar", lambda: calendar)
    monkeypatch.setattr(market_auction, "QmtSharedSource", PublicQuoteSource)
    monkeypatch.setattr(market_auction, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
    market_auction.ensure_market_auction()
    db = get_db("live")
    assert db.execute("SELECT stock_code FROM trade_market_auction_observation WHERE trade_date=%s", (day,)) == []
    try:
        series = market_auction.read_stock_auction(code, day, now=now)
        assert series["points"] == [{"source_at": stamp.isoformat(), "price": 10.2}]
        assert series["opening_match"] is None and series["refresh_after_seconds"] == 10
        cached = market_auction.read_stock_auction(code, day, now=now + timedelta(seconds=1))
        assert cached["points"] == series["points"] and source.read_count == 1
    finally:
        db.execute_update("DELETE FROM trade_market_auction_observation WHERE trade_date=%s", (day,))


@pytest.mark.integration
def test_stock_auction_backfills_same_day_history_with_original_source_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """未采到的个股可盘后补查，补查记录按原始阶段回放且不计入盘前观测。"""
    from client.services import market_auction
    from client.services.db_pool import DB_CONFIG
    from client.services.local_db import get_db

    assert str(DB_CONFIG["database"]).endswith("_test")
    day = date(2001, 1, 10)
    now = datetime(2001, 1, 10, 16, 10, tzinfo=BEIJING)
    before = now.replace(hour=9, minute=24, second=51)
    match = now.replace(hour=9, minute=25)
    code = "002384.SZ"
    reference = {"time": int(before.timestamp() * 1000), "openInt": 12,
                 "bidPrice": [72.73], "askPrice": [72.73]}
    matched = {"time": int(match.timestamp() * 1000), "openInt": 14,
               "open": 72.55, "lastPrice": 72.55, "volume": 11190}

    class AuctionHistorySource:
        quote_enabled = True
        history_reads = 0

        def check_connection(self) -> bool:
            return True

        def get_auction_history(self, stock: str, target: date) -> list[dict]:
            assert stock == code and target == day
            self.history_reads += 1
            return [reference, reference, matched,
                    {**matched, "time": int((match + timedelta(minutes=5)).timestamp() * 1000)},
                    {**reference, "time": int((before - timedelta(days=1)).timestamp() * 1000)}]

    source = AuctionHistorySource()
    calendar = SimpleNamespace(is_degraded=lambda _day: False, is_trading_day=lambda _day: True)
    monkeypatch.setattr(market_auction, "get_calendar", lambda: calendar)
    monkeypatch.setattr(market_auction, "QmtSharedSource", AuctionHistorySource)
    monkeypatch.setattr(market_auction, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
    market_auction.ensure_market_auction()
    db = get_db("live")
    assert db.execute("SELECT stock_code FROM trade_market_auction_observation WHERE trade_date=%s", (day,)) == []
    try:
        series = market_auction.read_stock_auction(code, day, now=now)
        assert series["status"] == "available"
        assert series["points"] == [{"source_at": before.isoformat(), "price": 72.73}]
        assert series["opening_match"] == {"source_at": match.isoformat(), "price": 72.55}
        rows = db.execute("SELECT stage, source_at, observed_at FROM trade_market_auction_observation WHERE trade_date=%s", (day,))
        assert rows == [{"stage": "history", "source_at": match.replace(tzinfo=None),
                         "observed_at": now.replace(tzinfo=None)}]
        replay = market_auction.read_stock_auction(code, day, now=now + timedelta(days=1))
        assert replay == series and source.history_reads == 1
        assert market_auction.read_auction(day)["samples"] == []
    finally:
        db.execute_update("DELETE FROM trade_market_auction_observation WHERE trade_date=%s", (day,))


def test_global_search_distinguishes_index_and_bank(monkeypatch: pytest.MonkeyPatch) -> None:
    """全站搜索保留同号指数和银行，股票专用搜索维持原结果。"""
    from flask import Flask
    from client.app import market_api

    class Source:
        def search_stocks(self, query: str, limit: int) -> list[dict[str, str]]:
            if query == "000001":
                return [{"code": "000001.SZ", "name": "平安银行"}]
            return [{"code": "510210.SH", "name": "上证指数ETF"}]

    monkeypatch.setattr(market_api, "_get_source", Source)
    app = Flask(__name__)
    app.register_blueprint(market_api.market_bp, url_prefix="/api/local/market")
    with app.test_client() as client:
        search = "/api/local/market/search"
        entries = client.get(search, query_string={"q": "000001", "include_indices": "1"}).json["data"]
        assert {entry["code"]: entry["name"] for entry in entries} == {
            "000001.SH": "上证指数", "000001.SZ": "平安银行",
        }
        entries = client.get(search, query_string={"q": "上证指数", "include_indices": "1"}).json["data"]
        assert [entry["code"] for entry in entries] == ["000001.SH", "510210.SH"]
        entries = client.get(search, query_string={"q": "000001"}).json["data"]
        assert [entry["code"] for entry in entries] == ["000001.SZ"]
