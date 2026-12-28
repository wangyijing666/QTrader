# -*- coding: utf-8 -*-
"""全市场聚合纯函数与聚合器测试（不依赖 QMT / 网络）。"""
from datetime import datetime

import pytest

from client.services import market_aggregate as agg


class FakeSource:
    def __init__(self, codes, ticks, names=None, klines=None):
        self.codes = codes
        self.ticks = ticks
        self.names = names or {}
        self.klines = klines or {}
        self.tick_calls = []

    def get_all_stock_codes(self):
        return self.codes

    def get_market_ticks(self, codes):
        self.tick_calls.append(list(codes))
        return {code: self.ticks[code] for code in codes if code in self.ticks}

    def get_stock_names(self, codes):
        return {code: self.names.get(code, "") for code in codes}

    def get_batch_kline(self, codes, period, count):
        return {code: self.klines[code] for code in codes if code in self.klines}

    def get_kline(self, code, period, count):
        return {"amount": [100, 100, 100, 100, 100, 120]}


def tick(last, close, high=None):
    return {
        "lastPrice": last, "lastClose": close, "open": close,
        "high": high if high is not None else last, "low": close,
        "volume": 100, "amount": 1000,
    }


class TestPureFunctions:
    @pytest.mark.parametrize("turnover", [
        {"volume": 0, "amount": 0}, {"volume": 0}, {"amount": 0}, {"volume": 0, "amount": 100},
        {"volume": 100, "amount": 0}, {"volume": -1}, {"amount": False},
        {"volume": float("nan")}, {"amount": float("inf")}, {"openInt": 12},
    ])
    def test_未成交或量额异常不进广度涨跌停和情绪(self, turnover: dict) -> None:
        """主板封板价本身不能证明发生了成交。异常样本也不能把有效行情日推后。"""
        code = "600000.SH"
        previous = int(datetime.fromisoformat("2026-11-23T15:00:00+08:00").timestamp() * 1000)
        candidate = {"lastPrice": 11, "lastClose": 10, "time": previous + 86400000, **turnover}
        ticks = {code: candidate, "600001.SH": {**tick(10.1, 10), "time": previous}}

        day, selected = agg.latest_dated_ticks(ticks)

        assert str(day) == "2026-11-23" and set(selected) == {"600001.SH"}
        assert agg.pct_change(candidate) is None
        assert agg.build_breadth([code], ticks) is None
        assert agg.build_limit_lists([code], ticks) == ([], [], [])
        assert agg.build_sentiment_records([code], ticks) == ([], 0, 0)

    @pytest.mark.parametrize("turnover", [
        {}, {"volume": None, "amount": 1000}, {"volume": 1, "amount": None},
        {"volume": "1", "amount": "1000"}, {"volume": 1, "openInt": 13}, {"volume": 1, "openInt": 14},
    ])
    def test_缺失量额字段不同于明确零成交(self, turnover: dict) -> None:
        quote = {"lastPrice": 10.2, "lastClose": 10, **turnover}

        result = agg.build_breadth(["600000.SH"], {"600000.SH": quote})

        assert result and result["covered"] == result["stocks"]["1_3"] == 1

    def test_交易额缺失仍保留有效指数读数(self) -> None:
        stamp = int(datetime.fromisoformat("2026-11-24T15:00:00+08:00").timestamp() * 1000)
        index = {"lastPrice": 3030, "lastClose": 3000, "time": stamp, "volume": 0, "amount": 0}

        day, selected = agg.latest_dated_ticks({"000300.SH": index})

        assert str(day) == "2026-11-24"
        assert agg.build_indices(selected)[0]["change_pct"] == 1

    def test_涨跌分桶分界对称且极小二进制尾差计入平盘(self) -> None:
        prices = [9.5, 9.7, 9.9, 10.000000000000002, 9.999999999999998, 10.1, 10.3, 10.5]
        ticks = {f"600{i:03d}.SH": tick(price, 10) for i, price in enumerate(prices)}

        result = agg.build_breadth(list(ticks), ticks)

        assert result and result["stocks"] == {
            "le_minus5": 0, "minus5_minus3": 1, "minus3_minus1": 1, "minus1_0": 1, "flat": 2,
            "0_1": 1, "1_3": 1, "3_5": 1, "ge_5": 0,
        }

    @pytest.mark.parametrize("invalid", [
        {"lastPrice": 11}, {"lastPrice": 11, "lastClose": None},
        {"lastPrice": float("nan"), "lastClose": 10}, {"lastPrice": 11, "lastClose": float("nan")},
        {"lastPrice": True, "lastClose": 1}, {"lastPrice": float("inf"), "lastClose": 10},
    ])
    def test_invalid_price_cannot_select_newer_day_or_count_in_breadth(self, invalid: dict) -> None:
        """缺前收、布尔值及非有限数不能被算入平盘或涨超 5% 档，也不能推进数据日期。"""
        recent = int(datetime.fromisoformat("2026-11-24T14:58:10+08:00").timestamp() * 1000)
        previous = int(datetime.fromisoformat("2026-11-23T15:00:00+08:00").timestamp() * 1000)
        ticks = {"600000.SH": {**tick(10, 10), "time": previous}, "000001.SH": {**invalid, "time": recent}}

        day, dated = agg.latest_dated_ticks(ticks)
        breadth = agg.build_breadth(list(ticks), ticks)

        assert day is not None and day.isoformat() == "2026-11-23" and list(dated) == ["600000.SH"]
        assert agg.pct_change(invalid) is None and agg.build_indices(ticks) == []
        assert breadth is not None and breadth["total_stocks"] == 1
        assert breadth["stocks"]["flat"] == 1 and breadth["stocks"]["ge_5"] == 0

    @pytest.mark.parametrize(("price", "bucket"), [(10.1, "0_1"), (10.3, "1_3"), (10.5, "3_5")])
    def test_breadth_positive_thresholds_belong_to_lower_bucket(self, price: float, bucket: str) -> None:
        """二进制误差不能把恰好涨 1%、3%、5% 的价格推进下一档。"""
        code = "600000.SH"

        result = agg.build_breadth([code], {code: tick(price, 10.0)})

        assert result is not None and result["stocks"][bucket] == 1

    def test_pct_change_filters_invalid(self):
        assert agg.pct_change(tick(10.5, 10.0)) == pytest.approx(5.0)
        assert agg.pct_change(tick(10.5, 0)) is None
        assert agg.pct_change(tick(None, 10.0)) is None
        assert agg.pct_change(tick(20.0, 10.0)) is None  # >35% 视为异常

    def test_limit_prices_by_board(self):
        assert agg.limit_prices("600000.SH", 10.0) == (11.0, 9.0)
        assert agg.limit_prices("300001.SZ", 10.0) == (12.0, 8.0)
        assert agg.limit_prices("830001.BJ", 10.0) == (13.0, 7.0)
        assert agg.limit_prices("600000.SH", 0) == (0, 0)

    def test_is_etf(self):
        assert agg.is_etf("510050.SH") is True
        assert agg.is_etf("159915.SZ") is True
        assert agg.is_etf("600000.SH") is False

    def test_breadth_counts_and_covered(self):
        codes = ["600000.SH", "510050.SH", "600001.SH"]
        ticks = {
            "600000.SH": tick(10.6, 10.0),   # +6% -> ge_5
            "510050.SH": tick(9.0, 10.0),    # -10% -> le_minus5（ETF）
            "600001.SH": tick(10.0, 10.0),   # 平
        }
        breadth = agg.build_breadth(codes, ticks)
        assert breadth["total_stocks"] == 2
        assert breadth["total_etfs"] == 1
        assert breadth["stocks"]["ge_5"] == 1
        assert breadth["etfs"]["le_minus5"] == 1
        assert breadth["covered"] == 3

    def test_breadth_all_invalid_returns_none(self):
        assert agg.build_breadth(["600000.SH"], {"600000.SH": tick(0, 10)}) is None

    def test_limit_lists(self):
        codes = ["600000.SH", "600001.SH", "600002.SH"]
        ticks = {
            "600000.SH": tick(11.0, 10.0, high=11.0),   # 涨停
            "600001.SH": tick(9.0, 10.0, high=9.0),     # 跌停
            "600002.SH": tick(10.2, 10.0, high=11.0),   # 触板回落 -> 炸板
        }
        up, down, blown = agg.build_limit_lists(codes, ticks)
        assert [x["code"] for x in up] == ["600000.SH"]
        assert [x["code"] for x in down] == ["600001.SH"]
        assert [x["code"] for x in blown] == ["600002.SH"]

    def test_sentiment_records(self):
        codes = ["600000.SH", "600001.SH"]
        ticks = {"600000.SH": tick(11.0, 10.0), "600001.SH": tick(10.2, 10.0)}
        records, up_cnt, down_cnt = agg.build_sentiment_records(codes, ticks)
        assert len(records) == 2
        assert up_cnt == 1
        assert down_cnt == 0

    def test_calc_consecutive(self):
        kline = {"code": "600000.SH", "close": [9.0, 9.9, 10.89]}
        assert agg.calc_consecutive(kline, "up") == 2
        assert agg.calc_consecutive({"code": "600000.SH", "close": [10.0]}, "up") == 0


class TestAggregator:
    def test_旧日零成交优先归到跨日原因且不计入当日未成交(self) -> None:
        stamp = int(datetime.fromisoformat("2026-11-24T15:00:00+08:00").timestamp() * 1000)
        stocks, funds = ["600000.SH"], ["510300.SH", "159915.SZ"]
        idle = {**tick(10, 10), "volume": 0, "amount": 0}
        source = FakeSource(stocks, {
            stocks[0]: {**tick(10.1, 10), "time": stamp},
            funds[0]: {**idle, "time": stamp}, funds[1]: {**idle, "time": stamp - 86400000},
        })

        result = agg.MarketAggregator(source).market_overview(listings=(stocks, funds))

        assert result and result["dated"]["excluded_reasons"] == {"no_trade": 1, "different_date": 1}
        assert result["dated"]["excluded_count"] == 2 and result["breadth"]["covered"] == 1
        assert result["sample_version"] == "traded_v1"
        checked = datetime.fromisoformat(result["checked_at"])
        assert checked.tzinfo is not None and checked.strftime("%H:%M:%S") == result["timestamp"]

    def test_开盘撮合前的时间优先于不一致的状态字段(self) -> None:
        stamp = int(datetime.fromisoformat("2026-11-24T09:24:59+08:00").timestamp() * 1000)
        quote = {**tick(10.1, 10), "time": stamp, "openInt": 0}

        assert agg.latest_dated_ticks({"600000.SH": quote}) == (None, {})
        assert agg.pct_change(quote) is None

    def test_同日三处统计明确区分未成交不在同日和量价异常(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """所有剔除项按互斥原因统计，名录总数不混入指数。"""
        stamp = int(datetime.fromisoformat("2026-11-24T15:00:00+08:00").timestamp() * 1000)
        auction = int(datetime.fromisoformat("2026-11-24T09:20:00+08:00").timestamp() * 1000)
        match = int(datetime.fromisoformat("2026-11-24T09:25:00+08:00").timestamp() * 1000)
        stocks = [f"600{i:03d}.SH" for i in range(9)]
        valid = {**tick(10, 10), "time": stamp}
        ticks = {
            stocks[0]: valid, stocks[1]: {**valid, "volume": 0, "amount": 0, "stockStatus": 7},
            stocks[2]: {**valid, "amount": 0}, stocks[3]: {**valid, "time": auction},
            stocks[4]: {**valid, "lastClose": None}, stocks[5]: {**valid, "time": stamp - 86400000},
            stocks[6]: tick(10, 10), stocks[7]: {**valid, "time": match, "openInt": 13},
            "000300.SH": {**valid, "volume": 0, "amount": 0},
            "510300.SH": {**valid, "volume": 0, "amount": 0},
            "159915.SZ": {**valid, "amount": None},
        }
        source = FakeSource(stocks, ticks)
        aggregator = agg.MarketAggregator(source)
        monkeypatch.setattr(agg.MarketService, "_last_sentiment_score", lambda *_: None)
        monkeypatch.setattr(agg.MarketService, "compute_market_sentiment", lambda *_: {"composite_score": 50})
        monkeypatch.setattr(aggregator, "_volume_change", lambda _: (None, "未提供"))

        overview = aggregator.market_overview(listings=(stocks, ["510300.SH", "159915.SZ"]))
        sentiment = aggregator.market_sentiment(stocks)
        limits = aggregator.limit_up_down(stocks)

        reasons = {"no_trade": 1, "invalid_turnover": 1, "unmatched_auction": 1, "invalid_price": 1,
                   "different_date": 1, "unverified_time": 1, "missing_quote": 1}
        for report in (limits, sentiment):
            assert report and report["sample_count"] == 2 and report["excluded_count"] == 7
            assert report["excluded_reasons"] == reasons
        assert overview and overview["listed_count"] == 11
        dated = overview["dated"]
        assert dated["breadth"]["covered"] == 3 and dated["breadth"]["etfs"]["flat"] == 1
        assert dated["indices"][0]["code"] == "000300.SH"
        assert dated["excluded_count"] == 8 and dated["excluded_reasons"] == {**reasons, "no_trade": 2}

    def test_limit_snapshot_uses_only_the_latest_quoted_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """不同交易日的行情不能合并成同一份涨停榜，炸板不请求无用日线。"""
        recent = int(datetime.fromisoformat("2026-11-24T14:58:10+08:00").timestamp() * 1000)
        previous = int(datetime.fromisoformat("2026-11-23T15:00:00+08:00").timestamp() * 1000)
        ticks = {
            "600001.SH": {**tick(11, 10), "time": recent},
            "600002.SH": {**tick(9, 10), "time": previous},
            "600003.SH": tick(11, 10),
            "600004.SH": {**tick(10.9, 10, high=11), "time": recent - 3000},
        }
        source = FakeSource(list(ticks), ticks)
        requests: list[list[str]] = []
        monkeypatch.setattr(source, "get_batch_kline", lambda codes, **kw: requests.append(codes) or {})
        monkeypatch.setattr(agg.MarketService, "_get_industry_map", lambda *args: {})

        data = agg.MarketAggregator(source).limit_up_down()

        assert data is not None
        assert data["trade_date"] == "2026-11-24" and data["timestamp"] == "14:58:10"
        assert data["trade_date_warning"] and not data["is_trading_time"]
        assert [row["code"] for row in data["limit_up"]["stocks"]] == ["600001.SH"]
        assert data["limit_down"]["count"] == 0 and data["blown_up_count"] == 1
        assert requests == [["600001.SH"]]

    def test_limit_snapshot_unknown_date_explicitly_disclosed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """没有源时点时保留可核验价格，禁止拿当前时钟补充交易日期。"""
        source = FakeSource(["600000.SH"], {"600000.SH": tick(11, 10)})
        monkeypatch.setattr(agg.MarketService, "_get_industry_map", lambda *args: {})

        data = agg.MarketAggregator(source).limit_up_down()

        assert data is not None and data["limit_up"]["count"] == 1
        assert data["trade_date"] is None and data["trade_date_warning"]
        assert not data["timestamp"] and not data["is_trading_time"]
        assert data["limit_up"]["first_board"] == 0

    def test_limit_snapshot_invalid_quotes_are_not_a_zero_market(self) -> None:
        """全为空价格或缺失前收时，不能把市场误报为零涨停、零跌停。"""
        ticks = {"600000.SH": {"lastPrice": 11}, "600001.SH": tick(0, 10)}

        data = agg.MarketAggregator(FakeSource(list(ticks), ticks)).limit_up_down()

        assert data is None

    def test_analysis_snapshot_uses_real_latest_tick_date(self) -> None:
        """旧行情和缺日期的行情仍可供旧视图展示，同日分析只使用实测日期。"""
        recent = int(datetime.fromisoformat("2026-11-24T15:00:00+08:00").timestamp() * 1000)
        previous = int(datetime.fromisoformat("2026-11-23T15:00:00+08:00").timestamp() * 1000)
        source = FakeSource(["600000.SH", "600001.SH", "600002.SH"], {
            "000001.SH": {**tick(11, 10), "time": recent},
            "600000.SH": {**tick(11, 10), "time": recent},
            "600001.SH": {**tick(9, 10), "time": previous},
            "600002.SH": tick(9, 10),
        })
        result = agg.MarketAggregator(source).market_overview()
        assert result["dated"]["as_of"] == "2026-11-24"
        assert result["dated"]["breadth"]["total_stocks"] == 1
        assert result["breadth"]["total_stocks"] == 3

    def test_market_overview(self):
        ticks = {
            "000001.SH": tick(3300.0, 3280.0),
            "600000.SH": tick(10.5, 10.0),
        }
        source = FakeSource(["600000.SH"], ticks)
        data = agg.MarketAggregator(source).market_overview()
        assert data is not None
        assert len(data["indices"]) == 1
        assert data["breadth"]["covered"] == 1

    def test_overview_none_when_no_valid_tick(self):
        source = FakeSource(["600000.SH"], {})
        assert agg.MarketAggregator(source).market_overview() is None

    def test_market_sentiment_delegates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from datetime import date
        from typing import Any
        from client.services.trading_calendar import VerifiedTradingDays

        stamp = datetime.fromisoformat("2026-11-24T14:58:10+08:00")
        source = FakeSource(["600000.SH"], {"600000.SH": {**tick(10.5, 10.0), "time": int(stamp.timestamp() * 1000)}})
        days = ["20261117", "20261118", "20261119", "20261120", "20261123", "20261124"]
        calendar = VerifiedTradingDays("测试交易日历", tuple(map(date.fromisoformat, days)))
        monkeypatch.setattr("client.services.trading_calendar.TradingCalendar.verified_days", lambda _: calendar)
        kline = source.get_kline("000001.SH", "1d", 6)
        monkeypatch.setattr(source, "get_kline", lambda *a, **kw: {**kline, "dates": days})
        captured: dict[str, Any] = {}

        def fake_compute(records: list[tuple], limit_ratio: float | None, volume_change: float | None) -> dict[str, int]:
            captured["records"] = records
            captured["volume_change"] = volume_change
            return {"composite_score": 50}

        monkeypatch.setattr(
            "client.services.market_aggregate.MarketService.compute_market_sentiment",
            lambda self, records, limit_ratio, volume_change:
                fake_compute(records, limit_ratio, volume_change))
        data = agg.MarketAggregator(source).market_sentiment()
        assert data and data["composite_score"] == 50 and data["volume_as_of"] == "2026-11-24"
        assert data["trade_date"] == "2026-11-24"
        assert len(captured["records"]) == 1
        assert captured["volume_change"] == pytest.approx(0.2)

    def test_limit_up_down_enriches(self, monkeypatch):
        ticks = {"600000.SH": tick(11.0, 10.0, high=11.0)}
        source = FakeSource(["600000.SH"], ticks, names={"600000.SH": "浦发银行"})
        monkeypatch.setattr(
            "client.services.market_aggregate.MarketService._get_industry_map",
            lambda self, codes: {"600000.SH": "银行"})
        data = agg.MarketAggregator(source).limit_up_down()
        assert data["limit_up"]["count"] == 1
        assert data["limit_up"]["stocks"][0]["name"] == "浦发银行"
        assert data["limit_up"]["stocks"][0]["sector"] == "银行"
        row = data["sector_distribution"][0]
        assert row["sector"] == "银行"
        assert row["limit_up_count"] == 1
        assert row["leader_code"] == "600000.SH"
        assert row["limit_up_ratio"] == 1.0
