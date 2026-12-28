"""SPEC 114 原生分时、同日补缺和覆盖率验收。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from client.services.market_quote_time import BEIJING
from client.services.readonly_intraday import (
    MinuteSource,
    _read_minutes,
    combine_minute_views,
    native_minute_series,
    parse_tencent_minutes,
    expected_minutes,
    read_intraday,
)

DAY = date(2026, 11, 26)
NOW = datetime(2026, 11, 26, 9, 33, 40, tzinfo=BEIJING)
CODE = "399001.SZ"


def test_expected_only_includes_closed_minutes_of_market_segments() -> None:
    assert expected_minutes(DAY, NOW) == ("0931", "0932", "0933")
    lunch = NOW.replace(hour=12)
    assert len(expected_minutes(DAY, lunch)) == 120
    assert expected_minutes(DAY, lunch)[-1] == "1130"
    assert len(expected_minutes(DAY, NOW.replace(hour=15))) == 240


def test_live_minute_requests_do_not_expand_diagnostics_or_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """只有连续竞价中的今日普通分时请求会取得实时订阅。"""
    from client.services import readonly_intraday, tdx_import_service

    calls: list[tuple[str, str]] = []

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            calls.append(("local", code))
            return {}

        def read_live_minutes(self, code: str, count: int, timeout: float, day: date) -> dict:
            calls.append(("live", day.isoformat()))
            return {}

    calendar = SimpleNamespace(is_trading_day=lambda _: True, is_degraded=lambda _: False,
                               previous_trading_day=lambda _: date(2026, 11, 25))
    monkeypatch.setattr(readonly_intraday, "_tencent", lambda *_: MinuteSource("tencent", {}))
    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", lambda *_: None)
    source = Source()

    read_intraday(source, CODE, DAY, now=NOW, calendar=calendar)
    read_intraday(source, CODE, DAY, now=NOW, calendar=calendar, diagnose=True)
    read_intraday(source, CODE, DAY, now=NOW, calendar=calendar, local_only=True)
    read_intraday(source, CODE, DAY, now=NOW.replace(hour=12), calendar=calendar)
    read_intraday(source, CODE, date(2026, 11, 25), now=NOW, calendar=calendar)

    assert calls == [("live", DAY.isoformat()), ("local", CODE), ("local", CODE),
                     ("local", CODE), ("local", CODE)]


def test_同价同量的完整备源分钟整根替换并保留选择依据() -> None:
    """主源完整时优先，主源缺字段时只接纳与已有字段一致的整根分钟。"""
    bar = {"open": 10.01, "high": 10.03, "low": 9.99, "close": 10.02, "volume": 3, "amount": 3003}
    primary = MinuteSource("qmt_shared", {"0931": bar, "0932": {**bar, "volume": None}, "0933": bar})
    archive = MinuteSource("tdx_file", {"0931": {**bar, "volume": 4}, "0932": bar})

    view, quality = combine_minute_views("600000.SH", DAY, ("0931", "0932", "0933"), [primary, archive])

    assert view and view["source"] == "mixed"
    assert view["point_sources"] == ["qmt_shared", "tdx_file", "qmt_shared"]
    assert view["point_fallback_reasons"] == [None, "qmt_minute_incomplete", None]
    assert view["fallback_reason"] == "qmt_minute_incomplete" and view["ohlcv_conflicts"] == []
    assert view["highs"] == [10.03] * 3 and view["lows"] == [9.99] * 3
    assert view["volumes"] == [3, 3, 3] and view["avg_prices"] == [10.01, None, None]
    assert quality["merged"]["ohlcv"]["valid"] == 3
    assert quality["sources"]["qmt_shared"]["ohlcv"]["missing"] == ["0932"]
    assert primary.points["0932"]["volume"] is None


@pytest.mark.parametrize(("field", "conflict"), [
    ("close", 10.03), ("open", 10.00), ("low", 9.98), ("volume", 300), ("amount", 3010),
])
def test_量价冲突不借备源整根伪称完整(field: str, conflict: float) -> None:
    bar = {"open": 10.01, "high": 10.03, "low": 9.99, "close": 10.02, "volume": 3, "amount": 3003}
    primary = MinuteSource("qmt_shared", {"0931": {**bar, "high": None}})
    archive = MinuteSource("tdx_file", {"0931": {**bar, field: conflict}})

    view, quality = combine_minute_views("600000.SH", DAY, ("0931",), [primary, archive])

    assert view and view["point_sources"] == ["qmt_shared"] and view["prices"] == [10.02]
    assert quality["merged"]["ohlcv"]["valid"] == 0
    assert quality["merged"]["ohlcv"]["missing"] == ["0931"]
    assert quality["merged"]["ohlcv"]["conflicts"] == view["ohlcv_conflicts"] == ["0931"]
    assert view["highs"] == [None] and view["volumes"] == [3]
    assert quality["sources"]["tdx_file"]["ohlcv"]["valid"] == 1


def test_价量齐全但缺金额的备源不能抹掉已核对的金额() -> None:
    primary = MinuteSource("qmt_shared", {"0931": {"close": 10, "amount": 1000}})
    archive = MinuteSource("tdx_file", {"0931": {"open": 10, "high": 10, "low": 10, "close": 10, "volume": 1}})

    view, quality = combine_minute_views("600000.SH", DAY, ("0931",), [primary, archive])

    assert view and view["source"] == "qmt_shared" and view["amounts"] == [1000]
    assert quality["merged"]["price"]["valid"] == 1 and quality["merged"]["ohlcv"]["valid"] == 0
    assert quality["merged"]["ohlcv"]["conflicts"] == []


def test_真实高低价仍须包含本分钟的开盘和收盘() -> None:
    primary = native_minute_series({
        "index": ["20261126093100", "20261126093200"],
        "fields": {"open": [10.1, 10.1], "close": [10.2, 10.2],
                   "high": [10.15, 10.3], "low": [10, 10.15], "volume": [1, 1]},
    }, DAY)

    view, quality = combine_minute_views("600000.SH", DAY, ("0931", "0932"), [primary])

    assert view and view["prices"] == [10.2, 10.2]
    assert view["highs"] == [None, 10.3] and view["lows"] == [10, None]
    assert quality["merged"]["ohlcv"]["valid"] == 0


def test_分时接口与诊断接口返回同一根分钟和缺口(monkeypatch: pytest.MonkeyPatch) -> None:
    """使用 Flask 真实路由验证逐分钟来源、高低价和诊断覆盖之间的契约。"""
    from flask import Flask
    from client.app import market_api

    app = Flask(__name__)
    app.register_blueprint(market_api.market_bp, url_prefix="/api/local/market")
    bar = {"open": 10.01, "high": 10.03, "low": 9.99, "close": 10.02, "volume": 3, "amount": 3003}
    primary = MinuteSource("qmt_shared", {"0931": {"close": 10.02}, "0932": {"close": 10.01}})
    archive = MinuteSource("tdx_file", {"0931": bar, "0932": bar})

    def read(source: object, code: str, day: date, *, diagnose: bool = False) -> tuple[dict | None, dict]:
        assert day == DAY and code == CODE
        return combine_minute_views(code, day, ("0931", "0932"), [primary, archive])

    monkeypatch.setattr(market_api, "_get_source", object)
    monkeypatch.setattr(market_api, "read_intraday", read)
    monkeypatch.setattr(market_api.quote_reader, "read", lambda *_: {
        "data": {CODE: {"source": "qmt_shared"}}, "checked_at": NOW.isoformat(),
    })
    with app.test_client() as client:
        view = client.get(f"/api/local/market/intraday?code={CODE}&date={DAY}").get_json()["data"]
        quality = client.get(f"/api/local/market/intraday/quality?codes={CODE}&date={DAY}").get_json()["data"]

    report = quality["reports"][0]["merged"]
    assert report["ohlcv"]["valid"] == 1 and report["price"]["valid"] == 2
    assert view["point_sources"] == ["tdx_file", "qmt_shared"]
    assert view["highs"] == [10.03, None] and view["lows"] == [9.99, None]
    assert report["ohlcv"]["conflicts"] == view["ohlcv_conflicts"] == ["0932"]


def test_盘前指定今日不泄漏尚未发生的开盘价() -> None:
    """同一份完整观测在开盘前不可用，开盘后只显示已到时点。"""
    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"index": ["20261126093000", "20261126093100"],
                    "fields": {"close": [9.0, 10.0], "volume": [1, 2]}}

    calendar = SimpleNamespace(is_trading_day=lambda _day: True, is_degraded=lambda _day: False,
                               previous_trading_day=lambda _day: date(2026, 11, 25))
    shared = {"calendar": calendar, "local_only": True}

    before, quality = read_intraday(Source(), CODE, DAY, now=NOW.replace(minute=25), **shared)
    opening, _ = read_intraday(Source(), CODE, DAY, now=NOW.replace(minute=30, second=0), **shared)

    assert before is None and quality["merged"]["price"]["expected"] == 0
    assert opening and opening["times"] == ["0930"] and opening["prices"] == [9.0]


def test_原生分时按交易日和分钟核验预热与昨收() -> None:
    """乱序、冲突、重复、无效日期和秒钟不能污染前序指标和昨日基准。"""
    prior = date(2026, 11, 25)
    payload = {"index": ["20261125145900", "20261125145800", "20261125145900", "20261125150000",
                         "20261125150000", "20261100999900", "20261125145790", "20261126093100",
                         "20261126093290", "20261127093100"],
               "fields": {"close": [9, 8, 9, 10, 11, 12, 13, 14, 15, 16], "volume": [10] * 10}}

    source = native_minute_series(payload, DAY, reference_day=prior)

    assert source.seed_prices == [8, 9] and source.pre_close is None
    assert list(source.points) == ["0931"] and source.points["0931"]["close"] == 14


@pytest.mark.parametrize(("actual", "reason", "status", "description"), [
    ("20261124", "intraday_cache_stale", "stale", "早于"),
    ("20261127", "intraday_trade_date_mismatch", "missing", "晚于"),
])
def test_未取得目标分时时按方向披露最近有效日期(
    monkeypatch: pytest.MonkeyPatch, actual: str, reason: str, status: str, description: str,
) -> None:
    """只读响应既不能把过期记录改为目标日，也不能把历史请求的较新记录说成过期。"""
    from flask import Flask
    from client.app import market_api
    from client.services import tdx_import_service

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"index": [actual + "145900", "20990101150000"],
                    "fields": {"close": [10, 12], "volume": [2, 3]}}

    now = NOW.replace(day=27, hour=16)
    calendar = SimpleNamespace(is_trading_day=lambda d: d.weekday() < 5, is_degraded=lambda _: False,
                               previous_trading_day=lambda _: date(2026, 11, 25))
    source = Source()
    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", lambda *_: None)
    view, quality = read_intraday(source, CODE, DAY, now=now, calendar=calendar, local_only=True)

    primary = quality["sources"]["qmt_shared"]
    assert view is None and primary["reason_code"] == reason and primary["status"] == status
    assert primary["latest_available_date"] == date.fromisoformat(actual).isoformat()
    assert primary["price"]["valid"] == 0 and primary["price"]["coverage"] == 0
    app = Flask(__name__)
    app.register_blueprint(market_api.market_bp, url_prefix="/api/local/market")
    monkeypatch.setattr(market_api, "_get_source", lambda: source)
    monkeypatch.setattr(market_api, "read_intraday", lambda *_: (view, quality))
    with app.test_client() as client:
        result = client.get(f"/api/local/market/intraday?code={CODE}&date={DAY}").get_json()
    assert result["code"] == 404 and description in result["msg"]
    assert primary["latest_available_date"] in result["msg"] and str(DAY) in result["msg"]


def test_同日其他来源分时不沿用缺失前一日之前的价格预热(monkeypatch: pytest.MonkeyPatch) -> None:
    """原生缓存落后多个交易日，其他来源的目标日价格仍可独立展示。"""
    from client.services import tdx_import_service

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"index": ["20261124145900", "20261124150000"],
                    "fields": {"close": [10, 11], "volume": [2, 3]}}

    calendar = SimpleNamespace(is_trading_day=lambda _: True, is_degraded=lambda _: False,
                               previous_trading_day=lambda _: date(2026, 11, 25))
    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", lambda code, day: {
        "code": code, "trade_date": day, "times": ["0931"], "prices": [12.0],
    })

    view, quality = read_intraday(Source(), CODE, DAY, now=NOW.replace(hour=16), calendar=calendar, local_only=True)

    assert view and view["prices"] == [12.0] and view["seed_prices"] == []
    assert view["trade_date"] == "20261126" and view["qmt_latest_available_date"] == "2026-11-24"
    assert view["fallback_reason"] == "intraday_cache_stale"
    assert quality["sources"]["qmt_shared"]["status"] == "stale"


def test_停牌不能标记为原生缓存过期() -> None:
    primary = native_minute_series({
        "index": ["20261124150000"], "fields": {"close": [9], "volume": [2]},
        "suspended_on": "20261126",
    }, DAY, reference_day=date(2026, 11, 25))

    assert primary.suspended and primary.reason is None and not primary.seed_prices


def test_缓存日只认开市日可用分钟_排除午休盘后和未闭合记录(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import tdx_import_service

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"index": ["20261123150000", "20261124150000", "20261125120000",
                              "20261125150100", "20261127093400"],
                    "fields": {"close": [10, 11, 12, 13, 14], "volume": [2] * 5}}

    calendar = SimpleNamespace(is_trading_day=lambda d: d.day != 24, is_degraded=lambda _: False,
                               previous_trading_day=lambda _: date(2026, 11, 25))
    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", lambda *_: None)

    view, quality = read_intraday(Source(), CODE, DAY, now=NOW.replace(day=27), calendar=calendar,
                                  local_only=True)

    assert view is None and quality["sources"]["qmt_shared"]["latest_available_date"] == "2026-11-23"


@pytest.mark.parametrize("reference", [None, date(2026, 11, 25), date(2026, 11, 27)])
def test_预热只允许已核实的前一交易日正常时段(reference: date | None) -> None:
    source = native_minute_series({
        "index": ["20261124150000", "20261125092500", "20261125113000", "20261125120000",
                  "20261125130000", "20261125130100", "20261125150000", "20261126093100", "20261127150000"],
        "fields": {"close": [10, 11, 12, 13, 14, 15, 16, 17, 18], "volume": [2] * 9},
    }, DAY, reference_day=reference)

    valid = reference == date(2026, 11, 25)
    assert source.seed_prices == ([12, 15, 16] if valid else [])
    assert source.pre_close == (16 if valid else None)


def test_已登记指数的量额不能计算点位均价() -> None:
    """指数保留分钟点位和量额，均价列留空，股票和 ETF 保留原均价算法。"""
    primary = native_minute_series({"index": ["20261126093100", "20261126093200"],
                                    "fields": {"close": [10, 12], "volume": [1, 2], "amount": [1000, 2400]}}, DAY)
    for code in ("000300.SH", CODE, "000001.SZ", "510300.SH"):
        view, _ = combine_minute_views(code, DAY, ("0931", "0932"), [primary])
        assert view and view["prices"] == [10, 12] and view["volumes"] == [1, 2]
        assert view["avg_prices"] == ([None, None] if code in ("000300.SH", CODE) else [10.0, 11.333])


def test_股票均价遇到分钟缺口或量额缺失不能重新起算() -> None:
    """均价累计含开盘基准点，首次缺口以后保留空值，覆盖率仍逐分钟独立核对。"""
    expected = ("0931", "0932", "0933")
    for missing in ("0932", "amount"):
        points = {moment: {"close": 10, "amount": 1000, "volume": 1} for moment in ("0930", *expected)}
        points["0930"]["amount"] = 900
        if missing == "0932":
            del points["0932"]
        else:
            del points["0932"]["amount"]

        view, quality = combine_minute_views("600000.SH", DAY, expected, [MinuteSource("qmt_shared", points)])

        assert view and view["avg_prices"] == [9, 9.5] + [None] * (len(points) - 2)
        assert quality["merged"]["price"]["missing"] == (["0932"] if missing == "0932" else [])
        assert quality["merged"]["price"]["latest"] == "0933"
        assert quality["merged"]["ohlcv"]["valid"] == 0


def test_历史仓储不得将其他证券的数据改标当前代码(monkeypatch: pytest.MonkeyPatch) -> None:
    """仓储错股时不得重新标记代码入图。"""
    from client.services import tdx_import_service

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {}

    calendar = SimpleNamespace(is_trading_day=lambda _day: True, is_degraded=lambda _day: False,
                               previous_trading_day=lambda _day: date(2026, 11, 25))
    wrong = {"code": "000001.SH", "trade_date": "20261126", "times": ["0931"], "prices": [12]}
    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", lambda *a, **kw: wrong)

    data, quality = read_intraday(Source(), CODE, DAY, now=NOW.replace(hour=16), calendar=calendar, local_only=True)

    assert data is None and quality["sources"]["tdx_file"]["reason_code"] == "intraday_symbol_mismatch"


@pytest.mark.parametrize(("has_reference", "reference_date", "issue"), [
    (True, "2026-11-25", None), (False, None, "缺少原始收盘"),
    (True, "2026-11-24", "不符"), (True, "2026-11-27", "不符"), (True, None, "不符"),
])
def test_分时透传归档昨收日期或缺失原因(monkeypatch: pytest.MonkeyPatch, has_reference: bool,
                                  reference_date: str | None, issue: str | None) -> None:
    """离线时保留价格和真实昨收证据，缺少前一交易日归档时只提示原因。"""
    from client.services import tdx_import_service

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {}

    calendar = SimpleNamespace(is_trading_day=lambda _day: True, is_degraded=lambda _day: False,
                               previous_trading_day=lambda _day: date(2026, 11, 25))

    def read_stored(code: str, day: str, *, include_reference: bool = True) -> dict:
        assert include_reference
        return {"code": code, "trade_date": day, "times": ["0931"], "prices": [12.0],
                "pre_close": 11.0 if has_reference else None,
                "pre_close_date": reference_date,
                "pre_close_reason": None if has_reference else "缺少原始收盘"}

    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", read_stored)
    view, _ = read_intraday(Source(), CODE, DAY, now=NOW.replace(hour=16), calendar=calendar, local_only=True)

    assert view and view["prices"] == [12.0]
    assert view["pre_close"] == (11.0 if issue is None else None)
    assert view["pre_close_date"] == ("2026-11-25" if issue is None else None)
    if issue is None:
        assert view["pre_close_reason"] is None
    else:
        assert issue in view["pre_close_reason"]


@pytest.mark.parametrize(("field", "bad", "issue"), [
    ("code", "000001.SH", "intraday_symbol_mismatch"),
    ("trade_date", "20261125", "intraday_trade_date_mismatch"),
])
def test_按日查询拒绝旧数据源明确返回的错股错日(field: str, bad: str, issue: str) -> None:
    """兼容入口也不能把其他目标的真实报价标为当前目标。"""
    source = SimpleNamespace(get_intraday_by_date=lambda *_: {
        "code": CODE, "trade_date": "20261126", "times": ["0931"], "prices": [10], field: bad})
    calendar = SimpleNamespace(is_trading_day=lambda _day: True, is_degraded=lambda _day: False)

    data, quality = read_intraday(source, CODE, DAY, now=NOW, calendar=calendar)

    assert data is None and quality["status"] == issue


def test_only_minutes_fully_inside_a_verified_halt_are_removed() -> None:
    left = NOW.replace(minute=31, second=15)
    right = NOW.replace(minute=33, second=20)
    assert expected_minutes(DAY, NOW, ((left, right),)) == ("0931", "0932")


@pytest.mark.parametrize("requested_day, target_day, expected_count", [
    (None, date(2026, 11, 26), 240),
    (date(2026, 11, 27), date(2026, 11, 27), 0),
])
def test_before_open_uses_previous_session_only_for_implicit_date(
    monkeypatch: pytest.MonkeyPatch, requested_day: date | None, target_day: date, expected_count: int,
) -> None:
    """跨到下一交易日但尚未开盘时，默认分时仍可读取上一交易日。"""
    from client.services import readonly_intraday, tdx_import_service

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"index": ["20261126150000"], "fields": {"close": [10.0], "volume": [3]}}

    class Calendar:
        def is_trading_day(self, day: date) -> bool:
            return True

        def is_degraded(self, day: date) -> bool:
            return False

        def previous_trading_day(self, day: date) -> date:
            return date.fromordinal(day.toordinal() - 1)

    tencent_dates = []

    def read_tencent(_code: str, day: date, _timeout: float) -> MinuteSource:
        tencent_dates.append(day)
        return MinuteSource("tencent", {})

    monkeypatch.setattr(readonly_intraday, "_tencent", read_tencent)
    monkeypatch.setattr(tdx_import_service, "read_tdx_intraday", lambda *_args, **_kwargs: None)
    before_open = datetime(2026, 11, 27, 0, 30, tzinfo=BEIJING)
    data, quality = read_intraday(Source(), "600519.SH", requested_day, now=before_open,
                                  calendar=Calendar(), diagnose=True)

    assert quality["trade_date"] == target_day.isoformat()
    assert quality["merged"]["price"]["expected"] == expected_count
    if requested_day is None:
        assert data is not None and data["times"] == ["1500"]
        assert data["trade_date"] == "20261126" and tencent_dates == [target_day]
    else:
        assert data is None and not tencent_dates


def test_full_day_suspension_skips_extra_sources_and_has_no_expected_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    """日内无应检分钟的已确认停牌直接返回。"""
    from client.services import readonly_intraday

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"suspended_on": "20261126", "index": ["20261125150000"], "fields": {"close": [10.0]}}

    class Calendar:
        def is_trading_day(self, day: date) -> bool:
            return True

        def is_degraded(self, day: date) -> bool:
            return False

        def previous_trading_day(self, day: date) -> date:
            return date(2026, 11, 25)

    def unexpected_read(*_args: object) -> None:
        pytest.fail("已确认全天停牌后仍然读取了其他公开源")

    monkeypatch.setattr(readonly_intraday, "_tencent", unexpected_read)
    monkeypatch.setattr(readonly_intraday, "read_szse_halts", unexpected_read)
    data, quality = read_intraday(Source(), "300670.SZ", DAY, now=NOW, calendar=Calendar(), diagnose=True)

    assert data is None and quality["status"] == "suspended"
    assert quality["merged"]["price"]["expected"] == 0 and quality["merged"]["price"]["coverage"] is None
    assert set(quality["sources"]) == {"qmt_shared"}


def test_index_minutes_ignore_stock_suspension_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """指数的公开分时不受个股停牌标记影响。"""
    from client.services import readonly_intraday

    class Source:
        def read_native_minutes(self, code: str, count: int, timeout: float) -> dict:
            return {"suspended_on": "20261126", "index": ["20261125150000"], "fields": {"close": [10.0]}}

    calendar = SimpleNamespace(is_trading_day=lambda _day: True, is_degraded=lambda _day: False,
                               previous_trading_day=lambda _day: date(2026, 11, 25))
    calls: list[tuple[str, date]] = []

    def read_tencent(code: str, day: date, _timeout: float) -> MinuteSource:
        calls.append((code, day))
        return MinuteSource("tencent", {"0931": {"close": 3500.0}, "0932": {"close": 3510.0}})

    monkeypatch.setattr(readonly_intraday, "_tencent", read_tencent)
    data, quality = read_intraday(Source(), "000001.SH", DAY, now=NOW, calendar=calendar)

    assert calls == [("000001.SH", DAY)]
    assert data is not None and data["source"] == "tencent" and data["trade_date"] == "20261126"
    assert data["times"] == ["0931", "0932"] and data["prices"] == [3500.0, 3510.0]
    assert data["instrument_kind"] == "index"
    assert quality["merged"]["price"]["missing"] == ["0933"]


def test_szse_halt_is_read_from_the_official_index_and_matching_document(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import market_halts

    identifier = "t20261126_623890.html"
    index = f"var curHref = './{identifier}';"
    body = """时间：2026-11-26
    <div id="desContent"><p>“样本转债”（123291）盘中波动，本所自今日09时31分15秒起对该债券实施临时停牌，
    于09时33分20秒复牌。</p></div>"""
    responses = iter((index, body))
    monkeypatch.setattr(market_halts, "public_response",
                        lambda *_args, **_kwargs: SimpleNamespace(content=next(responses).encode("utf-8")))
    try:
        rows = market_halts.read_szse_halts("123291.SZ", DAY, 2.0)
        assert len(rows) == 1
        assert rows[0].start == NOW.replace(minute=31, second=15)
        assert rows[0].resume == NOW.replace(second=20)
        assert rows[0].url.endswith(identifier)
        assert market_halts.read_szse_halts("127120.SZ", DAY, 2.0) == ()
    finally:
        market_halts._read_szse_day.cache_clear()


def test_fill_matching_gap_and_keep_price_coverage_separate() -> None:
    primary = native_minute_series({
        "index": ["20261125150000", "20261126093100", "20261126093300"],
        "fields": {
            "close": [111, 113, 116], "open": [111, 112, 115],
            "high": [111, 114, 117], "low": [110, 110, 114],
            "volume": [9, 10, 11], "amount": [100, 110, 120],
        },
    }, DAY, reference_day=date(2026, 11, 25))
    tencent = parse_tencent_minutes(CODE, {
        "data": {"date": "20261126", "data": ["0930 112 9", "0931 113 19",
                                                          "0932 114 25", "0934 117 39", "1501 118 70"]},
        "qt": {"sz399001": ["51", "指数", "399001", "116", "111"]},
    }, DAY)
    view, quality = combine_minute_views(CODE, DAY, expected_minutes(DAY, NOW), [primary, tencent])
    assert view["times"] == ["0930", "0931", "0932", "0933"]
    assert view["prices"] == [112, 113, 114, 116]
    assert view["volumes"][2] is None
    assert view["point_sources"] == ["tencent", "qmt_shared", "tencent", "qmt_shared"]
    assert view["source"] == "mixed"
    assert view["pre_close"] == 111
    assert quality["merged"]["price"]["coverage"] == 1
    assert quality["merged"]["ohlcv"]["valid"] == 2
    assert quality["sources"]["qmt_shared"]["price"]["missing"] == ["0932"]
    assert quality["sources"]["tencent"]["opening_price"] == 112
    assert quality["sources"]["tencent"]["after_close_points"] == [{"minute": "1501", "price": 118}]
    assert quality["sources"]["tencent"]["price"]["valid"] == 2


def test_conflicting_duplicate_and_cross_day_are_rejected() -> None:
    tencent = parse_tencent_minutes(CODE, {
        "data": {"date": "20261125", "data": ["0931 114 12"]},
    }, DAY)
    assert tencent.reason == "intraday_trade_date_mismatch"
    native = native_minute_series({
        "index": ["20261126093200", "20261126093200"],
        "fields": {"close": [113, 114], "volume": [1, 1]},
    }, DAY)
    _, quality = combine_minute_views(CODE, DAY, ("0931", "0932"), [native, tencent])
    assert quality["sources"]["qmt_shared"]["price"]["valid"] == 0
    assert quality["sources"]["qmt_shared"]["conflicts"] == ["0932"]


def test_tencent_minute_failure_budget_distinguishes_confirmed_empty_from_broken_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认无数据不耗用失败次数，坏载荷经过三次实际请求后停用分时能力。"""
    from client.services import market_read_budget, readonly_intraday

    symbol = "sz000000"
    empty = {"date": "", "data": ["  0"]}
    bodies = iter((
        empty, empty, empty,
        "无效分时对象",
        {"date": "20261126", "data": "无效列表"},
        {"date": "20261126", "data": ["0999 101 12", "abcd 101 12", "0931 0 12"]},
    ))
    calls = []

    def fetch(_url: str, _timeout: float, **_options: object) -> SimpleNamespace:
        calls.append(symbol)
        body = next(bodies)
        return SimpleNamespace(json=lambda: {"code": 0, "data": {symbol: {"data": body}}})

    def read() -> MinuteSource:
        return _read_minutes(lambda timeout: readonly_intraday._tencent("000000.SZ", DAY, timeout), "tencent", 1.0)

    monkeypatch.setattr(market_read_budget, "_CAPABILITY_FAILURES", {})
    monkeypatch.setattr(readonly_intraday, "public_response", fetch)
    for _ in range(3):
        result = read()
        assert result.points == {} and result.reason is None

    assert read().reason == "source_payload_invalid"
    assert read().reason == "source_payload_invalid"
    assert read().reason == "source_excluded"
    assert read().reason == "source_excluded"
    assert calls == [symbol] * 6


def test_unknown_source_or_zero_expected_has_empty_ratio() -> None:
    _, quality = combine_minute_views(CODE, DAY, (), [MinuteSource("qmt_shared", {}, reason="source_unavailable")])
    assert quality["merged"]["price"]["coverage"] is None
    assert quality["sources"]["qmt_shared"]["price"]["coverage"] is None


def test_each_source_records_when_its_read_finished() -> None:
    """保留来源完成时间，供首见采样比较真实读取时间。"""
    before = datetime.now(BEIJING)
    lane = _read_minutes(lambda _: MinuteSource("qmt_shared", {"0931": {"close": 109.0}}), "qmt_shared", 1.0)
    _, quality = combine_minute_views(CODE, DAY, ("0931",), [lane])
    observed = datetime.fromisoformat(quality["sources"]["qmt_shared"]["checked_at"])
    assert before.replace(microsecond=before.microsecond // 1000 * 1000) <= observed <= datetime.now(BEIJING)
