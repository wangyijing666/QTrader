"""
双均线策略（ma-crossover）单元测试

参考 Backtrader 教学案例"1-双均线策略.py"：
快线(默认 MA10)上穿慢线(默认 MA30) 买入，快线下穿慢线 卖出。

覆盖 Backtrader 化三步规范：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出 ma_data 叠加数据
"""
import numpy as np
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies import indicators


def make_kline(prices: list[float]) -> dict:
    """构造模拟日 K 线（evaluate_signal 用）"""
    n = len(prices)
    return {
        "open": np.array(prices, dtype=float),
        "high": np.array([p * 1.02 for p in prices], dtype=float),
        "low": np.array([p * 0.98 for p in prices], dtype=float),
        "close": np.array(prices, dtype=float),
        "volume": np.ones(n) * 10000,
    }


def _find_last_cross(prices: np.ndarray, kind: str = "golden",
                     fast_p: int = 10, slow_p: int = 30) -> int:
    """找到最后一个金叉/死叉所在下标（用于把数据截断到交叉当根）"""
    close_a = np.asarray(prices, dtype=float)
    f = indicators.sma(close_a, fast_p)
    s = indicators.sma(close_a, slow_p)
    for i in range(len(close_a) - 1, 0, -1):
        if np.isnan(f[i]) or np.isnan(s[i]) or np.isnan(f[i - 1]) or np.isnan(s[i - 1]):
            continue
        if kind == "golden":
            if f[i - 1] <= s[i - 1] and f[i] > s[i]:
                return i
        else:
            if f[i - 1] >= s[i - 1] and f[i] < s[i]:
                return i
    return -1


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def test_backtest_signals_and_ma_data(self):
        """回测产出金叉/死叉信号 + ma_data 快慢线叠加数据"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        # 下跌→急涨(底部金叉)→再跌(顶部死叉) 完整周期
        trend = np.concatenate([np.linspace(120, 80, 40),
                                np.linspace(80, 130, 50),
                                np.linspace(130, 90, 40)])
        n = len(trend)
        dates = [d.strftime("%Y%m%d") for d in pd.date_range("2024-01-01", periods=n)]
        # close 用 list（与数据源 get_kline 返回格式一致，兼容引擎既有校验）
        kline = {
            "dates": dates,
            "open": [float(p) for p in trend],
            "high": [float(p * 1.02) for p in trend],
            "low": [float(p * 0.98) for p in trend],
            "close": [float(p) for p in trend],
            "volume": [10000.0] * n,
        }

        loader = get_strategy_loader()
        result = BacktraderEngine().run(
            "ma-crossover", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("ma-crossover"),
            meta=loader.get_meta("ma-crossover"),
        )

        assert result["ma_data"] is not None
        assert result["ma_data"]["fast_period"] == 10
        assert result["ma_data"]["slow_period"] == 30
        assert len(result["ma_data"]["fast"]) == n
        assert len(result["ma_data"]["slow"]) == n
        # 前 slow-1 根慢线为 None（SMA 预热）
        assert result["ma_data"]["slow"][:29] == [None] * 29
        # 上涨段有金叉、下跌段有死叉
        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert len(result["trades"]) >= 1
        assert "total_return" in result["metrics"]
        assert len(result["nav"]) == n
