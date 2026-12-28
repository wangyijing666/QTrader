"""QMT 不可用时行情页的 MySQL 历史快照兜底。

契约：
- 实时源返回空 → 返回 MySQL 最近快照，而不是空页或 500；
- 所有兜底结果带 source=mysql / as_of=YYYY-MM-DD / stale=true；
- 无历史快照 → 结构化空态，不伪造数据。
"""
from __future__ import annotations

from datetime import date, datetime, tzinfo
from typing import Any

import pytest
from flask import Flask

from client.app import market_api
from client.services import market_cache

pytestmark = pytest.mark.unit


STALE_OVERVIEW: dict[str, Any] = {
    "timestamp": "15:00:00",
    "indices": [],
    "breadth": {"total_stocks": 1, "total_etfs": 0, "stocks": {"flat": 1}, "etfs": {}},
    "source": "mysql",
    "as_of": "2026-10-23",
    "stale": True,
    "date_basis": "snapshot_saved",
}

LEGACY_OVERVIEW = {
    **STALE_OVERVIEW,
    "sample_version": "legacy",
    "sample_warning": "历史快照统计口径未核实，涨跌家数不可直接比较。",
}


class _EmptySource:
    def get_market_overview(self) -> None:
        return None

    def get_limit_up_down_stats(self) -> None:
        return None

    def get_market_sentiment(self) -> None:
        return None


class _FailSource:
    def __init__(self) -> None:
        self.calls = 0

    def get_market_overview(self) -> None:
        self.calls += 1
        raise AssertionError("熔断打开时不得调用实时源")


def _patch_cache(monkeypatch: pytest.MonkeyPatch, cached: Any = None) -> None:
    monkeypatch.setattr(market_cache, "get_cached_snapshot", lambda key: cached)
    monkeypatch.setattr(market_cache, "set_cached_snapshot", lambda key, data: True)
    monkeypatch.setattr(
        market_cache,
        "get_cached_snapshot_by_date",
        lambda key, date, **kwargs: cached,
    )


def _call(monkeypatch: pytest.MonkeyPatch, path: str, func_name: str,
          *, cached: Any = None, stale: Any = None, source_available: bool = True,
          source: Any = None) -> dict[str, Any]:
    app = Flask(__name__)
    monkeypatch.setattr(market_api, "_get_source", lambda: source or _EmptySource())
    monkeypatch.setattr(market_api, "_source_available", lambda: source_available)
    monkeypatch.setattr(market_api, "_latest_stale_snapshot", lambda key: stale)
    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot",
                        lambda key, **kwargs: (stale, stale["as_of"]) if stale else None)
    _patch_cache(monkeypatch, cached)
    with app.test_request_context(path):
        resp = getattr(market_api, func_name)()
    return resp.get_json()


def test_stale_snapshot_adds_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        market_cache,
        "get_latest_cached_snapshot",
        lambda key: ({"timestamp": "15:00:00"}, "2026-10-23"),
    )

    data = market_api._latest_stale_snapshot("market_overview")

    assert data == {
        "timestamp": "15:00:00",
        "source": "mysql",
        "as_of": "2026-10-23",
        "stale": True,
        "date_basis": "snapshot_saved",
    }


def test_overview_falls_back_to_latest_mysql_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _call(monkeypatch, "/api/local/market/overview", "get_market_overview",
                 stale=STALE_OVERVIEW)

    assert body["code"] == 200
    assert body["data"] == LEGACY_OVERVIEW
    assert body["data"]["stale"] is True
    assert body["data"]["as_of"] == "2026-10-23"


def test_cached_overview_is_marked_stale_when_qmt_down(monkeypatch: pytest.MonkeyPatch) -> None:
    cached = {"timestamp": "14:59:00", "indices": [], "breadth": {}}
    body = _call(monkeypatch, "/api/local/market/overview", "get_market_overview",
                 cached=cached, stale=STALE_OVERVIEW, source_available=False)

    assert body["data"] == LEGACY_OVERVIEW


def test_overview_empty_when_source_down_and_no_history(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _FailSource()
    body = _call(monkeypatch, "/api/local/market/overview", "get_market_overview",
                 source_available=False, source=source)

    assert body["code"] == 200
    assert body["data"] is None
    assert "无历史" in body["msg"]
    assert source.calls == 0


def test_page_and_agent_share_history_without_mixing_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.tools import market_tools

    page = _call(monkeypatch, "/api/local/market/overview", "get_market_overview",
                 stale=STALE_OVERVIEW, source_available=False)
    monkeypatch.setattr(market_tools, "_get_source", _EmptySource)
    counts = {"limit_up": {"count": 3}, "limit_down": {"count": 2}}
    days: dict[str, dict[str, Any]] = {"2026-10-22": counts}
    monkeypatch.setattr(market_cache, "get_cached_snapshot_by_date",
                        lambda key, day, *, strict: days.get(day))
    data = market_tools.get_market_overview()["data"]
    assert data["overview"] == page["data"]
    assert data["limit_up_down"] is None and data["limit_status"] == "missing"
    days["2026-10-23"] = {"timestamp": "14:59:00", **counts}
    assert market_tools.get_market_overview()["data"]["limit_up_down"]["timestamp"] == "14:59:00"


def test_agent_market_overview_looks_up_the_requested_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """明确日期只能采用该日快照，较新的实时数据不混入。"""
    from client.tools import market_tools

    class Latest:
        def get_market_overview(self) -> dict[str, Any]:
            return {"dated": {"as_of": "2026-10-26", "indices": []}}

    reads: list[tuple[str, str]] = []

    def cached(key: str, day: str, *, strict: bool) -> dict[str, Any] | None:
        reads.append((key, day))
        if key == "market_overview" and day == "2026-10-23":
            return STALE_OVERVIEW
        if key == "market_overview" and day == "2026-10-21":
            return {**STALE_OVERVIEW, "dated": {"as_of": "2026-10-20"}}
        return None

    monkeypatch.setattr(market_tools, "_get_source", Latest)
    monkeypatch.setattr(market_cache, "get_cached_snapshot_by_date", cached)
    assert market_tools.get_market_overview(trade_date="2026-10-23")["data"]["overview"] == LEGACY_OVERVIEW
    assert reads == [("market_overview", "2026-10-23"), ("limit_up_down", "2026-10-23")]
    assert market_tools.get_market_overview(trade_date="2026-10-22")["reason_code"] == "market_overview_unavailable"
    assert market_tools.get_market_overview(trade_date="2026-10-21")["reason_code"] == "market_overview_unavailable"


def test_history_distinguishes_db_failure_and_invalid_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(key: str, *, strict: bool) -> None:
        assert strict
        raise OSError("数据库不可用")

    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot", fail)
    assert market_cache.read_overview_history()["reason_code"] == "market_snapshot_read_failed"
    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot",
                        lambda key, **kwargs: ({"indices": [None], "breadth": {}}, "2026-10-23"))
    assert market_cache.read_overview_history()["reason_code"] == "market_snapshot_invalid"


def _overview_snapshot(checked: str, actual: str) -> dict[str, Any]:
    """构造读取契约中的同日样本，区分实际行情日和缓存核验时刻。"""
    breadth = STALE_OVERVIEW["breadth"]
    return {"universe": "沪深A股、沪深ETF", "listed_count": 1, "sample_version": "traded_v1",
            "checked_at": checked + "+08:00", "timestamp": checked[-8:], "source": "qmt_shared",
            "indices": [], "breadth": breadth,
            "dated": {"as_of": actual, "date_basis": "tick_trade_date", "indices": [],
                      "excluded_count": 0, "excluded_reasons": {}, "breadth": breadth}}


@pytest.mark.parametrize("damage", [
    {"indices": [None]}, {"indices": [{"last_price": float("nan"), "change": 1, "change_pct": 1}]},
    {"breadth": {"stocks": {"flat": 1}}}, {"as_of": "2026-12-22"},
])
def test_概览必须校验页面实际展示的同日子集(monkeypatch: pytest.MonkeyPatch, damage: dict[str, Any]) -> None:
    """即使根部完好，同日子集破损也不能把异常数据包装成可用历史。"""
    raw = _overview_snapshot("2026-12-21T08:15:00", "2026-12-18")
    raw["dated"].update(damage)
    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot", lambda *a, **kw: (raw, "2026-12-21"))
    monkeypatch.setattr(market_cache, "get_cached_snapshot_by_date", lambda *a, **kw: None)

    history = market_cache.read_overview_history()

    assert history.get("reason_code") == "market_snapshot_invalid"
    assert "data" not in history


def test_同日仅指数有效时保留点位不取其他日期的涨跌分布(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实同日点位可以单独展示，宽度保持不可用。"""
    raw = _overview_snapshot("2026-12-21T09:30:05", "2026-12-21")
    indices = [{"code": "000300.SH", "last_price": 3010, "change": 10, "change_pct": 0.33}]
    raw["dated"].update(indices=indices, breadth=None)
    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot", lambda *a, **kw: (raw, "2026-12-21"))
    monkeypatch.setattr(market_cache, "get_cached_snapshot_by_date", lambda *a, **kw: None)

    view = market_cache.read_overview_history()["data"]["overview"]["dated"]

    assert view["indices"] == indices and view["breadth"] is None


@pytest.mark.parametrize("version", [None, "unknown", "traded_v1"])
def test_旧概览保留原始行情日期和价格但不可混用统计口径(
    monkeypatch: pytest.MonkeyPatch, version: str | None,
) -> None:
    """即使有名录、日期与排除数，旧统计仍不能可靠还原当时每只证券的成交证据。"""
    raw = _overview_snapshot("2026-12-21T08:15:00", "2026-12-18")
    if version:
        raw["sample_version"] = version
    else:
        raw.pop("sample_version")
    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot",
                        lambda *a, **kw: (raw, "2026-12-21"))
    monkeypatch.setattr(market_cache, "get_cached_snapshot_by_date", lambda *a, **kw: None)

    history = market_cache.read_overview_history()["data"]["overview"]

    assert history["as_of"] == "2026-12-21" and history["date_basis"] == "snapshot_saved"
    assert history["dated"] == raw["dated"] and history["breadth"] == raw["breadth"]
    assert history["sample_version"] == ("traded_v1" if version == "traded_v1" else "legacy")
    assert ("sample_warning" in history) is (version != "traded_v1")
    assert raw.get("sample_version") == version and "sample_warning" not in raw and "stale" not in raw


@pytest.mark.parametrize(("checked", "now", "actual", "reuse"), [
    ("2026-12-21T07:00:00", "2026-12-21T09:24:59", "2026-12-18", True),
    ("2026-12-21T09:24:58", "2026-12-21T09:25:00", "2026-12-18", False),
    ("2026-12-21T09:29:59", "2026-12-21T09:30:01", "2026-12-21", False),
    ("2026-12-21T10:00:00", "2026-12-21T10:00:29", "2026-12-21", True),
    ("2026-12-21T10:00:00", "2026-12-21T10:00:30", "2026-12-21", False),
    ("2026-12-21T11:30:00", "2026-12-21T12:50:00", "2026-12-21", True),
    ("2026-12-21T12:59:55", "2026-12-21T13:00:01", "2026-12-21", False),
    ("2026-12-21T15:00:10", "2026-12-21T19:00:00", "2026-12-21", True),
    ("2026-12-19T08:00:00", "2026-12-19T10:00:00", "2026-12-18", True),
    ("2026-12-21T08:00:00", "2026-12-21T09:00:00", "2026-12-21", False),
    ("2026-12-21T10:00:05", "2026-12-21T10:00:00", "2026-12-21", False),
    ("2026-12-21T10:00:00", "2026-12-21T10:00:05", "2026-12-18", False),
    ("2026-12-21T10:00:00", "2026-12-21T10:00:05", "2026-12-22", False),
])
def test_概览缓存按核验交易日和市场时段失效(
    monkeypatch: pytest.MonkeyPatch, checked: str, now: str, actual: str, reuse: bool,
) -> None:
    """盘前和休市复用上一交易日，开盘、午后复盘和未来时间一律重新核验。"""
    from client.services.trading_calendar import TradingCalendar, VerifiedTradingDays

    days = tuple(date(2026, 12, d) for d in (17, 18, 21, 22))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _: VerifiedTradingDays("测试日历", days))
    data = _overview_snapshot(checked, actual)

    valid = market_cache.reusable_overview(data, now=datetime.fromisoformat(now + "+08:00"))

    assert valid is reuse


def test_实时概览遇旧样本重查且不改旧内容(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧样本仅有名录名称不能证明成交校验和分桶规则，重新取当前数据。"""
    from unittest.mock import Mock

    latest = _overview_snapshot("2026-12-21T10:00:00", "2026-12-21")
    old = {**latest, "sample_version": "legacy"}
    source = Mock()
    source.get_market_overview.return_value = latest

    body = _call(monkeypatch, "/api/local/market/overview", "get_market_overview",
                 cached=old, source=source)

    assert body["data"] == latest and old["sample_version"] == "legacy"
    source.get_market_overview.assert_called_once_with()


def test_盘前重复请求只重算一次且手动刷新生效(monkeypatch: pytest.MonkeyPatch) -> None:
    """周一盘前读取上周五的真实报价日，重复打开页面不再触发全市场读取。"""
    from unittest.mock import Mock
    from client.services.trading_calendar import TradingCalendar, VerifiedTradingDays

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> FixedClock:
            return cls(2026, 12, 21, 8, 50, tzinfo=tz)

    checked = "2026-12-21T08:15:00"
    data = _overview_snapshot(checked, "2026-12-18")
    cached = [{key: value for key, value in data.items() if key != "sample_version"}]
    days = tuple(date(2026, 12, d) for d in (18, 21, 22))
    source = Mock()
    source.get_market_overview.return_value = data
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _: VerifiedTradingDays("测试日历", days))
    monkeypatch.setattr(market_cache, "datetime", FixedClock)
    monkeypatch.setattr(market_cache, "get_cached_snapshot", lambda _: cached[-1])
    monkeypatch.setattr(market_cache, "set_cached_snapshot", lambda _, value: cached.append(value))
    monkeypatch.setattr(market_api, "_get_source", lambda: source)
    monkeypatch.setattr(market_api, "_source_available", lambda: True)
    app = Flask(__name__)
    app.register_blueprint(market_api.market_bp)
    client = app.test_client()

    responses = [client.get("/overview").get_json() for _ in range(4)]

    assert all(response["data"] == data for response in responses)
    assert source.get_market_overview.call_count == 1 and len(cached) == 2
    assert client.get("/overview?refresh=1").get_json()["data"] == data
    assert source.get_market_overview.call_count == 2 and len(cached) == 3


@pytest.mark.parametrize(("limit_day", "status"), [
    ("2026-12-21", "date_mismatch"), (None, "date_unverified"), ("2026-12-18", None),
])
def test_同一保存日的概览与涨跌停按真实行情日配对(
    monkeypatch: pytest.MonkeyPatch, limit_day: str | None, status: str | None,
) -> None:
    """保存日期相同不能证明两次采集对应同一交易日。"""
    overview = _overview_snapshot("2026-12-21T08:50:00", "2026-12-18")
    limits = {"trade_date": limit_day, "limit_up": {"count": 3}, "limit_down": {"count": 1}}
    monkeypatch.setattr(market_cache, "get_latest_cached_snapshot",
                        lambda *a, **kw: (overview, "2026-12-21"))
    monkeypatch.setattr(market_cache, "get_cached_snapshot_by_date", lambda *a, **kw: limits)

    data = market_cache.read_overview_history()["data"]

    assert data.get("limit_status") == status
    assert (data["limit_up_down"] is None) is bool(status)
    if not status:
        assert data["limit_up_down"]["trade_date"] == "2026-12-18"


def test_offline_rankings_never_serve_cached_live_data(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services.qmt_shared_source import QmtSharedSource

    source = QmtSharedSource.__new__(QmtSharedSource)
    monkeypatch.setattr(source, "check_connection", lambda: False)
    monkeypatch.setattr(market_api, "_get_source", lambda: source)
    monkeypatch.setattr(market_cache, "get_cached_snapshot", lambda key: [{"name": "旧排名"}])
    with Flask(__name__).test_request_context("/api/local/market/sectors/rankings"):
        result = market_api.sector_rankings().get_json()
    assert result["code"] == 503 and result["data"] is None
    assert result["reason_code"] == "sector_source_unavailable"


def test_limit_up_down_falls_back_to_latest_mysql_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = {"timestamp": "15:00:00", "limit_up": {"stocks": []}, "stale": True,
             "source": "mysql", "as_of": "2026-10-23"}
    body = _call(monkeypatch, "/api/local/market/limit-up-down", "get_limit_up_down",
                 stale=stale)

    assert body["code"] == 200
    assert body["data"]["trade_date_warning"]
    assert body["data"] == {**stale, "trade_date": None,
                            "trade_date_warning": body["data"]["trade_date_warning"]}


def test_sentiment_returns_empty_200_when_no_history(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _call(monkeypatch, "/api/local/market/sentiment", "market_sentiment")

    assert body["code"] == 200
    assert body["data"] is None
    assert "历史" in body["msg"]


def test_historical_limit_snapshot_is_marked_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    historical = {"timestamp": "15:00:00", "limit_up": {"stocks": []}}
    body = _call(monkeypatch, "/api/local/market/limit-up-down?date=2026-10-23",
                 "get_limit_up_down", cached=historical)

    assert body["data"]["stale"] is True
    assert body["data"]["source"] == "mysql"
    assert body["data"]["as_of"] == "2026-10-23"
    assert body["data"]["date_basis"] == "snapshot_saved"
    assert body["data"]["trade_date"] is None and body["data"]["trade_date_warning"]


@pytest.mark.parametrize("path", ["/api/local/market/limit-up-down",
                                  "/api/local/market/limit-up-down?date=2026-10-24"])
def test_limit_date_comes_from_quotes_not_snapshot_key(
        monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """周末保存的上周五行情仍须按源日期取分时，且不改变缓存本体。"""
    cached = {"trade_date": "2026-10-23", "timestamp": "15:00:00",
              "limit_up": {"stocks": []}, "is_trading_time": True}

    body = _call(monkeypatch, path, "get_limit_up_down", cached=cached)

    data = body["data"]
    assert data["trade_date"] == "2026-10-23"
    assert not data["is_trading_time"]
    assert cached["is_trading_time"] is True and "trade_date_warning" not in cached
    if "?" in path:
        assert data["as_of"] == "2026-10-24" and data["date_basis"] == "snapshot_saved"
        assert "2026-10-23" in data["trade_date_warning"]


def test_limit_snapshot_invalid_source_date_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法上游日期、保存日及生成时刻都不足以确认行情日。"""
    cached = {"trade_date": "2026-02-30", "timestamp": "2026-10-24", "is_trading_time": True}

    body = _call(monkeypatch, "/api/local/market/limit-up-down", "get_limit_up_down", cached=cached)

    assert body["data"]["trade_date"] is None and body["data"]["trade_date_warning"]
    assert not body["data"]["is_trading_time"]


@pytest.mark.parametrize(("path", "handler"), [
    ("/api/local/market/limit-up-down", "get_limit_up_down"),
    ("/api/local/market/sentiment", "market_sentiment"),
])
def test_undated_cached_snapshot_does_not_get_guessed_date(
    monkeypatch: pytest.MonkeyPatch, path: str, handler: str,
) -> None:
    cached = {"timestamp": "23:59:59"}

    body = _call(monkeypatch, path, handler, cached=cached, source_available=False)

    assert body["code"] == 200
    expected = {**cached, "stale": True}
    if handler == "get_limit_up_down":
        assert body["data"]["trade_date_warning"]
        expected.update(trade_date=None, trade_date_warning=body["data"]["trade_date_warning"])
    assert body["data"] == expected
