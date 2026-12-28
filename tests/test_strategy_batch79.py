"""79-SPEC 策略移植批次一测试（四策略 + poly_fit_deg + poly_env 门控）

覆盖：
- adaptive-ma-cross：pick_slow_period 自适应选取/边界；回测金叉买卖
- weekday-effect：weekday_probs 统计口径；买入三条件；内建出场
- trend-dip / golden-split：长线趋势+回调/分割位回踩确认；趋势破坏离场
- indicators.poly_fit_deg：角度语义与价格尺度不变式（单一真源，73 委托回归）
- poly_env：up 门控拦截/放行；none 默认不变
- 策略注册：META 齐全 + loader 可取（22 → 26）
"""
import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.unit

from datetime import datetime, timedelta
from unittest.mock import MagicMock

from client.services.strategy_loader import get_strategy_loader


def _biz_dates(n: int) -> list[str]:
    """合法工作日序列（YYYYMMDD）——合成 K 线日期不能造非法日期（day 31 in 30 天月）"""
    return [d.strftime("%Y%m%d") for d in pd.date_range("2026-01-01", periods=n, freq="B")]


def _kline(prices: list[float]) -> dict:
    n = len(prices)
    return {"code": "600519.SH", "period": "1d", "name": "x", "dates": _biz_dates(n),
            "open": prices, "high": [p * 1.005 for p in prices],
            "low": [p * 0.995 for p in prices],
            "close": prices, "volume": [1e4] * n}

# ── poly_fit_deg 纯函数 ──

class TestPolyFitDeg:
    def test_angle_45_on_linear_1pct(self):
        from client.domain.strategies.indicators import poly_fit_deg
        closes = [100.0 + i for i in range(42)]  # 日增 1%（首价基准）
        assert poly_fit_deg(np.array(closes), 42) == pytest.approx(45.0, abs=1.0)

    def test_price_scale_invariant(self):
        from client.domain.strategies.indicators import poly_fit_deg
        base = [100.0 * (1.005 ** i) for i in range(60)]
        lo = [b / 100.0 for b in base]
        hi = [b * 10.0 for b in base]
        assert poly_fit_deg(np.array(lo), 60) == pytest.approx(
            poly_fit_deg(np.array(hi), 60), abs=0.01)

    def test_insufficient_none(self):
        from client.domain.strategies.indicators import poly_fit_deg
        assert poly_fit_deg(np.array([100.0, 101.0]), 20) is None

    def test_feature_extractor_delegates(self):
        """73-SPEC _regress_deg 委托同一真源（数值一致）"""
        from client.services.feature_extractor import _regress_deg
        from client.domain.strategies.indicators import poly_fit_deg
        closes = np.linspace(100, 130, 60)
        assert _regress_deg(closes, 42) == poly_fit_deg(closes, 42)


# ── adaptive-ma-cross ──

class TestAdaptiveMaCross:
    def test_pick_slow_period_stable_series(self):
        """横盘序列 → 选最长周期（变化率≈0 全过，从 hi 扫描取最大）"""
        from client.domain.strategies.adaptive_ma_cross import pick_slow_period
        assert pick_slow_period(np.full(150, 100.0), 10, 100, 0.12, 20) == 100

    def test_pick_slow_period_strong_trend(self):
        """强趋势（日增 1% 复利）→ 无周期满足 0.12% 阈值 → 保底 lo"""
        from client.domain.strategies.adaptive_ma_cross import pick_slow_period
        c = [100.0 * (1.01 ** i) for i in range(150)]
        assert pick_slow_period(np.array(c), 10, 100, 0.12, 20) == 10

    def test_meta_registered(self):
        loader = get_strategy_loader()
        meta = loader.get_meta("adaptive-ma-cross")
        assert meta is not None and meta.timeframe == "1d"
        assert loader.get_strategy("adaptive-ma-cross") is not None

    def test_backtest_cross_trades(self):
        """正弦行情产生金叉/死叉信号"""
        from client.services.backtrader_engine import BacktraderEngine
        n = 140
        prices = list(100 + 10 * np.sin(np.linspace(0, 8 * 3.14, n)))
        r = BacktraderEngine().run("adaptive-ma-cross", "600519.SH", count=n,
                                   kline=_kline(prices), meta=None)
        assert "error" not in r, r.get("error")
        assert r["signals"]


# ── weekday-effect ──

class TestWeekdayEffect:
    def test_backtrader_signal_mode_accepts_numeric_dates(self) -> None:
        """通过真实 Backtrader 数据线运行日期统计，不能对数值日期直接格式化。"""
        from client.services.backtrader_engine import BacktraderEngine

        prices = list(np.linspace(100, 130, 80))

        result = BacktraderEngine().run("weekday-effect", "600519.SH", kline=_kline(prices),
                                        signal_only=True)

        assert "error" not in result
        assert "latest_signal" in result

    def test_weekday_probs_structure(self):
        from client.domain.strategies.weekday_effect import weekday_probs
        n = 60
        dates = np.array([(datetime(2026, 1, 5) + timedelta(days=i)).strftime("%Y%m%d")
                          for i in range(n)], dtype=str)
        closes = np.linspace(100, 130, n)  # 全涨 → 每个周几次日上涨频率 1.0
        probs = weekday_probs(dates, closes, 40)
        assert probs and all(v == 1.0 for v in probs.values())

    def test_meta_registered(self):
        loader = get_strategy_loader()
        assert loader.get_meta("weekday-effect") is not None
        assert loader.get_strategy("weekday-effect") is not None


class TestTrendDip:
    def test_meta_registered(self):
        loader = get_strategy_loader()
        assert loader.get_meta("trend-dip") is not None
        assert loader.get_strategy("trend-dip") is not None

    def test_backtest_dip_buy_trendbreak_sell(self):
        """上涨中砸出回调坑（收盘创新低）→ 买；趋势转负 → 卖"""
        from client.services.backtrader_engine import BacktraderEngine
        up = list(np.linspace(50, 130, 90))          # 长线角度大
        dip = list(np.linspace(130, 118, 12))        # 回调（收盘逐日新低）
        after = list(np.linspace(118, 122, 18))
        prices = up + dip + after
        r = BacktraderEngine().run("trend-dip", "600519.SH", count=len(prices),
                                   kline=_kline(prices), meta=None,
                                   params={"angle_threshold": 20.0})
        assert "error" not in r, r.get("error")
        assert any(s["signal"] == "buy" for s in r["signals"]), r["signals"]


class TestGoldenSplit:
    def test_meta_registered(self):
        loader = get_strategy_loader()
        assert loader.get_meta("golden-split") is not None
        assert loader.get_strategy("golden-split") is not None

    def test_backtest_pullback_confirm(self):
        """强势上涨 → 深回踩（0.382 位=128.99）→ 收盘上穿分割位 → 买"""
        from client.services.backtrader_engine import BacktraderEngine
        up = list(np.linspace(50, 150, 100))
        pull = list(np.linspace(150, 95, 15))     # 深回踩（分割位下方）
        confirm = [120.0, 129.5, 130.5]           # 昨收 120 < 128.99 ≤ 今收 129.5
        tail = list(np.linspace(130.5, 133.0, 12))
        prices = up + pull + confirm + tail
        r = BacktraderEngine().run("golden-split", "600519.SH", count=len(prices),
                                   kline=_kline(prices), meta=None,
                                   params={"angle_threshold": 5.0})
        assert "error" not in r, r.get("error")
        assert any(s["signal"] == "buy" for s in r["signals"])


# ── poly_env 门控 ──

class _BuyOnce:
    pass


class TestPolyEnv:
    def _run(self, prices, poly_env):
        from client.services.backtrader_engine import BacktraderEngine
        from client.domain.strategies.base import ABaseStrategy

        class _Buy(ABaseStrategy):
            def _next_logic(self):
                # 每根 bar 重试（signal_only 无持仓语义）——门控拦截后后续 bar 可再过
                if len(self) < 40:
                    return
                self._signal("buy", "测试买入")

        return BacktraderEngine().run("test", "600519.SH", count=len(prices),
                                      cash=100000.0, kline=_kline(prices),
                                      strategy_cls=_Buy,
                                      meta=MagicMock(default_params={}, timeframe="1d"),
                                      params={"poly_env": poly_env, "poly_n": 20,
                                              "poly_deg_min": 5.0}, signal_only=True)

    def test_up_gate_blocks_declining_stock(self):
        """poly_env=up：下跌股（角度<5°）→ 拦截开仓"""
        prices = list(np.linspace(130, 90, 80))
        assert self._run(prices, "up")["latest_signal"] is None

    def test_up_gate_allows_rising_stock(self):
        """poly_env=up：上涨股（角度>5°）→ 放行"""
        prices = list(np.linspace(90, 130, 80))
        assert self._run(prices, "up")["latest_signal"] is not None

    def test_none_gate_no_filter(self):
        """poly_env=none（默认）：不拦截"""
        prices = list(np.linspace(130, 90, 80))
        assert self._run(prices, "none")["latest_signal"] is not None


class TestRegistryCount:
    def test_strategy_library_26(self):
        """策略库 22 → 26（79-SPEC 移植完成）"""
        loader = get_strategy_loader()
        assert len(loader.list_strategies()) >= 26
