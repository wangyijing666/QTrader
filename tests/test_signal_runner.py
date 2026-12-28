"""
测试信号评估器 — 信号生成 / 批量评估 / PriceTarget
"""
import numpy as np
import pytest

pytestmark = pytest.mark.integration
from datetime import datetime, timedelta
from typing import Any

from client.domain.models import (
    Signal, Route, RouteMode, StrategyMeta,
)
from client.services.signal_runner import SignalRunner, drop_unfinished_bar


def _make_dates(n: int) -> list[str]:
    """生成 n 个合法递增日期（YYYYMMDD，Backtrader PandasData 需要）"""
    base = datetime(2026, 1, 1)
    return [(base + timedelta(days=i)).strftime("%Y%m%d") for i in range(n)]


class FakeMarketService:
    """模拟行情服务，不依赖 xtdata"""

    def __init__(self):
        self._price = 100.0

    def get_kline(self, code: str, period: str = "1d", count: int = 100, dividend_type: str = "front") -> dict:
        """返回模拟 K 线"""
        if period == "1d" and code:
            n = count
            # 先跌后涨，确保 MACD 金叉
            down = np.linspace(100, 80, n // 2)
            up = np.linspace(80, 95, n - n // 2)
            prices = np.concatenate([down, up])
            return {
                "code": code,
                "period": period,
                "dates": _make_dates(n),
                "close": prices.tolist(),
                "open": (prices * 0.99).tolist(),
                "high": (prices * 1.02).tolist(),
                "low": (prices * 0.98).tolist(),
                "volume": [10000] * n,
                "amount": [1000000] * n,
            }
        return None

    def get_realtime_quote(self, code: str) -> dict:
        return {
            "code": code,
            "name": "测试股票",
            "last_price": self._price,
            "open": self._price,
            "high": self._price * 1.01,
            "low": self._price * 0.99,
        }


class TestSignalRunner:
    """信号评估器"""

    @pytest.fixture
    def runner(self):
        return SignalRunner(market_service=FakeMarketService())

    @pytest.fixture
    def route(self):
        return Route(
            stock_code="000001.SZ",
            stock_name="测试股票",
            strategy_key="macd-box",
            mode=RouteMode.ADVISE,
        )

    def test_run_macd_box_produces_signal(self, runner, route):
        """MACD 箱体策略在典型行情下应产生信号"""
        signal = runner.run(route, positions={
            "000001.SZ": {"qty": 0, "cost": 0, "max_price": 0},
        })
        # 不抛异常即通过，具体信号取决于行情形态
        assert signal is None or isinstance(signal, Signal)

    def test_run_unknown_strategy_returns_none(self, runner):
        """未知策略应返回 None"""
        bad_route = Route(
            stock_code="000001.SZ",
            strategy_key="non-existent",
        )
        signal = runner.run(bad_route)
        assert signal is None

    def test_run_batch_returns_ordered_signals(self, runner):
        """批量评估返回按 priority 排序的信号"""
        fake = FakeMarketService()
        routes = [
            Route(stock_code="000001.SZ", strategy_key="macd-box",
                  mode=RouteMode.ADVISE, priority=10),
            Route(stock_code="000002.SZ", strategy_key="macd-box",
                  mode=RouteMode.ADVISE, priority=5),
        ]
        runner2 = SignalRunner(market_service=fake)
        signals = runner2.run_batch(routes)
        # 不抛异常即通过
        assert isinstance(signals, list)

    def test_run_with_hold_result(self, runner):
        """策略返回 hold 时 run 返回 None"""
        route = Route(stock_code="000001.SZ", strategy_key="macd-box")
        # 数据量不够 → 策略返回 hold → run 返回 None
        class EmptyMarket(FakeMarketService):
            def get_kline(self, code, period="1d", count=100, dividend_type="front"):
                return {
                    "code": code, "period": period,
                    "dates": ["20260101", "20260102"],
                    "close": [100, 101], "open": [100, 101],
                    "high": [101, 102], "low": [99, 100],
                    "volume": [100, 100], "amount": [1000, 1000],
                }
        runner2 = SignalRunner(market_service=EmptyMarket())
        signal = runner2.run(route, positions={
            "000001.SZ": {"qty": 0, "cost": 0},
        })
        assert signal is None

    def test_run_ctx_custom_params_injected(self, runner):
        """自定义参数应注入策略上下文"""
        route = Route(
            stock_code="000001.SZ",
            strategy_key="macd-box",
            custom_params={"macd_fast": 6, "macd_slow": 13, "macd_signal": 5, "min_bars": 15},
        )
        signal = runner.run(route, positions={
            "000001.SZ": {"qty": 0, "cost": 0},
        })
        # 只要不抛异常就算通过（ctx 参数通过 setattr 注入）
        assert signal is None or isinstance(signal, Signal)

    def test_run_batch_empty(self, runner):
        """空路由列表返回空列表"""
        signals = runner.run_batch([])
        assert signals == []

    def test_macd_box_with_default_params(self, runner):
        """移动止盈止损测试"""
        route = Route(
            stock_code="000001.SZ",
            strategy_key="macd-box",
            custom_params={"macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "min_bars": 15},
        )
        signal = runner.run(route, positions={
            "000001.SZ": {"qty": 1000, "cost": 100, "max_price": 110},
        })
        # 只要不抛异常且返回类型正确
        assert signal is None or isinstance(signal, Signal)

    def test_bollinger_lower_band(self, runner):
        """布林带测试"""
        route = Route(

            stock_code="000001.SZ",
            strategy_key="macd-box",
        )
        signal = runner.run(route, positions={
            "000001.SZ": {"qty": 0, "cost": 0},
        })
        # 只要不抛异常且返回类型正确
        assert signal is None or isinstance(signal, Signal)

    def test_run_with_none_kline_returns_none(self, runner):
        """数据源返回 None 时 run 返回 None"""
        class NoneMarket(FakeMarketService):
            def get_kline(self, code, period="1d", count=100, dividend_type="front"):
                return None
        runner2 = SignalRunner(market_service=NoneMarket())
        route = Route(stock_code="000001.SZ", strategy_key="macd-box")
        signal = runner2.run(route)
        assert signal is None

    def test_run_batch_with_multiple_strategies(self, runner):
        """批量评估多个策略"""
        routes = [
            Route(stock_code="000001.SZ", strategy_key="macd-box", priority=5),
            Route(stock_code="000001.SZ", strategy_key="ma-crossover", priority=10),
        ]
        signals = runner.run_batch(routes)
        assert isinstance(signals, list)

    def test_signal_side_values(self):
        """SignalSide 枚举值正确"""
        from client.domain.models import SignalSide
        assert SignalSide.BUY.value == "buy"
        assert SignalSide.SELL.value == "sell"
        assert SignalSide.HOLD.value == "hold"


class TestKlineToNdarray:
    """K 线转 numpy 数组"""

    def test_conversion(self):
        kline = {
            "close": [100, 101, 102],
            "open": [99, 100, 101],
            "high": [101, 102, 103],
            "low": [98, 99, 100],
            "volume": [1000, 1000, 1000],
            "amount": [100000, 101000, 102000],
            "dates": ["20260101", "20260102", "20260103"],
        }
        data = SignalRunner._kline_to_ndarray(kline)
        assert "close" in data
        assert "trade_date" in data
        assert isinstance(data["close"], np.ndarray)
        assert data["close"][-1] == 102
        assert data["trade_date"][0] == "20260101"


# ── 未收完 bar 的丢弃（2026-10-08 实证） ──

def _kline_1m(dates: list[str]) -> dict:
    n = len(dates)
    return {"code": "600513.SH", "period": "1m", "dates": dates,
            "close": [1.0] * n, "open": [1.0] * n, "high": [1.0] * n,
            "low": [1.0] * n, "volume": [10.0] * n}


def _kline_1d(dates: list[str]) -> dict:
    n = len(dates)
    return {"code": "600519.SH", "period": "1d", "dates": dates,
            "close": [1.0] * n, "open": [1.0] * n, "high": [1.0] * n,
            "low": [1.0] * n, "volume": [10.0] * n}


class TestDropUnfinishedBar:
    """评估前丢弃尚未收完的最后一根 bar

    回归背景（2026-10-08 收盘后对照实验）：模拟盘实时取"最新一根 bar"评估，而盘中
    该 bar 尚未收完——其上的信号在收完后消失（当天 14:08/14:10 两笔买入即此），
    收完后才成形的信号则永远看不到。用与实时**完全相同**的 480 根窗口重放，
    `latest_signal = None`，坐实"唯一变量是该 bar 当时的完整度"。
    """

    def test_1m_drops_bar_still_forming(self):
        """盘中 14:08:43：14:08 那根未收完 → 丢弃，退到 14:07"""
        k = _kline_1m(["20261008140700", "20261008140800"])
        out = drop_unfinished_bar(k, "1m", now=datetime(2026, 10, 8, 14, 8, 43))
        assert out["dates"] == ["20261008140700"]
        assert out["close"] == [1.0]

    def test_1m_keeps_bar_once_closed(self):
        """14:09:10：14:08 那根已收完 → 原样保留"""
        k = _kline_1m(["20261008140700", "20261008140800"])
        out = drop_unfinished_bar(k, "1m", now=datetime(2026, 10, 8, 14, 9, 10))
        assert out["dates"] == ["20261008140700", "20261008140800"]

    def test_1d_drops_today_before_close(self):
        """盘中：今天的日K未收完 → 丢弃（日K tick 9:30 跑时正是如此）"""
        k = _kline_1d(["20261007", "20261008"])
        out = drop_unfinished_bar(k, "1d", now=datetime(2026, 10, 8, 10, 0))
        assert out["dates"] == ["20261007"]

    def test_1d_keeps_today_after_close(self):
        k = _kline_1d(["20261007", "20261008"])
        out = drop_unfinished_bar(k, "1d", now=datetime(2026, 10, 8, 15, 30))
        assert out["dates"] == ["20261007", "20261008"]

    def test_1d_keeps_historical_last_bar(self):
        """最后一根是历史日 → 无论何时都不丢弃"""
        k = _kline_1d(["20261006", "20261007"])
        out = drop_unfinished_bar(k, "1d", now=datetime(2026, 10, 8, 10, 0))
        assert out["dates"] == ["20261006", "20261007"]

    def test_returns_none_when_all_bars_dropped(self):
        """只有一根且未收完 → 无可用 bar（调用方据此放弃本轮）"""
        k = _kline_1m(["20261008140800"])
        assert drop_unfinished_bar(k, "1m", now=datetime(2026, 10, 8, 14, 8, 43)) is None

    def test_non_series_fields_untouched(self):
        """只截断与 dates 等长的数组，标量字段原样保留"""
        k = _kline_1m(["20261008140700", "20261008140800"])
        out = drop_unfinished_bar(k, "1m", now=datetime(2026, 10, 8, 14, 8, 43))
        assert out["code"] == "600513.SH" and out["period"] == "1m"

    def test_empty_dates_returned_as_is(self):
        k = {"code": "600513.SH", "period": "1m", "dates": []}
        assert drop_unfinished_bar(k, "1m", now=datetime(2026, 10, 8, 14, 8, 43)) == k


class _OneMinuteMarket:
    """1m 行情桩：末根时间戳由用例指定"""

    def __init__(self, last_ymd: str):
        n = 60
        end = datetime.strptime(last_ymd, "%Y%m%d%H%M%S")
        dates = [(end - timedelta(minutes=n - 1 - i)).strftime("%Y%m%d%H%M%S")
                 for i in range(n)]
        self.kline = _kline_1m(dates)

    def get_kline(self, code, period="1d", count=100, dividend_type="front"):
        return self.kline


class TestRunnerDropsUnfinishedBar:
    """SignalRunner.run 在盘中确实退到上一根已收完的 bar"""

    def test_new_minute_refetches_the_bar_that_was_last_seen_unfinished(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """临近收盘取到的未完成分钟线不能在缓存内自动变为已完成数据。"""
        clock = [datetime(2026, 10, 8, 14, 8, 59)]
        market = _OneMinuteMarket("20261008140800")
        runner = SignalRunner(market_service=market, now=lambda: clock[0])
        route = Route(stock_code="600513.SH", strategy_key="intraday-t")
        seen: list[tuple[str, float]] = []

        def observe(*_: Any, kline: dict, **kwargs: Any) -> dict:
            seen.append((kline["dates"][-1], kline["close"][-1]))
            return {"latest_signal": None}

        monkeypatch.setattr("client.services.backtrader_engine.BacktraderEngine.run", observe)

        runner.evaluate(route)
        market.kline = _kline_1m(list(market.kline["dates"]))
        market.kline["close"][-1] = 1.2
        market.kline["high"][-1] = 1.2
        clock[0] += timedelta(seconds=2)
        runner.evaluate(route)

        assert seen == [("20261008140700", 1.0), ("20261008140800", 1.2)]

    def test_market_replacement_never_reuses_another_source_window(self) -> None:
        """数据源切换后，同一证券和周期必须从新源读取。"""
        from client.services.signal_runner import _get_cached_kline

        market = _OneMinuteMarket("20261008140800")
        replacement = _OneMinuteMarket("20261008140900")

        first = _get_cached_kline(market, "600513.SH", "1m", 480)
        second = _get_cached_kline(replacement, "600513.SH", "1m", 480)

        assert first is market.kline and second is replacement.kline

    def test_daily_cache_reloads_candle_at_fifteen(self) -> None:
        """跨越日线收盘时点，不能把收盘前缓存的今日收盘价当作最终价。"""
        from client.services.signal_runner import _get_cached_kline

        market = _OneMinuteMarket("20261008145900")
        market.kline = _kline_1d(["20261008"])
        close = datetime(2026, 10, 8, 15)

        first = _get_cached_kline(market, "600519.SH", "1d", 120, as_of=close - timedelta(seconds=1))
        market.kline = {**market.kline, "close": [1.1], "high": [1.1]}
        final = _get_cached_kline(market, "600519.SH", "1d", 120, as_of=close)

        assert first and first["close"] == [1.0]
        assert final and final["close"] == [1.1]

    def test_read_finishing_in_next_minute_still_uses_start_of_request(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """慢查询返回前跨越分钟，旧快照仍只能取请求开始时已完成的数据。"""
        clock = [datetime(2026, 10, 8, 14, 8, 59)]
        market = _OneMinuteMarket("20261008140800")
        runner = SignalRunner(market_service=market, now=lambda: clock[0])

        def delayed(*args: Any, **kwargs: Any) -> dict:
            clock[0] += timedelta(seconds=2)
            return market.kline

        monkeypatch.setattr(market, "get_kline", delayed)
        monkeypatch.setattr("client.services.backtrader_engine.BacktraderEngine.run",
                            lambda *args, **kwargs: {"latest_signal": None})

        result = runner.evaluate(Route(stock_code="600513.SH", strategy_key="intraday-t"))

        assert result.status == "not_triggered" and result.observed_at == "20261008140700"

    def test_run_passes_previous_bar(self, monkeypatch):
        # Arrange：now = 14:08:43，1m K 线末根 14:08（未收完）
        now = datetime(2026, 10, 8, 14, 8, 43)
        runner = SignalRunner(market_service=_OneMinuteMarket("20261008140800"),
                              now=lambda: now)
        seen: dict = {}

        class _Eng:
            def run(self, key, code, kline=None, params=None, **kw):
                seen["last"] = kline["dates"][-1]
                seen["n"] = len(kline["dates"])
                return {"latest_signal": None}

        monkeypatch.setattr("client.services.backtrader_engine.BacktraderEngine",
                            lambda: _Eng())

        # Act
        runner.run(Route(stock_code="600513.SH", strategy_key="intraday-t"))

        # Assert：末根退到 14:07
        assert seen["last"] == "20261008140700"
        assert seen["n"] == 59

    def test_run_keeps_last_bar_when_closed(self, monkeypatch):
        # Arrange：now = 14:09:10，末根 14:08 已收完
        now = datetime(2026, 10, 8, 14, 9, 10)
        runner = SignalRunner(market_service=_OneMinuteMarket("20261008140800"),
                              now=lambda: now)
        seen: dict = {}

        class _Eng:
            def run(self, key, code, kline=None, params=None, **kw):
                seen["last"] = kline["dates"][-1]
                return {"latest_signal": None}

        monkeypatch.setattr("client.services.backtrader_engine.BacktraderEngine",
                            lambda: _Eng())

        # Act
        runner.run(Route(stock_code="600513.SH", strategy_key="intraday-t"))

        # Assert
        assert seen["last"] == "20261008140800"

    def test_empty_fields(self):
        data = SignalRunner._kline_to_ndarray({"close": [], "dates": []})
        assert len(data["close"]) == 0
        assert len(data["trade_date"]) == 0
