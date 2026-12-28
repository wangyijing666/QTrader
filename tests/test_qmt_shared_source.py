# -*- coding: utf-8 -*-
"""QmtSharedSource 字段映射测试（mock 通道客户端，不依赖 QMT）。"""
import json
import time
from datetime import datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from client.services import market_data_fallback
from client.services.data_source import _SOURCE_MAP
from client.services.qmt_shared_source import QmtSharedSource
from client.services.report_dates import BEIJING


def freeze_account_time(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """固定账户相关的北京时间和响应时间，避免测试受执行时段影响。"""
    from types import SimpleNamespace
    from client.app import account_api
    from client.services import qmt_shared_source, report_dates
    from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

    class AccountClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    calendar = VerifiedTradingDays(VERIFIED_SOURCE, tuple(
        datetime(2026, 11, day).date() for day in (13, 16, 17, 18, 19, 20, 23, 24)))
    monkeypatch.setattr(report_dates, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    monkeypatch.setattr(qmt_shared_source, "datetime", AccountClock)
    monkeypatch.setattr(account_api, "datetime", AccountClock)
    monkeypatch.setattr("tests.test_qmt_shared_source.datetime", AccountClock)
    monkeypatch.setattr(time, "time", lambda: now.timestamp())


@pytest.fixture
def account_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """存量盈亏测试固定在已开盘的交易日。"""
    freeze_account_time(monkeypatch, datetime(2026, 11, 17, 16, 10, tzinfo=BEIJING))


def test_source_registered():
    assert _SOURCE_MAP.get("qmt_shared") is QmtSharedSource


class FakeClient:
    def __init__(self, bars=None, queries=None, positions=None, account=None,
                 health_ok=True):
        self.account_id = "TEST_ACCOUNT"
        self._bars = bars or {}
        self._queries = queries or {}
        self._positions = positions
        self._account = account
        self._health_ok = health_ok
        self.request_timeout = 15.0
        self.name_calls = []

    def health(self):
        return {"ok": self._health_ok}

    def requests_ready(self) -> bool:
        return self._health_ok

    def bars(self, code, period="1d", count=100, dividend_type="front"):
        return self._bars.get(period)

    def bars_many(self, codes: list[str], period: str = "1d", count: int = 100,
                  dividend_type: str = "front", timeout: float | None = None) -> dict:
        return {code: self._bars.get(period) for code in codes}

    def query(self, method, args=None, kwargs=None, timeout=None, *, strict=False):
        value = self._queries.get(method)
        if callable(value):
            return value(args)
        return value

    def names(self, codes, timeout=None):
        self.name_calls.append(list(codes))
        value = self._queries.get("names", {})
        return value if isinstance(value, dict) else {}

    def positions(self, account=None, account_type=None):
        return self._positions

    def account(self, account=None, account_type=None):
        return self._account

    def trade_activity(self, kind: str, trade_date: str) -> dict:
        return {"type": kind, "trade_date": trade_date, "ts": time.time(), "rows": []}


def make_source(**kwargs) -> QmtSharedSource:
    source = QmtSharedSource.__new__(QmtSharedSource)
    source._client = FakeClient(**kwargs)
    source._name_cache = {}
    source._account_id = "TEST_ACCOUNT"
    source._available_cache = False
    source._available_at = 0.0
    source._tick_cache = {}
    source._tick_cached_at = 0.0
    return source


@pytest.mark.parametrize(("record", "available"), [
    ({"rows": [], "error": None}, True),
    ({"rows": None, "error": "activity_unavailable"}, False),
    ({"rows": [], "error": None, "trade_date": "2026-01-01"}, False),
    (None, False),
])
def test_today_activity_requires_matching_date_and_success(
    monkeypatch: pytest.MonkeyPatch, record: dict | None, available: bool, account_clock: None,
) -> None:
    source = make_source()

    def read(kind: str, trade_date: str) -> dict | None:
        assert kind == "deal" and trade_date == datetime.now(BEIJING).date().isoformat()
        return {"type": kind, "trade_date": trade_date, "ts": time.time(), **record} if record is not None else None

    monkeypatch.setattr(source._client, "trade_activity", read, raising=False)
    if available:
        result = source.get_trade_activity("deal")
        assert result["rows"] == [] and result["source"] == "qmt_shared"
        assert datetime.fromisoformat(result["read_at"]).date().isoformat() == result["trade_date"]
    else:
        with pytest.raises(ConnectionError):
            source.get_trade_activity("deal")


def test_sector_errors_and_offline_members(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """公开目录正常但未命中和网络不可用必须分别报告，回归不访问真实目录。"""
    from unittest.mock import Mock
    from client.services import market_concepts
    from client.services.market_read_budget import MarketReadError
    from client.services.market_service import MarketService

    monkeypatch.setattr(MarketService, "_sector_list_cache", [{"name": "白酒", "code": "food"}])
    monkeypatch.setattr(MarketService, "_sector_members_cache", {"白酒": ["600519.SH"]})
    empty = Mock()
    empty.json.return_value = {"QuotationCodeTable": {"Data": []}}
    public = Mock(side_effect=[empty, MarketReadError("source_timeout")])
    monkeypatch.setattr(market_concepts, "public_response", public)
    offline = make_source(health_ok=False)
    assert offline.query_sector()["reason_code"] == "sector_source_unavailable"
    assert offline.get_sector_members("白酒") == ["600519.SH"]
    online = make_source(queries={"get_full_tick": {}})
    assert online.query_sector("未知")["reason_code"] == "sector_not_found"
    unavailable = online.query_sector("未知")
    assert unavailable["reason_code"] == "sector_catalog_unavailable"
    assert unavailable["source_reason"] == "source_timeout"
    assert public.call_count == 2
    assert online.query_sector()["reason_code"] == "sector_no_quotes"

    def broken_channel(args: list) -> dict:
        raise TimeoutError("通道超时")

    online._client._queries["get_full_tick"] = broken_channel
    assert online.query_sector("白酒")["reason_code"] == "sector_request_failed"
    online._client._queries["get_full_tick"] = {"600519.SH": {"lastPrice": 10, "lastClose": 9}}
    assert online.query_sector("白酒")["data"]["member_count"] == 1

    monkeypatch.setattr(MarketService, "_ensure_sector_cache", lambda self: None)
    monkeypatch.setattr(MarketService, "_sector_list_cache", None)
    monkeypatch.setattr(MarketService, "_sector_list_path", tmp_path / "missing.json")
    assert online.query_sector()["reason_code"] == "sector_catalog_unavailable"


def test_named_industry_index_history_uses_index_identity_and_local_read_stays_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同名本地行业的成分股快照不能代替指数收盘序列；本地查询不访问公开目录。"""
    from unittest.mock import Mock
    from client.services import market_concepts
    from client.services.market_service import MarketService

    source = make_source()
    monkeypatch.setattr(MarketService, "get_sector_list", lambda *_a, **_k: [{"name": "半导体", "code": "IND_37"}])
    public = Mock(return_value={"concept_identity": {"code": "BK1036", "name": "半导体"}})
    monkeypatch.setattr(market_concepts, "query_concept_sector", public)

    result = source.query_sector("半导体", view="index_daily", trade_date="2026-12-03", daily_count=5)

    assert result["concept_identity"]["code"] == "BK1036"
    public.assert_called_once_with("半导体", trade_date="2026-12-03", start_date="", daily_count=5)
    assert source.query_sector("本地未收录", view="local_snapshot")["reason_code"] == "sector_not_found"
    assert public.call_count == 1


def test_local_sector_without_catalog_never_refreshes_from_the_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """仅本地取证时，磁盘目录缺失应直接报告，不能触发首次联网建库。"""
    from unittest.mock import Mock
    from client.services.market_service import MarketService

    refresh = Mock(side_effect=AssertionError("不能联网创建目录"))
    monkeypatch.setattr(MarketService, "_sector_list_cache", None)
    monkeypatch.setattr(MarketService, "_sector_list_path", tmp_path / "missing.json")
    monkeypatch.setattr(MarketService, "_refresh_sector_cache", refresh)

    result = make_source().query_sector("半导体", view="local_snapshot")

    assert result["reason_code"] == "sector_catalog_unavailable"
    refresh.assert_not_called()


def test_local_sector_actions_pass_the_source_limit_to_each_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """专业角色读取目录、成分及强弱时，显式将本地范围传到实际数据入口。"""
    from unittest.mock import Mock
    from client.services import market_service
    from client.tools import market_tools

    catalog = Mock()
    catalog.get_sector_list.return_value = [{"name": "银行"}]
    catalog.get_sector_members.return_value = ["600036.SH"]
    source = Mock()
    source.query_sector.return_value = {"data": []}
    monkeypatch.setattr(market_service, "get_market_service", lambda: catalog)
    monkeypatch.setattr(market_tools, "_get_source", lambda: source)

    assert market_tools.get_sector_list(local_only=True)["data"] == [{"name": "银行"}]
    assert market_tools.get_sector_members("银行", local_only=True)["data"] == ["600036.SH"]
    assert market_tools.get_sector_sentiment(local_only=True)["data"] == []
    catalog.get_sector_list.assert_called_once_with(strict=True, allow_refresh=False)
    catalog.get_sector_members.assert_called_once_with("银行", strict=True, allow_refresh=False)
    source.query_sector.assert_called_once_with(top_n=10, direction="top", dated=True, view="local_snapshot")
    source.get_sector_list.assert_not_called()
    source.get_sector_members.assert_not_called()


def test_long_kline_stays_on_tdx_after_qmt_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"dates": ["20261030"], "source": "mysql", "data_source": "tdx", "stale": True}
    monkeypatch.setattr(market_data_fallback, "kline", lambda *args, tdx_only: stored if tdx_only else None)
    bars = bars_payload(["20261102", "20261103"], 1, daily=True)
    source = make_source(health_ok=False, bars={"1d": bars})
    assert source.get_kline("600519.SH", "1M") is stored
    source._client._health_ok = True
    assert source.get_kline("600519.SH", "1M") is stored


def bars_payload(dates, bars_per_day, base=10.0, volume=100, daily=False):
    index = []
    fields = {key: [] for key in
              ("open", "high", "low", "close", "volume", "amount")}
    for date in dates:
        for i in range(bars_per_day):
            if daily:
                index.append(date)
            else:
                minute = 9 * 60 + 30 + 1 + i
                hour, mm = divmod(minute, 60)
                index.append("%s%02d%02d00" % (date, hour, mm))
            close = base + i * 0.01
            fields["open"].append(close)
            fields["high"].append(close + 0.01)
            fields["low"].append(close - 0.01)
            fields["close"].append(close)
            fields["volume"].append(volume)
            fields["amount"].append(close * volume * 100)
    return {"index": index, "fields": fields}


class TestQuote:
    @pytest.mark.parametrize("bad", [True, False, -1, 0, float("inf"), float("nan")])
    def test_无效最新价不得映射为有效行情(self, bad: object) -> None:
        """拒绝布尔、非正和非有限最新价，不影响同批其他证券。"""
        from client.services.qmt_utils import _build_quote_from_tick

        result = _build_quote_from_tick("600000.SH", {"lastPrice": bad, "lastClose": 10})

        assert result is None

    @pytest.mark.parametrize("previous", [{}, {"lastClose": 0}, {"lastClose": True}, {"lastClose": float("nan")}])
    def test_缺昨收和股本不得伪造平盘或零市值(self, previous: dict) -> None:
        """有效现价可用于展示，缺少原始操作数时不生成衍生值。"""
        from client.services.qmt_utils import _build_quote_from_tick

        quote = _build_quote_from_tick("600000.SH", {"lastPrice": 10.25, **previous})

        assert quote and quote["last_price"] == 10.25
        for field in ("last_close", "change", "change_pct", "amplitude", "market_cap", "turnover_rate",
                      "float_cap", "volume", "amount", "open", "high", "low", "total_volume", "float_volume"):
            assert quote[field] is None
        assert not {"observed_amount", "observed_volume_hands", "reference_close_observed"}.intersection(quote)

    def test_盘口异常按档隔离且整批可归档(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """异常档位留空并保留原序号，其他证券正常，序列化拒绝非标准数字。"""
        from client.services import stock_quote_archive

        source = make_source(queries={"get_full_tick": {
            "600000.SH": {"lastPrice": 10.0, "lastClose": 9.99, "volume": float("inf"), "amount": float("nan"),
                          "askPrice": [float("nan"), 10.02], "askVol": [True, 10],
                          "bidPrice": [9.99, -1], "bidVol": [20, float("inf")], "time": float("inf")},
            "510300.SH": {"lastPrice": 4.009, "lastClose": 4, "volume": 0, "amount": 0},
        }})
        stored: list[str] = []
        monkeypatch.setattr(stock_quote_archive, "save_quotes",
                            lambda rows, _: stored.append(json.dumps(rows, allow_nan=False)))

        result = source.get_realtime_quotes(["600000.SH", "510300.SH"])

        assert json.loads(stored[0]) == result
        stock, fund = result["600000.SH"], result["510300.SH"]
        assert stock["volume"] is None and stock["amount"] is None and "as_of" not in stock
        assert stock["ask_prices"] == [None, 10.02] and stock["ask_vols"] == [None, 10]
        assert stock["bid_prices"] == [9.99, None] and stock["bid_vols"] == [20, None]
        assert fund["change"] == 0.009 and fund["observed_amount"] == fund["observed_volume_hands"] == 0

    @pytest.mark.parametrize(("unit", "quantity", "observed"), [
        ("股", 12500, "observed_volume_shares"), ("手", 125, "observed_volume_hands"),
    ])
    def test_成交量与换手率按明确单位和流通股本计算(self, unit: str, quantity: int, observed: str) -> None:
        """原始观测保留来源单位，页面统一按手展示，换手率不使用总股本。"""
        from client.services.qmt_utils import _build_quote_from_tick

        quote = _build_quote_from_tick("600000.SH", {
            "lastPrice": 10, "lastClose": 9.9, "volume": quantity, "volume_unit": unit, "pvolume": 99999,
            "float_volume": 1_000_000, "total_volume": 2_000_000,
        })

        assert quote and quote[observed] == quantity and quote["volume"] == 125
        assert quote["turnover_rate"] == 1.25 and quote["market_cap"] == 0.2 and quote["float_cap"] == 0.1

    def test_realtime_quote(self) -> None:
        source = make_source(queries={
            "get_full_tick": {
                "600000.SH": {
                    "lastPrice": 10.5, "lastClose": 10.0, "open": 10.0,
                    "high": 10.6, "low": 9.9, "volume": 1000, "amount": 10500,
                    "time": 1794380400000,
                }
            }
        })
        quote = source.get_realtime_quote("600000.SH")
        assert quote["last_price"] == 10.5
        assert quote["change_pct"] == 5.0
        assert quote["as_of"] == "2026-11-11T15:00:00+08:00"

    def test_missing_tick_returns_none(self):
        source = make_source(queries={"get_full_tick": {}})
        assert source.get_realtime_quote("600000.SH") is None


    def test_realtime_quotes_fill_missing_names(self) -> None:
        source = make_source(queries={
            "get_full_tick": {
                "600000.SH": {"lastPrice": 10.5, "lastClose": 10.0},
                "000001.SZ": {"lastPrice": 12.0, "lastClose": 11.8},
            },
            "names": {"600000.SH": "浦发银行", "000001.SZ": "平安银行"},
        })
        quotes = source.get_realtime_quotes(["600000.SH", "000001.SZ"])
        assert quotes["600000.SH"]["name"] == "浦发银行"
        assert quotes["000001.SZ"]["name"] == "平安银行"
        assert "as_of" not in quotes["600000.SH"]
class TestKline:
    def test_strict_daily_read_never_uses_page_history(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        code = "600000.SH"
        source = make_source(bars={})
        old = {"dates": ["20261111"], "close": [10.0], "source": "mysql"}
        monkeypatch.setattr(market_data_fallback, "kline", lambda *_, tdx_only: old if tdx_only else None)

        def request(*args: object, strict: bool = False) -> dict:
            if strict:
                raise TimeoutError("共享通道超时")
            return {}

        monkeypatch.setattr(source._client, "bars_many", request)
        with pytest.raises(TimeoutError):
            source.get_batch_kline_strict([code], 40, "front")
        assert source.get_batch_kline([code]) == {code: old}

    def test_kline_mapping(self):
        bars = bars_payload(["20260105", "20260106"], 1, daily=True)
        kline = QmtSharedSource._map_bars("600000.SH", "1d", bars, 2)
        assert kline["dates"] == ["20260105", "20260106"]
        assert kline["close"] == [10.0, 10.0]
        assert kline["period"] == "1d"

    def test_empty_bars_returns_none(self):
        source = make_source(bars={})
        assert source.get_kline("600000.SH") is None

    def test_daily_and_long_period_batch_uses_tdx_for_stocks_and_indices(self, monkeypatch: pytest.MonkeyPatch) -> None:
        codes = ["600000.SH", "000300.SH"]
        calls: list[tuple] = []

        def stored(code: str, period: str, count: int, dividend_type: str, *, tdx_only: bool) -> dict:
            calls.append((code, period, count, dividend_type, tdx_only))
            return {"code": code, "data_source": "tdx"}

        monkeypatch.setattr(market_data_fallback, "kline", stored)
        source = make_source(health_ok=True)
        monkeypatch.setattr(source._client, "bars_many", lambda *_: pytest.fail("日线批量查询不得读取 QMT"))
        for period in ("1d", "1w", "1M", "1Q", "1Y"):
            assert set(source.get_batch_kline(codes, period, 2)) == set(codes)
        assert len(calls) == 10 and all(call[-1] is True for call in calls)


class TestIntraday:
    @pytest.fixture(autouse=True)
    def intraday_calendar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """固定交易日顺序，周末不计入前一交易日，不依赖机器日历。"""
        from client.services.trading_calendar import TradingCalendar, VERIFIED_SOURCE, VerifiedTradingDays

        days = tuple(datetime(2026, 11, day).date() for day in (6, 9, 10, 11))
        monkeypatch.setattr(TradingCalendar, "verified_days", lambda _: VerifiedTradingDays(VERIFIED_SOURCE, days))

    @pytest.mark.parametrize("index", [
        ["20261111093200", "20261110093100"],
        ["20261110093200", "20261110093100"],
        ["20261110093100", "20261110093159"],
        ["20261110093100", "20261110999900"],
        ["20261110093100", "20261110096000"],
        ["20261110093100", "20261110"],
        ["20260230093100", "20261110093100"],
    ])
    def test_分时时间异常不得进入序列或指标预热(self, index: list[str]) -> None:
        """乱序、重复或无效分钟不能污染分时，后一天的数据尤其不能用来预热。"""
        bars = bars_payload(["20261110"], 2)
        bars["index"] = index

        actual = QmtSharedSource._build_intraday("600000.SH", bars, 9.99, "20261110")

        assert actual is None

    def test_分时接收跨日竞价和午休且使用真实高低价(self) -> None:
        """跨日先取前序收盘作预热，允许早盘集合竞价和午休空档，不生成中间行情。"""
        bars = bars_payload(["20261110"], 8)
        bars["index"] = ["20261109150000", "20261110092500", "20261110093000", "20261110093100",
                         "20261110113000", "20261110130100", "20261110145700", "20261110150000"]

        actual = QmtSharedSource._build_intraday("600000.SH", bars, 10.0, "20261110")
        del bars["fields"]["high"], bars["fields"]["low"]
        absent = QmtSharedSource._build_intraday("600000.SH", bars, 10.0, "20261110")

        assert actual and actual["seed_prices"] == [10.0]
        assert actual["times"] == ["0925", "0930", "0931", "1130", "1301", "1457", "1500"]
        assert actual["highs"] == [10.02, 10.03, 10.04, 10.05, 10.06, 10.07, 10.08]
        assert actual["lows"] == [10.00, 10.01, 10.02, 10.03, 10.04, 10.05, 10.06]
        assert absent and absent["highs"] == absent["lows"] == []

    @pytest.mark.parametrize(("field", "value"), [
        ("close", None), ("close", float("nan")), ("close", 0),
        ("open", None), ("volume", None), ("volume", -1), ("amount", None),
        ("amount", float("inf")), ("lastClose", float("nan")), ("lastClose", True),
        ("high", float("inf")), ("low", None), ("high", 9.8), ("low", 12.0),
    ])
    def test_无效单股不影响同批有效股票(
        self, monkeypatch: pytest.MonkeyPatch, field: str, value: float | None,
    ) -> None:
        """单只证券的空值、无穷值和负成交量均不可污染整批价格。"""
        bad, good = "600000.SH", "000001.SZ"
        raw = {code: bars_payload(["20261111"], 3) for code in (bad, good)}
        ticks = {code: {"time": 1794380400000, "lastClose": 9.99} for code in raw}
        if field == "lastClose":
            ticks[bad][field] = value
        else:
            raw[bad]["fields"][field][1] = value
        source = make_source(queries={"get_full_tick": ticks})
        monkeypatch.setattr(source._client, "bars_many", lambda *_a, **_kw: raw)
        monkeypatch.setattr(market_data_fallback, "intraday", lambda *_: None)

        actual = source.get_intraday_batch([bad, good])

        assert list(actual) == [good]
        assert actual[good]["prices"] == [10.0, 10.01, 10.02]

    def test_错误分钟载荷不得影响整批(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """单股结构损坏时其他股票仍能被完整读取。"""
        codes = [f"{600000 + i}.SH" for i in range(5)]
        raw = {codes[0]: "异常", codes[1]: {"index": True}, codes[2]: {"fields": ["异常"]},
               codes[3]: bars_payload(["20261111"], 3), codes[4]: bars_payload(["20261111"], 3)}
        raw[codes[3]]["fields"]["volume"] = 123
        ticks = {code: {"time": 1794380400000, "lastClose": 9.99} for code in codes}
        source = make_source(queries={"get_full_tick": ticks})
        monkeypatch.setattr(source._client, "bars_many", lambda *_a, **_kw: raw)
        monkeypatch.setattr(market_data_fallback, "intraday", lambda *_: None)

        actual = source.get_intraday_batch(codes)

        assert list(actual) == [codes[4]] and actual[codes[4]]["times"] == ["0931", "0932", "0933"]

    @pytest.mark.parametrize("column", ["volume", "amount", "open", "close"])
    def test_目标日缺列值时不拼接错位分时(self, monkeypatch: pytest.MonkeyPatch, column: str) -> None:
        """目标日的分钟数与价格、量额列必须对齐，不能补零或截掉真实的最新一分钟。"""
        bars = bars_payload(["20261111"], 3)
        bars["fields"][column].pop()
        source = make_source(bars={"1m": bars}, queries={
            "get_full_tick": {"600000.SH": {"time": 1794380400000, "lastClose": 9.99}},
        })
        monkeypatch.setattr(market_data_fallback, "intraday", lambda *_: None)

        actual = source.get_intraday("600000.SH")

        assert actual is None

    @pytest.mark.parametrize(("target", "available"), [
        ("20261109", True), ("20261110", False), ("20261112", False),
    ])
    def test_上一交易日须经日历核验(
        self, monkeypatch: pytest.MonkeyPatch, target: str, available: bool,
    ) -> None:
        """跨周末可取周五收盘，缺周一或日期超出可信日历时不借更早价格作昨收。"""
        bars = bars_payload(["20261106", target], 3)
        bars["index"][2] = "20261106150000"
        source = make_source(bars={"1m": bars})
        monkeypatch.setattr(market_data_fallback, "intraday_by_date", lambda *_: None)

        actual = source.get_intraday_by_date("600000.SH", target)

        if available:
            assert actual and actual["pre_close"] == 10.02
        else:
            assert actual is None

    def test_批量分时只发一次分钟和一次昨收请求(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """去重后批查，逐股按实际日期核验昨收，不能把另一日的报价混入。"""
        first, second, empty = "600000.SH", "000001.SZ", "600519.SH"
        raw = {
            first: bars_payload(["20261111"], 3),
            second: bars_payload(["20261109", "20261110"], 3, base=20.0),
            empty: bars_payload(["20261111"], 3, volume=0),
        }
        raw[second]["index"][2] = "20261109150000"
        ticks = {code: {"time": 1794380400000, "lastClose": 9.99} for code in raw}
        source = make_source(queries={"get_full_tick": ticks})
        monkeypatch.setattr(source._client, "bars", lambda code, *_: raw[code])
        monkeypatch.setattr(market_data_fallback, "intraday", lambda *_: None)
        expected = {code: source.get_intraday(code) for code in (first, second)}
        calls: list[tuple] = []

        def batch(codes: list[str], period: str, count: int, dividend_type: str,
                  timeout: float) -> dict:
            assert 0 < timeout <= source._client.request_timeout
            calls.append((codes, period, count, dividend_type))
            return raw

        def query(method: str, args: list, timeout: float) -> dict:
            assert 0 < timeout <= source._client.request_timeout
            calls.append((method, args))
            return ticks

        monkeypatch.setattr(source._client, "bars_many", batch)
        monkeypatch.setattr(source._client, "query", query)
        monkeypatch.setattr(source._client, "bars", lambda *_: pytest.fail("批量路径不应逐只查询"))

        actual = source.get_intraday_batch([first, second, empty, first])

        assert calls == [([first, second, empty], "1m", 480, "none"),
                         ("get_full_tick", [[first, second, empty]])]
        assert actual == expected
        assert actual[first]["trade_date"] == "20261111" and actual[first]["pre_close"] == 9.99
        assert actual[second]["trade_date"] == "20261110" and actual[second]["pre_close"] == 20.02

    @pytest.mark.parametrize(("prior", "target", "volume", "expected"), [
        ("20261106", "20261109", 100, [10.0, 10.01, 10.02]),
        ("20261106", "20261110", 100, []),
        ("20261109", "20261110", 0, []),
        ("20261111", "20261112", 100, []),
    ])
    def test_同日快照有昨收也必须核验预热交易日(
        self, prior: str, target: str, volume: int, expected: list[float],
    ) -> None:
        """周末正常衔接，缺日前序、全天占位和日历未覆盖时仍保留当日价格。"""
        code = "600000.SH"
        bars = bars_payload([prior, target], 3)
        bars["fields"]["volume"][:3] = [volume] * 3
        stamp = datetime.strptime(target, "%Y%m%d").replace(hour=15, tzinfo=BEIJING)
        tick = {"lastClose": 9.99, "time": int(stamp.timestamp() * 1000)}
        source = make_source(bars={"1m": bars}, queries={"get_full_tick": {code: tick}})

        actual = source.get_intraday_batch([code])[code]

        assert actual["seed_prices"] == expected
        assert actual["pre_close"] == 9.99 and actual["prices"] == [10, 10.01, 10.02]
        assert actual["trade_date"] == target and actual["source"] == "qmt_shared"

    def test_完整批量预热与只读分时同口径且缩略图不变(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """历史日只用前一交易日有效分钟，跳过更早记录、午休、盘后和后续交易日。"""
        from flask import Flask
        from client.app import market_api
        from client.services.readonly_intraday import native_minute_series

        code = "600000.SH"
        bars = bars_payload(["20261110"], 76)
        bars["index"][:8] = ["20261106150000", "20261109092500", "20261109093000", "20261109113000",
                             "20261109120000", "20261109130000", "20261109130100", "20261109150000"]
        bars["index"][-1] = "20261111093100"
        reference = native_minute_series(bars, datetime(2026, 11, 10).date(), datetime(2026, 11, 9).date())
        source = make_source(bars={"1m": bars})
        monkeypatch.setattr(market_api, "_get_source", lambda: source)
        monkeypatch.setattr("client.services.intraday_cache.get_cached_intraday_batch", lambda *_: {})
        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        client = app.test_client()
        url = f"/intraday/batch?codes={code}&date=2026-11-10"

        full = client.get(url + "&full=1").get_json()
        small = client.get(url).get_json()

        curve = full["data"][code]
        assert curve["seed_prices"] == reference.seed_prices == [10.02, 10.03, 10.06, 10.07]
        assert curve["pre_close"] == reference.pre_close == 10.07
        assert curve["trade_date"] == "20261110" and curve["source"] == "qmt_shared"
        assert full["trade_dates"] == small["trade_dates"] == {code: "2026-11-10"}
        assert full["missing_codes"] == small["missing_codes"] == []
        prices = [round(v, 3) for v in bars["fields"]["close"][8:-1]]
        assert curve["prices"] == prices
        assert small["data"][code] == [prices[i * (len(prices) - 1) // 59] for i in range(60)]

    def test_预热先剔除无效收盘再取最近六十点(self) -> None:
        """前日分钟多于 60 条时，单条无效价不能挤掉其他可用分钟。"""
        bars = bars_payload(["20261109", "20261110"], 64)
        bars["fields"]["close"][61] = None

        actual = QmtSharedSource._build_intraday("600000.SH", bars, 9.99, "20261110")

        valid = [round(v, 3) for v in bars["fields"]["close"][:64] if v is not None]
        assert actual and actual["seed_prices"] == valid[-60:]

    def test_前日盘后点不遮挡收盘且全天占位不能作昨收(self) -> None:
        """无同日快照时，核实前一交易日真实收盘，保留开盘前的历史读取约束。"""
        bars = bars_payload(["20261109", "20261110"], 3)
        bars["index"][:3] = ["20261109145900", "20261109150000", "20261109150100"]

        actual = QmtSharedSource._build_intraday("600000.SH", bars, None, "20261110")
        bars["fields"]["volume"][:3] = [0, 0, 0]
        absent = QmtSharedSource._build_intraday("600000.SH", bars, None, "20261110")

        assert actual and actual["pre_close"] == 10.01 and actual["seed_prices"] == [10, 10.01]
        assert absent is None

    def test_历史分时分片且仅取目标日期(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """历史批次限制响应大小，旧日不查实时昨收；缺少目标日的股票不取其他日期。"""
        codes = [f"{600000 + i}.SH" for i in range(21)]
        bars = bars_payload(["20261109", "20261110", "20261111"], 3)
        bars["index"][2] = "20261109150000"
        missing = bars_payload(["20261109", "20261111"], 3)
        source = make_source()
        chunks: list[list[str]] = []

        def batch(chunk: list[str], period: str, count: int, dividend_type: str,
                  timeout: float) -> dict:
            assert period == "1m" and count == 2400 and dividend_type == "none"
            assert 0 < timeout <= source._client.request_timeout
            assert len(chunk) * count <= 24000
            chunks.append(chunk)
            return {code: missing if code == codes[-1] else bars for code in chunk}

        monkeypatch.setattr(source._client, "bars_many", batch)
        monkeypatch.setattr(source._client, "bars", lambda *_: pytest.fail("批量路径不应逐只查询"))
        monkeypatch.setattr(source._client, "query", lambda *_a, **_kw: pytest.fail("不得用最新报价回看"))
        monkeypatch.setattr(market_data_fallback, "intraday_by_date", lambda *_: None)

        actual = source.get_intraday_batch(codes, date="2026-11-10")

        assert len(chunks) == 3 and sum(chunks, []) == codes
        assert set(actual) == set(codes[:-1])
        assert all(data["trade_date"] == "20261110" and data["pre_close"] == 10.02
                   for data in actual.values())

    def test_批次耗尽共享超时后保留已完成部分(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """首批耗时超过共享预算时不再向 QMT 发起新分片。"""
        from types import SimpleNamespace
        from client.services import qmt_shared_source

        source = make_source()
        codes = [f"{600000 + i}.SH" for i in range(11)]
        bars = bars_payload(["20261109", "20261110", "20261111"], 3)
        bars["index"][2] = "20261109150000"
        now = 10.0

        def batch(chunk: list[str], *_: object, timeout: float) -> dict:
            nonlocal now
            assert chunk == codes[:10]
            now += timeout
            return dict.fromkeys(chunk, bars)

        monkeypatch.setattr(source, "_available", lambda: True)
        monkeypatch.setattr(qmt_shared_source, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(source._client, "bars_many", batch)
        monkeypatch.setattr(market_data_fallback, "intraday_by_date", lambda *_: None)

        actual = source.get_intraday_batch(codes, date="2026-11-10")

        assert set(actual) == set(codes[:10])

    def test_intraday_times_and_avg(self) -> None:
        source = make_source(
            bars={"1m": bars_payload(["20260126"], 3)},
            queries={"get_full_tick": {"600000.SH": {
                "lastClose": 9.9, "time": 1769410800000,
            }}},
        )
        data = source.get_intraday("600000.SH")
        assert data["times"] == ["0931", "0932", "0933"]
        assert data["pre_close"] == 9.9
        assert data["trade_date"] == "20260126"
        assert len(data["avg_prices"]) == 3

    def test_history_uses_its_own_previous_close_and_never_substitutes_day(self, monkeypatch) -> None:
        """指定日期用该日的基准价，缺数时不能把后一天画在原日期上。"""
        bars = bars_payload(["20261109", "20261110", "20261111"], 3)
        for i in (2, 5, 8):
            bars["index"][i] = bars["index"][i][:8] + "150000"
        source = make_source(
            bars={"1m": bars},
            queries={"get_full_tick": {"600000.SH": {
                "lastClose": 99, "time": 1794380400000,
            }}},
        )
        monkeypatch.setattr(market_data_fallback, "intraday_by_date", lambda *_: None)

        data = source.get_intraday_by_date("600000.SH", "20261110")
        assert data["trade_date"] == "20261110"
        assert data["pre_close"] == bars["fields"]["close"][2]
        assert source.get_intraday_by_date("600000.SH", "20261108") is None

    def test_placeholder_volume_falls_back(self, monkeypatch):
        """QMT 返回占位分时（量全 0）时不得返回伪造序列，改走库内兜底。"""
        source = make_source(
            bars={"1m": bars_payload(["20260126"], 3, volume=0)},
            queries={"get_full_tick": {"600000.SH": {"lastClose": 9.9}}},
        )
        monkeypatch.setattr(
            market_data_fallback, "intraday", lambda code, use_db_cache: None)
        assert source.get_intraday("600000.SH") is None

    def test_5day_aligns_240_grid(self):
        source = make_source(
            bars={"1m": bars_payload(["20260122", "20260123"], 31)},
            queries={"get_full_tick": {"600000.SH": {"lastClose": 9.9}}},
        )
        data = source.get_5day_intraday("600000.SH")
        assert len(data["days"]) == 2
        assert len(data["days"][0]["prices"]) == 240
        assert data["days"][0]["prices"][0] is not None

    def test_分时按当前时刻截取五日图并保留有量一字板(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """早盘已闭合两根分钟线，应保留当天有效价格并排除未闭合的第三根。"""
        freeze_account_time(monkeypatch, datetime(2026, 11, 10, 9, 32, 5, tzinfo=BEIJING))
        bars = bars_payload(["20261109", "20261110"], 3)
        bars["index"][:3] = ["20261109145800", "20261109145900", "20261109150000"]
        for field, value in (("open", 10), ("close", 10), ("high", 10), ("low", 10), ("amount", 100000)):
            bars["fields"][field][:3] = [value] * 3
        tick = {"lastClose": 99, "time": int(datetime(2026, 11, 9, 15, tzinfo=BEIJING).timestamp() * 1000)}
        source = make_source(bars={"1m": bars}, queries={"get_full_tick": {"600000.SH": tick}})

        single = source.get_intraday("600000.SH")
        five = source.get_5day_intraday("600000.SH")

        assert single and single["times"] == ["0931", "0932"] and single["pre_close"] == 10
        assert five and [row["date"] for row in five["days"]] == ["1109", "1110"]
        assert five["days"][0]["prices"][-3:] == [10.0] * 3
        assert five["days"][1]["prices"][:3] == [10.0, 10.01, None]
        assert five["pre_close"] == 10 and five["last_minute_at"] == "2026-11-10T09:32:00+08:00"

    def test_五日图不把最早一根或错日快照冒充昨收(self) -> None:
        """缺少前一个交易日的 15:00 时保留空值，同日快照才可给出昨收。"""
        bars = bars_payload(["20261110"], 31)
        old = int(datetime(2026, 11, 9, 15, tzinfo=BEIJING).timestamp() * 1000)
        tick = {"lastClose": 9.95, "time": old}
        source = make_source(bars={"1m": bars}, queries={"get_full_tick": {"600000.SH": tick}})

        mismatched = source.get_5day_intraday("600000.SH")
        tick["time"] = 0
        unverified = source.get_5day_intraday("600000.SH")
        tick["time"] = old + 86400000
        verified = source.get_5day_intraday("600000.SH")

        assert mismatched and unverified and mismatched["pre_close"] is unverified["pre_close"] is None
        assert verified and verified["pre_close"] == 9.95

    def test_五日图剔除全零成交量和冲突点(self) -> None:
        """停牌占位整日不绘制，冲突分钟不选最后一条覆盖。"""
        bars = bars_payload(["20261109", "20261110"], 31)
        bars["fields"]["volume"][:31] = [0] * 31
        bars["index"][32] = bars["index"][31]
        source = make_source(bars={"1m": bars})

        result = source.get_5day_intraday("600000.SH")

        assert result and len(result["days"]) == 1 and result["days"][0]["date"] == "1110"
        assert result["days"][0]["prices"][:3] == [None, None, 10.02]

    def test_指数单日及五日分时不把成分金额除以股数当点位(self) -> None:
        """分时保留原始交易日和点位，指数无股票均价。"""
        bars = bars_payload(["20261109", "20261110"], 31)
        bars["index"][30] = "20261109150000"  # 上一交易日的收盘点提供昨收。
        source = make_source(bars={"1m": bars})

        daily = source.get_intraday("000300.SH")
        five = source.get_5day_intraday("000300.SH")

        assert daily and daily["avg_prices"] == [None] * len(daily["prices"])
        assert five and len(five["days"]) == 2
        assert all(row["avg_prices"] == [None] * 240 for row in five["days"])


class TestFloatVolumeCache:
    def test_second_call_uses_cache(self, monkeypatch, tmp_path):
        path = tmp_path / "float_shares.json"
        calls = []

        def detail(args):
            calls.append(args[0])
            return {code: 1000 for code in args[0]}

        source = make_source(queries={"get_float_volumes": detail})
        monkeypatch.setattr(QmtSharedSource, "_float_cache_path",
                            lambda self: path)
        assert source.get_float_volumes(["600000.SH", "920002.BJ"]) == {"600000.SH": 1000, "920002.BJ": 1000}
        assert source.get_float_volumes(["600000.SH", "920002.BJ"]) == {"600000.SH": 1000, "920002.BJ": 1000}
        assert calls == [["600000.SH", "920002.BJ"]], "第一轮应批量请求，第二轮应命中缓存"


class TestNamesAndLists:
    def test_kline_roster_includes_beijing_and_rejects_partial_inventory(self) -> None:
        sectors = {"沪深A股": ["600000.SH"], "沪深ETF": ["510300.SH"],
                   "京市A股": ["920002.BJ"]}
        source = make_source(queries={"get_stock_list_in_sector": lambda args: sectors.get(args[0])})
        assert set(source.get_kline_stock_codes()) == {"600000.SH", "510300.SH", "920002.BJ"}
        sectors.pop("京市A股")
        with pytest.raises(ConnectionError, match="京市A股"):
            source.get_kline_stock_codes()

    def test_stock_name_cached(self):
        source = make_source(queries={"get_stock_name": "浦发银行"})
        assert source.get_stock_name("600000.SH") == "浦发银行"
        assert source._name_cache["600000.SH"] == "浦发银行"

    def test_stock_names_are_chunked_below_shared_memory_limit(self):
        codes = [f"{i:06d}.SZ" for i in range(900)]
        names = {code: f"股票{i}" for i, code in enumerate(codes)}
        source = make_source(queries={"names": names})
        result = source.get_stock_names(codes)
        assert [len(chunk) for chunk in source._client.name_calls] == [400, 400, 100]
        assert len(result) == 900

    def test_all_stock_codes(self):
        source = make_source(queries={"get_stock_list_in_sector": ["600000.SH"]})
        assert source.get_all_stock_codes() == ["600000.SH"]

    def test_unknown_sector_empty(self):
        source = make_source(queries={"get_stock_list_in_sector": None})
        assert source.get_index_stocks("不存在") == []


class TestAccountAndPositions:
    def test_account_id_masked_in_asset_and_ai_tool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """对外资产和工具结果脱敏，内部 QMT 查询保留原始标识。"""
        from client.tools import trade_tools

        source = make_source(account={"account": {"cash": 100}})
        monkeypatch.setattr(trade_tools, "_get_source", lambda: source)

        info = source.get_account_info()
        result = trade_tools.get_portfolio("asset")

        assert info and info["account_id"] == "TES*******NT"
        assert result["data"]["asset"]["account_id"] == info["account_id"]
        assert source._account_id == source._client.account_id == "TEST_ACCOUNT"
        assert "TEST_ACCOUNT" not in str(result)

    @pytest.mark.parametrize("record", [
        {"positions": [], "count": 0, "complete": False},
        {"positions": [], "count": 1, "complete": True},
        {"positions": [], "count": False, "complete": True},
        {"positions": [], "count": 0, "complete": 1},
        {"positions": [], "count": 0, "complete": True, "account_verified": False},
        {"positions": [{"code": " ", "volume": 10}], "count": 1, "complete": True},
        {"positions": [{"code": "600000.SH", "volume": 0.5}], "count": 1, "complete": True},
        {"positions": [{"code": "600000.SH", "volume": True}], "count": 1, "complete": True},
        {"positions": [None], "count": 1, "complete": True},
    ])
    def test_inconsistent_positions_are_unavailable(
        self, record: dict, account_clock: None,
    ) -> None:
        """完整性或行内容异常时，账户摘要与监控均不得将持仓解释为零。"""
        source = make_source(positions={"account_verified": True, **record},
                             account={"account": {"cash": 100}})

        volumes = source.get_position_volumes()
        summary = source.get_portfolio_summary()

        assert volumes is None
        assert source.get_positions() is None
        assert summary["positions_ok"] is False and summary["positions_verified"] is False

    @pytest.mark.parametrize("meta", [
        {}, {"count": 1, "complete": True}, {"account_verified": True, "complete": True},
        {"count": 1, "account_verified": True},
    ])
    def test_legacy_positions_display_but_cannot_cancel(
        self, meta: dict, account_clock: None,
    ) -> None:
        """过渡期旧帧可展示数量，核实字段缺失时禁止流转计划。"""
        from client.services import trade_plan

        source = make_source(positions={**meta, "positions": [
            {"code": "600000.SH", "name": "浦发银行", "volume": 100},
        ]}, account={"account": {"total_asset": 1000}})

        summary = source.get_portfolio_summary()
        result = trade_plan.reconcile_plan_status(summary, query_fn=lambda *_: pytest.fail("不可查计划"))

        assert source.get_position_volumes() is None
        assert summary["positions_ok"] is True and summary["positions_verified"] is False
        assert summary["holding_count"] == 1 and summary["positions"][0]["volume"] == 100
        assert result["skipped"] is True and result["cancelled_count"] == 0

    @pytest.mark.parametrize(("rows", "expected"), [
        ([], {}),
        ([{"code": "600000.sh", "volume": 100}, {"code": "600000.SH", "volume": 200}], {"600000.SH": 300}),
    ])
    def test_verified_positions_include_true_empty(
        self, rows: list[dict], expected: dict[str, int], account_clock: None,
    ) -> None:
        """真实空仓、分项的同一证券数量都能供盘中和盘后核对。"""
        source = make_source(positions={"positions": rows, "count": len(rows),
                                       "complete": True, "account_verified": True},
                             account={"account": {"total_asset": 1000}})

        volumes = source.get_position_volumes()
        summary = source.get_portfolio_summary()

        assert volumes == expected and summary["positions_verified"] is True

    def test_positions_merge_last_price(self):
        source = make_source(
            positions={
                "positions": [
                    {"code": "600000.SH", "name": "浦发银行", "volume": 100,
                     "can_use": 100, "cost": 10.0, "market_value": 1050.0,
                     "pnl": 50.0},
                ]
            },
            queries={"get_full_tick": {
                "600000.SH": {"lastPrice": 10.5, "lastClose": 10.0, "time": int(time.time() * 1000)}}},
        )
        positions = source.get_positions()
        assert positions[0]["stock_code"] == "600000.SH"
        assert positions[0]["last_price"] == 10.5
        assert positions[0]["profit"] == 50.0

    def test_positions_fill_missing_names_from_names_channel(self):
        source = make_source(
            positions={"positions": [
                {"code": "600000.SH", "name": "", "volume": 100,
                 "can_use": 100, "cost": 10.0, "market_value": 1050.0,
                 "pnl": 50.0},
            ]},
            queries={
                "get_full_tick": {"600000.SH": {"lastPrice": 10.5, "lastClose": 10.0}},
                "names": {"600000.SH": "浦发银行"},
            },
        )
        positions = source.get_positions()
        assert positions[0]["stock_name"] == "浦发银行"
    def test_positions_failure_returns_none(self):
        source = make_source(positions={"error": "获取持仓失败"})
        assert source.get_positions() is None

    @pytest.mark.parametrize(("record", "expected"), [
        ({"error": None, "count": 0}, None),
        ({"error": None, "positions": None}, None),
        ({"error": None, "positions": {}}, None),
        ({"error": None, "positions": []}, []),
    ])
    def test_positions_requires_explicit_list(self, record: dict, expected: list[dict] | None) -> None:
        """只有数据源明确返回空数组才能判定为空仓。"""
        source = make_source(positions=record)
        assert source.get_positions() == expected

    def test_account_mapping(self):
        source = make_source(account={
            "account": {
                "total_asset": 100000.0, "cash": 20000.0,
                "market_value": 80000.0, "frozen": 0.0,
                "raw": {"m_dPositionProfit": 120.0, "m_dCloseProfit": 30.0},
            }
        })
        info = source.get_account_info()
        assert info["total_asset"] == 100000.0
        assert info["total_profit_account"] == 150.0

    def test_portfolio_summary(self, account_clock: None):
        now_ms = int(time.time() * 1000)
        source = make_source(
            account={
                "account": {
                    "total_asset": 100000.0, "cash": 20000.0,
                    "market_value": 80000.0, "frozen": 0.0,
                    "raw": {"m_dPositionProfit": 120.0, "m_dCloseProfit": 30.0},
                }
            },
            positions={
                "positions": [
                    {"code": "600000.SH", "name": "浦发银行", "volume": 100,
                     "can_use": 100, "cost": 10.0, "market_value": 1050.0,
                     "pnl": 50.0},
                ]
            },
            queries={"get_full_tick": {
                "600000.SH": {"lastPrice": 10.5, "lastClose": 10.0, "time": now_ms}}},
        )
        summary = source.get_portfolio_summary()
        assert summary["holding_count"] == 1
        assert summary["positions_ok"] is True
        assert summary["positions"][0]["today_profit"] == 50.0
        assert summary["total_asset"] == 100000.0


def test_daily_pnl_retains_sold_out_stock_and_reconciles_total(
    monkeypatch: pytest.MonkeyPatch, account_clock: None,
) -> None:
    """清仓行使用真实成交价与昨收，当前持仓仍只包含非零证券。"""
    source = make_source(
        account={"account": {"total_asset": 74563.33, "market_value": 27700.40, "cash": 46862.93}},
        positions={"positions": [
            {"code": "603178.SH", "name": "圣龙股份", "volume": 700, "can_use": 700,
             "market_value": 10178, "position_profit": -2063.8099999999995,
             "position_profit_rate": -0.16858699816448708},
            {"code": "510910.SH", "name": "上证指数ETF南方", "volume": 19600,
             "can_use": 19600, "market_value": 17522.40, "position_profit": 0.0,
             "position_profit_rate": 0.0},
            {"code": "603533.SH", "name": "掌阅科技", "volume": 0,
             "position_profit": -1135.46, "position_profit_rate": -1.0},
        ]},
        queries={"get_full_tick": {
            "603533.SH": {"lastPrice": 26.10, "lastClose": 28.20, "time": int(time.time() * 1000)},
            "603178.SH": {"lastPrice": 14.54, "lastClose": 15.10, "time": int(time.time() * 1000)},
            "510910.SH": {"lastPrice": .894, "lastClose": .898, "time": int(time.time() * 1000)},
        }},
    )
    deal = {"stock_code": "603533.SH", "stock_name": "掌阅科技", "side": "卖出", "price": 26.20}
    fills = [
        {**deal, "volume": 250, "time": "13:56:57", "sell_net_amount": 6545.3495},
        {**deal, "volume": 150, "time": "13:55:00", "sell_net_amount": 3927.2097},
    ]
    monkeypatch.setattr(source._client, "trade_activity", lambda kind, day: {
        "type": kind, "trade_date": day, "ts": time.time(), "rows": fills,
    })

    summary = source.get_portfolio_summary()

    assert summary["holding_count"] == 2
    assert {p["stock_code"] for p in summary["positions"]} == {"603178.SH", "510910.SH"}
    assert all("today_deals" not in p for p in summary["positions"])
    rows = {p["stock_code"]: p for p in summary["holding_rows"]}
    closed = rows["603533.SH"]
    assert closed["is_closed"] and closed["avg_price"] is None and closed["profit"] is None
    assert closed["today_profit"] == -800 and closed["today_profit_ratio"] == -7.092
    assert closed["cumulative_profit"] == -1135.46
    assert closed["cumulative_profit_ratio"] == -9.782
    assert rows["603178.SH"]["cumulative_profit"] == -2063.81
    assert rows["603178.SH"]["cumulative_profit_ratio"] == -16.859
    assert rows["510910.SH"]["cumulative_profit"] == 0
    assert rows["510910.SH"]["cumulative_profit_ratio"] == 0
    assert closed["today_deals"] == fills and closed["position_ratio"] == 0
    assert rows["603178.SH"]["position_ratio"] == 13.7
    assert summary["today_profit"] == -1270.40 and summary["today_profit_ratio"] == -1.68

    fills[1]["sell_net_amount"] = None
    incomplete = source.get_portfolio_summary()["holding_rows"][-1]
    assert incomplete["cumulative_profit"] == -1135.46
    assert incomplete["cumulative_profit_ratio"] is None

    source._client._positions = {"positions": []}
    empty = source.get_portfolio_summary()
    assert empty["holding_count"] == 0 and empty["today_profit"] == -800
    assert [row["stock_code"] for row in empty["holding_rows"]] == ["603533.SH"]
    assert empty["holding_rows"][0]["cumulative_profit"] is None
    assert empty["holding_rows"][0]["cumulative_profit_ratio"] is None


def test_daily_pnl_handles_buys_partial_sales_and_unavailable_deals(
    monkeypatch: pytest.MonkeyPatch, account_clock: None,
) -> None:
    """日内买卖合并计算，成交不可用时保留持仓并标明盈亏未知。"""
    code = "600000.SH"
    source = make_source(
        account={"account": {"total_asset": 2000.0}},
        positions={"positions": [
            {"code": code, "name": "浦发银行", "volume": 110, "can_use": 0, "market_value": 1375},
        ]},
        queries={"get_full_tick": {code: {
            "lastPrice": 12.5, "lastClose": 10, "time": int(time.time() * 1000),
        }}},
    )
    deals = [
        {"stock_code": code, "side": side, "volume": quantity, "price": price}
        for side, quantity, price in (("买入", 20, 12), ("卖出", 5, 13), ("卖出", 5, 12.8))
    ]
    monkeypatch.setattr(source._client, "trade_activity", lambda kind, day: {
        "type": kind, "trade_date": day, "ts": time.time(), "rows": deals,
    })
    summary = source.get_portfolio_summary()
    assert summary["today_profit"] == 264
    assert summary["holding_rows"][0]["can_use_volume"] == 0
    assert summary["holding_rows"][0]["today_deals"] == deals

    source._client._queries["get_full_tick"][code]["time"] -= 86400000
    stale = source.get_portfolio_summary()
    assert stale["today_profit"] is None and stale["holding_rows"][0]["today_profit"] is None

    monkeypatch.setattr(source._client, "trade_activity", lambda _kind, _day: None)
    unavailable = source.get_portfolio_summary()
    assert unavailable["positions_ok"] and unavailable["holding_count"] == 1
    assert unavailable["today_profit"] is None and unavailable["today_profit_reason"]


def test_settled_close_survives_qmt_position_and_deal_cleanup(
    monkeypatch: pytest.MonkeyPatch, account_clock: None,
) -> None:
    """已交割的整轮买卖在 QMT 清理后仍可验算。"""
    from client.services import broker_settlement

    day = datetime.now(BEIJING).date()
    trades = [
        broker_settlement.SettlementTrade(
            (day - timedelta(days=1)).isoformat(), "603533.SH", "掌阅科技", "买入", 400,
            Decimal("11600"), Decimal("5.12"), Decimal("5"), Decimal("0"), Decimal("0.12"), None,
        ),
        broker_settlement.SettlementTrade(
            day.isoformat(), "603533.SH", "掌阅科技", "卖出", 400,
            Decimal("10480"), Decimal("10.34"), Decimal("5"), Decimal("5.24"), Decimal("0.10"), None,
        ),
    ]
    monkeypatch.setattr(broker_settlement, "load_trades", lambda account, through: {"603533.SH": trades})
    source = make_source(
        positions={"positions": []}, account={"account": {"total_asset": 74563.33}},
        queries={"get_full_tick": {
            "603533.SH": {"lastPrice": 26.10, "lastClose": 28.20, "time": int(time.time() * 1000)},
        }},
    )

    summary = source.get_portfolio_summary(include_settlement=True)

    assert summary["holding_count"] == 0 and summary["positions"] == []
    row = summary["holding_rows"][0]
    assert row["is_closed"] and row["stock_code"] == "603533.SH" and row["volume"] == 0
    assert (row["today_net_profit"], row["today_net_profit_ratio"]) == (-810.34, -7.184)
    assert (row["cumulative_net_profit"], row["cumulative_net_profit_ratio"]) == (-1135.46, -9.784)
    assert row["today_settlement_fees"] == {"commission": 5.0, "stamp_tax": 5.24, "transfer_fee": 0.1, "total": 10.34}
    assert summary["today_net_profit"] == -810.34


def test_settlement_replay_keeps_the_complete_day() -> None:
    """重复保存幂等，少一笔的记录被拒绝且不会破坏留存结果。"""
    from client.services.broker_settlement import SettlementTrade, load_trades, save_trades
    from client.services.db_pool import execute_write

    day = datetime.now(BEIJING).date()
    account = f"test-settlement-{uuid4().hex}"
    trades = [
        SettlementTrade(day.isoformat(), "600000.SH", "", "卖出", volume,
                        Decimal(gross), Decimal(fees), None, None, None, None)
        for volume, gross, fees in ((100, "1050.00", "5.53"), (200, "2180.00", "6.11"))
    ]
    try:
        save_trades(account, trades)
        save_trades(account, trades)
        with pytest.raises(ValueError, match="缺少已留存的成交"):
            save_trades(account, trades[:1])
        assert load_trades(account, day.isoformat()) == {"600000.SH": trades}
        assert load_trades(f"{account}-other", day.isoformat()) == {}
    finally:
        execute_write("DELETE FROM broker_settlement_day WHERE account_id=%s", (account,))


class TestMarketTicks:
    def test_batches_and_caches(self):
        calls = []

        def fetch(args):
            chunk = args[0]
            calls.append(list(chunk))
            return {code: {"lastPrice": 1.0, "lastClose": 1.0} for code in chunk}

        source = make_source(queries={"get_full_tick": fetch})
        codes = ["%06d.SZ" % i for i in range(1600)]
        data = source.get_market_ticks(codes)
        assert len(data) == 1600
        assert len(calls) == 2  # 800 + 800
        # 10 秒内重复请求命中缓存，不再发请求
        source.get_market_ticks(codes)
        assert len(calls) == 2

    def test_unavailable_returns_empty(self):
        source = make_source(health_ok=False)
        assert source.get_market_ticks(["600000.SH"]) == {}


class TestTradingBoundary:
    def test_trading_not_supported(self):
        source = make_source()
        assert source.place_order("600000.SH", "buy", 100) is None
        assert source.cancel_order("1") is False


class TestSearch:
    def test_search_by_code(self):
        source = make_source(queries={"get_stock_name": "浦发银行"})
        assert source.search_stocks("600000") == [
            {"code": "600000.SH", "name": "浦发银行"}]

    def test_search_by_name_uses_index(self):
        source = make_source()
        source._search_index_cache = [{"code": "600000.SH", "name": "浦发银行"}]
        source._search_index_ts = time.time()
        assert source.search_stocks("浦发") == [
            {"code": "600000.SH", "name": "浦发银行"}]

    def test_empty_query(self):
        assert make_source().search_stocks("  ") == []

    def test_empty_rebuild_does_not_cache(self, monkeypatch, tmp_path):
        path = tmp_path / "search_index.json"
        source = make_source()
        source.get_all_stock_codes = lambda: []
        source.get_stock_names = lambda codes: {}
        source._search_index_cache = None
        monkeypatch.setattr(QmtSharedSource, "_search_index_path",
                            lambda self: path)
        source._trigger_rebuild()
        for _ in range(50):
            if not source._build_lock.locked():
                break
            time.sleep(0.01)
        assert source._search_index_cache is None
        assert not path.exists()


class TestFinancial:
    """财务经共享内存读取真实报告期，再交既有存储。"""

    @pytest.fixture(autouse=True)
    def isolate_checkpoint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from client.services import db_pool

        monkeypatch.setattr(QmtSharedSource, "_progress_path",
                            staticmethod(lambda: tmp_path / "financial_progress.json"))
        monkeypatch.setattr(db_pool, "execute_query", lambda *a, **k: [])

    def test_collect_financial_saves(self, monkeypatch) -> None:
        from client.services import financial_storage

        calls = []
        monkeypatch.setattr(
            financial_storage, "save_financial_records",
            lambda code, records, data_source: calls.append(
                (code, records, data_source)) or len(records))

        def fetch(args: list) -> dict:
            assert args[0] == financial_storage.CTX_FIELDS
            assert args[1] == ["600000.SH"]
            assert args[4] == "report_time"
            return {
                "600000.SH": {
                    "ASHAREINCOME.revenue": {
                        "1782748800000": 100.0,
                        "1790697600000": 100.0,
                    },
                    "ASHAREINCOME.net_profit_incl_min_int_inc": {
                        "1790697600000": 10.0,
                    },
                },
            }

        source = make_source(queries={"get_raw_financial_data": fetch})
        assert source.collect_financial("600000.SH") == 2
        code, records, data_source = calls[0]
        assert (code, data_source) == ("600000.SH", "qmt_shared")
        assert [(r["report_date"], r["report_type"]) for r in records] == [
            ("2026-06-30", "Q2"), ("2026-09-30", "Q3")]
        assert records[0].get("net_profit") is None
        assert records[1]["net_profit"] == 10.0

    def test_collect_financial_empty_returns_zero(self, monkeypatch):
        from client.services import financial_storage

        called = []
        monkeypatch.setattr(financial_storage, "save_financial_records",
                            lambda *a, **k: called.append(a) or 0)
        source = make_source(queries={"get_raw_financial_data": {}})
        assert source.collect_financial("600000.SH") == 0
        assert called == []

    def test_same_quarter_financial_write_reports_period_separately(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from client.services import db_pool, financial_storage

        monkeypatch.setattr(db_pool, "execute_query", lambda sql: [{"d": "2026-09-30"}])
        monkeypatch.setattr(financial_storage, "save_financial_records_many",
                            lambda items, data_source: {"collected": len(items), "failed": 0})
        source = make_source(queries={"get_raw_financial_data": {
            "920002.BJ": {"ASHAREINCOME.revenue": {"1790697600000": 1.0}},
        }})
        result = source.collect_all_financial(["920002.BJ"])
        assert result["collected"] == 1
        assert result["latest_report_date"] == "2026-09-30"
        assert result["report_period_advanced"] is False
        assert "no_new_report" not in result

    def test_collect_financial_unavailable_returns_zero(self):
        source = make_source(health_ok=False)
        assert source.collect_financial("600000.SH") == 0

    def test_collect_all_skips_funds(self, monkeypatch):
        from client.services import financial_storage, db_pool

        monkeypatch.setattr(db_pool, "execute_query", lambda *a, **k: [])
        saved = []
        monkeypatch.setattr(
            financial_storage, "save_financial_records_many",
            lambda items, data_source: saved.extend(items) or
            {"collected": len(items), "failed": 0})

        requested = []

        def fetch(args):
            requested.append(args[1])
            return {"600000.SH": {"ASHAREINCOME.revenue": {"1790697600000": 1.0}}}

        source = make_source(queries={"get_raw_financial_data": fetch})
        result = source.collect_all_financial(["600000.SH", "510300.SH"])
        assert result["collected"] == 1
        assert requested == [["600000.SH"]]
        assert [code for code, _ in saved] == ["600000.SH"]

    def test_collect_all_unavailable(self):
        source = make_source(health_ok=False)
        result = source.collect_all_financial(["600000.SH"])
        assert result["collected"] == 0
        assert result["failed"] == 0
        assert result["cancelled"] is True
        assert "未就绪" in result["reason"]

    def test_collect_all_requires_both_a_share_sectors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services import financial_storage

        sectors = {"沪深A股": ["600000.SH"], "京市A股": ["920000.BJ"]}
        requests: list[list[str]] = []

        def fetch(args: list) -> dict:
            requests.append(args[1])
            return {code: {"ASHAREINCOME.revenue": {"1790697600000": 1.0}} for code in args[1]}

        monkeypatch.setattr(financial_storage, "save_financial_records_many",
                            lambda items, data_source: {"collected": len(items), "failed": 0})
        source = make_source(queries={
            "get_stock_list_in_sector": lambda args: sectors[args[0]],
            "get_raw_financial_data": fetch,
        })
        complete = source.collect_all_financial()
        sectors["京市A股"] = []
        incomplete = source.collect_all_financial()

        assert requests == [["600000.SH", "920000.BJ"]]
        assert complete["collected"] == 2
        assert incomplete["cancelled"] is True
        assert "京市A股" in incomplete["reason"]

    def test_query_failure_counted_as_failed_not_skipped(self, monkeypatch):
        """通道查询失败（None）不得静默算作「无财报」"""
        from client.services import db_pool, financial_storage

        monkeypatch.setattr(db_pool, "execute_query", lambda *a, **k: [])
        monkeypatch.setattr(
            financial_storage, "save_financial_records_many",
            lambda items, data_source: {"collected": 0, "failed": 0})

        source = make_source(queries={"get_raw_financial_data": None})
        result = source.collect_all_financial(["600000.SH", "000001.SZ"])
        assert result["collected"] == 0
        assert result["failed"] == 2

    def test_resume_skips_done_codes(self, tmp_path: Path) -> None:
        """同日重跑时跳过断点文件记录的已完成代码，完成后删除进度文件。"""
        import json
        from datetime import datetime

        progress = tmp_path / "financial_progress.json"
        today = datetime.now().strftime("%Y%m%d")
        progress.write_text(json.dumps({"version": 2, "date": today, "done": ["600000.SH"]}),
                            encoding="utf-8")

        requested = []

        def fetch(args: list) -> dict:
            requested.append(args[1][0])
            return {args[1][0]: {}}

        source = make_source(queries={"get_raw_financial_data": fetch})
        snapshots: list[dict] = []
        result = source.collect_all_financial(["600000.SH", "000001.SZ"], progress_update=snapshots.append)
        assert requested == ["000001.SZ"]
        assert result["collected"] == 0
        assert result["skipped"] == 1
        assert any(step["current"] == "第 1 / 1 批（1 只）" and step["done"] == 1 for step in snapshots)
        assert (snapshots[-1]["done"], snapshots[-1]["total"]) == (2, 2)
        assert snapshots[-1]["metrics"]["无可用财报"] == (1, "只")
        assert not progress.exists(), "正常完成后应清理断点文件"

    def test_batch_resume_only_retries_uncommitted_or_missing_codes(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from client.services import financial_storage

        codes = ["600000.SH", "600001.SH", "000001.SZ", "000002.SZ"]
        revenue = {"ASHAREINCOME.revenue": {"1790697600000": 1.0}}
        requested: list[list[str]] = []
        writes: list[list[str]] = []

        def fetch(args: list) -> dict:
            batch = args[1]
            requested.append(batch)
            if batch == codes[:2]:
                return {codes[0]: revenue, codes[1]: {}}
            if len(requested) == 2:
                return {codes[2]: revenue}
            return {code: revenue for code in batch}

        def save(items: list, data_source: str) -> dict[str, int]:
            writes.append([code for code, _ in items])
            if len(writes) == 2:
                raise RuntimeError("该批事务失败")
            return {"collected": len(items), "failed": 0}

        monkeypatch.setattr(financial_storage, "save_financial_records_many", save)
        source = make_source(queries={"get_raw_financial_data": fetch})
        monkeypatch.setattr(source, "_FIN_BATCH_SIZE", 2)

        first = source.collect_all_financial(codes)
        second = source.collect_all_financial(codes)

        assert (first["collected"], first["skipped"], first["failed"]) == (1, 1, 2)
        assert (second["collected"], second["skipped"], second["failed"]) == (2, 0, 0)
        assert requested == [codes[:2], codes[2:], codes[2:]]
        assert writes == [[codes[0]], [codes[2]], codes[2:]]
        assert not source._progress_path().exists()

    def test_consecutive_batch_failures_abort(self, monkeypatch):
        """连续 3 批无响应 → 中止并记 failed（不把故障算成“无财报”）"""
        from client.services import db_pool, financial_storage

        monkeypatch.setattr(db_pool, "execute_query", lambda *a, **k: [])
        monkeypatch.setattr(
            financial_storage, "save_financial_records_many",
            lambda items, data_source: {"collected": 0, "failed": 0})

        source = make_source(queries={"get_raw_financial_data": None})
        codes = ["%06d.SZ" % i for i in range(151)]   # 50/50/50/1 四批
        result = source.collect_all_financial(codes)
        assert result["cancelled"] is True
        assert result["failed"] == 150
        assert "连续" in result["reason"]


class TestFallback:
    """通道不可用或取数为空时，必须回落库内真实数据（不伪造）。"""

    def test_kline_falls_back(self, monkeypatch):
        source = make_source(health_ok=False)
        monkeypatch.setattr(
            market_data_fallback, "kline",
            lambda code, period, count, dividend_type, *, tdx_only: {
                "dates": ["20260101"], "close": [1.0], "source": "mysql"})
        data = source.get_kline("600000.SH")
        assert data["source"] == "mysql"

    def test_intraday_falls_back(self, monkeypatch):
        source = make_source(health_ok=False)
        monkeypatch.setattr(
            market_data_fallback, "intraday",
            lambda code, use_db_cache: {"times": ["0931"], "prices": [1.0]})
        data = source.get_intraday("600000.SH")
        assert data["times"] == ["0931"]

    def test_all_stock_codes_falls_back(self, monkeypatch):
        source = make_source(health_ok=False)
        monkeypatch.setattr(
            market_data_fallback, "stock_codes", lambda: ["600000.SH"])
        assert source.get_all_stock_codes() == ["600000.SH"]

    def test_batch_falls_back(self, monkeypatch):
        source = make_source(health_ok=False)
        monkeypatch.setattr(
            market_data_fallback, "intraday_batch",
            lambda codes, use_db_cache, date: {codes[0]: {"prices": [1.0]}})
        data = source.get_intraday_batch(["600000.SH"])
        assert data["600000.SH"]["prices"] == [1.0]

    def test_positions_unavailable_returns_none(self):
        source = make_source(health_ok=False)
        assert source.get_positions() is None

    def test_batch_accepts_collector_kwargs(self, monkeypatch: pytest.MonkeyPatch):
        """kline_collector 会传 repair_placeholder 等参数，签名必须兼容。"""
        source = make_source(bars={
            "1d": bars_payload(["20260105"], 1, daily=True)})
        monkeypatch.setattr(market_data_fallback, "kline", lambda *a, **k: {"source": "mysql"})
        data = source.get_batch_kline(
            ["600000.SH"], "1d", 1, "front",
            repair_placeholder=True, progress_cb=lambda m: None,
            repair_budget=[300])
        assert "600000.SH" in data

    def test_batch_uses_channel_when_available(self):
        source = make_source(
            bars={"1m": bars_payload(["20260126"], 3)},
            queries={"get_full_tick": {"600000.SH": {"lastClose": 9.9, "time": 1769410800000}}},
        )
        data = source.get_intraday_batch(["600000.SH"])
        assert "600000.SH" in data
        assert len(data["600000.SH"]["prices"]) == 3
