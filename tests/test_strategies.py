"""
测试技术指标和分时做T策略（Backtrader 化形态：evaluate_signal）
"""
import numpy as np
import pytest

pytestmark = pytest.mark.unit
from client.domain.strategies import indicators


def make_kline(prices: list[float]) -> dict:
    """构造模拟 K 线数据"""
    n = len(prices)
    return {
        "open": np.array(prices),
        "high": np.array([p * 1.02 for p in prices]),
        "low": np.array([p * 0.98 for p in prices]),
        "close": np.array(prices),
        "volume": np.ones(n) * 10000,
        "amount": np.ones(n) * 1000000,
    }


# ── 技术指标测试 ──

class TestIndicators:
    def test_sma(self):
        data = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        result = indicators.sma(data, 3)
        assert np.isnan(result[0]) and np.isnan(result[1])
        assert result[2] == 2.0
        assert result[9] == 9.0

    def test_ema_order(self):
        data = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        result = indicators.ema(data, 3)
        assert not np.isnan(result[-1])
        assert result[-1] > result[-2]

    def test_ema_mid_nan_not_poisoning(self):
        """RH4：EMA 中段 NaN（停牌缺口）不再传染——用前值前向填充，后续值全部有效"""
        data = np.array([1.0, 2.0, 3.0, np.nan, 5.0, 6.0, 7.0, 8.0])
        result = indicators.ema(data, 3)
        # NaN 之后的所有值都应有效（前向填充，而非 NaN 传染）
        assert not np.isnan(result[3]) and not np.isnan(result[4])
        assert not np.isnan(result[-1])
        # NaN 处为前值，后续从 5 开始正常递推
        assert result[3] == result[2]

    def test_macd_shape(self):
        data = np.sin(np.linspace(0, 6.28, 100)) + 100
        dif, dea, hist = indicators.macd(data)
        assert len(dif) == 100
        assert len(dea) == 100
        assert len(hist) == 100

    def test_rsi(self):
        data = np.arange(1, 30, dtype=float)
        rsi = indicators.rsi(data, 5)
        assert rsi[-1] > 50

    def test_bollinger(self):
        data = np.sin(np.linspace(0, 6.28, 50)) * 10 + 100
        mid, up, low = indicators.bollinger(data, 10)
        assert np.nanmax(up) > np.nanmax(mid)
        assert np.nanmin(low) < np.nanmin(mid)

    def test_atr(self):
        high = np.ones(20) * 11
        low = np.ones(20) * 9
        close = np.ones(20) * 10
        result = indicators.atr(high, low, close, 5)
        assert not np.isnan(result[-1])
        assert result[-1] == 2.0

    def test_adx(self):
        n = 50
        close = np.arange(n, dtype=float) + 100
        high = close + 2
        low = close - 2
        pdi, mdi, adx = indicators.adx(high, low, close, 5)
        assert not np.isnan(adx[-1])

    def test_rsi_short_data_all_nan(self):
        """L1：数据不足（len ≤ period）时 RSI 返回全 NaN，不越界"""
        data = np.arange(10, dtype=float)
        r = indicators.rsi(data, 14)
        assert np.all(np.isnan(r))


# ── M2 参数校验：非法参数返回 hold + reason，不崩溃 ──







class TestRollingWindowDebounce:
    """H2 滚动窗口去重：绝对 bar 下标在固定长度窗口下恒定会锁死，改用 trade_date 键"""

    def test_bars_since_last_in_window(self):
        from client.domain.strategies.intraday_t import _bars_since_last
        td = np.array(["20260729093000", "20260729093100", "20260729093200",
                       "20260729093300", "20260729093400"], dtype=str)
        assert _bars_since_last(td, "20260729093100") == 3
        assert _bars_since_last(td, "20260729093400") == 0

    def test_bars_since_last_out_of_window(self):
        from client.domain.strategies.intraday_t import _bars_since_last
        td = np.array(["20260729093000", "20260729093100"], dtype=str)
        assert _bars_since_last(td, "20260728093000") >= 10 ** 6

    def test_rolling_window_uses_date_key_not_absolute_index(self):
        """H2：记录 trade_date 而非绝对下标，滚动窗口下不锁死"""
        from client.domain.strategies.intraday_t import _bars_since_last
        n = 55
        base_dates = [f"20260729{(9 + i // 60) * 100 + 30 + i % 60:06d}" for i in range(n)]
        debounce = 15
        shifted_dates = [f"20260729{(9 + (i + debounce) // 60) * 100 + 30 + (i + debounce) % 60:06d}" for i in range(n)]
        assert _bars_since_last(np.array(shifted_dates, dtype=str), base_dates[-1]) >= debounce
