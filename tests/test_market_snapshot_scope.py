"""全市场统计按源端证券名录、报价日期和成交额证据核验。"""
from datetime import date, datetime
from typing import Any

import pytest
from flask import Flask

from client.app import market_api
from client.services import market_aggregate as agg, market_cache
from client.services.market_service import MarketService
from client.services.qmt_fallback import kline_from_mysql
from client.services.qmt_shared_source import QmtSharedSource
from client.services.trading_calendar import VerifiedTradingDays


DAYS = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]


def test_tdx_index_daily_preserves_amount_and_nulls(monkeypatch: pytest.MonkeyPatch) -> None:
    """成交量和成交额独立返回，空值不能改为零。"""
    from unittest.mock import MagicMock

    db = MagicMock()
    cur = db.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [(date(2026, 12, 18), 10, 11, 9, 10, 3, 500),
                                 (date(2026, 12, 17), 10, 11, 9, 10, 2, None)]
    monkeypatch.setattr("client.services.db_pool.get_conn", lambda: db)
    result = kline_from_mysql("000001.SH", "1d", 2, tdx_only=True)
    assert "amount" in cur.execute.call_args.args[0]
    assert result and result["amount"] == [None, 500.0] and result["volume"] == [2, 3]


def test_zero_denominator_is_not_a_limit_ratio(source: QmtSharedSource) -> None:
    data = source.get_limit_up_down_stats()
    assert data and data["ratio"] is None and data["sample_count"] == 2


def _tick(day: str, price: float, amount: float | None = 100.0) -> dict[str, Any]:
    """时间为源端毫秒，生成时间不参与计算。"""
    return {"lastPrice": price, "lastClose": 10, "amount": amount,
            "time": int(datetime.fromisoformat(day + "T15:00:00+08:00").timestamp() * 1000)}


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> QmtSharedSource:
    """隔离源端名录与日历，禁止测试写入情绪历史。"""
    src = QmtSharedSource.__new__(QmtSharedSource)
    catalogs = {"沪深A股": ["600001.SH", "600002.SH", "600003.SH"],
                "沪深ETF": ["588000.SH", "551000.SH", "570001.SH"]}
    ticks = {
        "600001.SH": _tick(DAYS[-1], 10.3), "600002.SH": _tick(DAYS[-1], 9.8),
        "600003.SH": _tick(DAYS[-2], 9.5), "588000.SH": _tick(DAYS[-1], 9.6),
        "551000.SH": _tick(DAYS[-1], 9.7), "570001.SH": _tick(DAYS[-1], 9.9),
    }
    monkeypatch.setattr(src, "check_connection", lambda: True)
    monkeypatch.setattr(src, "get_all_stock_codes", lambda: list(ticks))
    monkeypatch.setattr(src, "get_index_stocks", lambda sector: catalogs[sector])
    monkeypatch.setattr(src, "get_market_ticks", lambda codes: {c: ticks[c] for c in codes if c in ticks})
    monkeypatch.setattr(src, "get_kline", lambda *a, **kw: {"dates": DAYS, "amount": [100] * 5 + [120]})
    calendar = VerifiedTradingDays("测试交易日历", tuple(map(date.fromisoformat, DAYS)))
    monkeypatch.setattr("client.services.trading_calendar.TradingCalendar.verified_days", lambda _: calendar)
    monkeypatch.setattr(MarketService, "_last_sentiment_score", lambda self, before: None)
    monkeypatch.setattr(MarketService, "_record_sentiment_snapshot", lambda *a: None)
    return src


def test_calendar_rejects_non_trading_quotes_across_all_snapshots(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch) -> None:
    """休市日即使时间更新也不能取代最近的真实交易日。"""
    ticks = {"600001.SH": _tick(DAYS[-1], 10.3), "600002.SH": _tick("2026-12-20", 10.6)}
    monkeypatch.setattr(source, "get_market_ticks", lambda codes: ticks)
    day, dated = agg.latest_dated_ticks(ticks)
    assert str(day) == DAYS[-1] and list(dated) == ["600001.SH"]
    overview = source.get_market_overview()
    limit = source.get_limit_up_down_stats()
    sentiment = source.get_market_sentiment()
    assert overview and overview["dated"]["as_of"] == DAYS[-1]
    assert limit and limit["trade_date"] == DAYS[-1] and limit["sample_count"] == 1
    assert sentiment and sentiment["trade_date"] == DAYS[-1] and sentiment["sample_count"] == 1


@pytest.mark.parametrize("wrong", ["seconds", "outside", "closed"])
def test_no_dated_result_without_verified_quote_day(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch, wrong: str) -> None:
    """秒误作毫秒、覆盖外日期和休市日都不能生成带交易日期的快照。"""
    quote = _tick({"seconds": DAYS[-1], "outside": "2026-12-09", "closed": "2026-12-19"}[wrong], 10.3)
    if wrong == "seconds":
        quote["time"] //= 1000
    monkeypatch.setattr(source, "get_market_ticks", lambda codes: {"600001.SH": quote})
    overview = source.get_market_overview()
    assert overview and "dated" not in overview and "交易日" in overview["trade_date_warning"]
    assert source.get_limit_up_down_stats() is None
    assert source.get_market_sentiment() is None


def test_streak_does_not_treat_a_gap_as_yesterday(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch) -> None:
    """报价中昨收与较早日线巧合相等时不能忽略中间缺档。"""
    monkeypatch.setattr(source, "get_market_ticks", lambda codes: {"600001.SH": _tick(DAYS[-1], 11)})
    monkeypatch.setattr(source, "get_stock_names", lambda codes: {})
    monkeypatch.setattr(MarketService, "_get_industry_map", lambda *args: {})
    monkeypatch.setattr(source, "get_batch_kline", lambda *args, **kwargs: {
        "600001.SH": {"dates": ["20261215", "20261217"], "close": [9.09, 10.0]},
    })
    result = source.get_limit_up_down_stats()
    assert result and result["limit_up"]["count"] == 1
    assert result["limit_up"]["stocks"][0]["consecutive_count"] == 0
    assert result["limit_up"]["first_board"] == 0 and result["limit_up"]["consecutive"] == 0


def test_overview_uses_fund_membership_not_guessed_prefix(source: QmtSharedSource) -> None:
    """即使出现新代码段，仍以 QMT 所属名录分类。"""
    result = source.get_market_overview()
    assert result and result["breadth"]["total_stocks"] == 3
    dated = result["dated"]["breadth"]
    assert (dated["total_stocks"], dated["total_etfs"]) == (2, 3)
    assert dated["stocks"]["minus3_minus1"] == 1
    assert dated["etfs"]["minus1_0"] == 1


@pytest.mark.parametrize("fund", ["530001.SH", "551001.SH", "560010.SH", "562010.SH", "588000.SH", "589000.SH"])
def test_known_funds_have_same_type_across_consumers(fund: str) -> None:
    assert agg.is_etf(fund) and MarketService._is_etf(fund)


def test_missing_or_overlapping_fund_list_is_not_a_complete_overview(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch) -> None:
    for funds in ([], ["600001.SH"]):
        monkeypatch.setattr(source, "get_index_stocks", lambda name: funds if name == "沪深ETF" else ["600001.SH"])
        with pytest.raises(ValueError, match="名录"):
            source.get_market_overview()


def test_sentiment_only_uses_same_day_stocks(source: QmtSharedSource) -> None:
    result = source.get_market_sentiment()
    assert result and result["market_breadth"] == 0.5 and result["total_amount"] == 200
    assert result["trade_date"] == DAYS[-1] and result["sample_count"] == 2 and result["excluded_count"] == 1
    assert result["as_of"][:10] == result["latest_as_of"][:10] == DAYS[-1]
    assert result["indicators"]["volume_change"]["value"] == pytest.approx(0.2)
    assert result["volume_as_of"] == DAYS[-1]


@pytest.mark.parametrize("dates,amounts", [
    (DAYS[:-1], [100] * 4 + [120]), (DAYS[:-2] + [DAYS[-1]] * 2, [100] * 5 + [120]),
    (DAYS, [100] * 5 + [0]), (DAYS, [100] * 4 + [float("nan"), 120]),
    (DAYS, [100] * 4 + [120]), ([], [100] * 5 + [120]),
    (DAYS[:-1] + ["2026-12-21"], [100] * 5 + [120]),
])
def test_missing_wrong_day_or_invalid_amount_is_not_volume_change(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch, dates: list[str], amounts: list[float]) -> None:
    monkeypatch.setattr(source, "get_kline", lambda *a, **kw: {"dates": dates, "amount": amounts})
    result = source.get_market_sentiment()
    assert result and result["indicators"]["volume_change"]["value"] is None
    assert result["volume_warning"] and "volume_as_of" not in result


def test_incomplete_amount_and_no_declines_do_not_create_fake_totals_or_ratios(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "get_market_ticks", lambda codes: {
        "600001.SH": _tick(DAYS[-1], 11, None), "600002.SH": _tick(DAYS[-1], 10.5, 0),
    })
    result = source.get_market_sentiment()
    assert result and result["total_amount"] is None and result["amount_missing"] == 1
    assert result["indicators"]["up_down_count_ratio"]["value"] is None
    assert result["indicators"]["limit_up_down_ratio"]["value"] is None


@pytest.mark.parametrize("path", ["sectors/rankings", "sentiment/sectors"])
def test_sector_pages_require_dated_samples(
        source: QmtSharedSource, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    queries: list[dict[str, Any]] = []
    answer = {"data": [{"name": "银行"}], "as_of": DAYS[-1], "source": "qmt_shared"}
    monkeypatch.setattr(source, "query_sector", lambda **kw: queries.append(kw) or answer)
    monkeypatch.setattr(market_api, "_get_source", lambda: source)
    monkeypatch.setattr(market_cache, "get_cached_snapshot", lambda _: None)
    monkeypatch.setattr(market_cache, "set_cached_snapshot", lambda *a: True)
    app = Flask(__name__)
    app.register_blueprint(market_api.market_bp, url_prefix="/api/local/market")
    result = app.test_client().get("/api/local/market/" + path).get_json()
    assert queries[0]["dated"] is True
    assert result == {"code": 200, **answer}
