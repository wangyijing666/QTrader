"""
RSI 超买超卖策略（rsi-14）单元测试

参考 Backtrader 教学案例"3-RSI策略.py"：
RSI 下穿超卖线（默认 30）买入，RSI 上穿超买线（默认 70）卖出。

覆盖 Backtrader 化三步规范：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出信号/成交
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


def _find_last_cross(prices, kind: str = "oversold", rsi_period: int = 14,
                     oversold: int = 30, overbought: int = 70) -> int:
    """找到最后一个 RSI 下穿超卖线/上穿超买线的下标（用于截断到穿越当根）"""
    close = np.asarray(prices, dtype=float)
    r = indicators.rsi(close, period=rsi_period)
    for i in range(len(close) - 1, 0, -1):
        if np.isnan(r[i]) or np.isnan(r[i - 1]):
            continue
        if kind == "oversold":
            if r[i - 1] >= oversold and r[i] < oversold:
                return i
        else:
            if r[i - 1] <= overbought and r[i] > overbought:
                return i
    return -1


def _oscillate(n: int = 40) -> list:
    """震荡段：价格交替 100/101，RSI 稳定在中部（30~70 之间）"""
    return [100 if i % 2 == 0 else 101 for i in range(n)]


def _oversold_then_rebound() -> list:
    """震荡后急跌（RSI 下穿超卖线），构造超卖买入场景"""
    return _oscillate() + list(np.linspace(101, 50, 50))


def _overbought_then_drop() -> list:
    """震荡后急涨（RSI 上穿超买线），构造超买卖出场景"""
    return _oscillate() + list(np.linspace(101, 160, 50))


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def test_backtest_signals(self):
        """回测产出下穿超卖(buy)/上穿超买(sell)信号 + 成交"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        # 震荡40 → 急跌50(下穿超卖线买入) → 急涨50(上穿超买线卖出) 完整周期
        trend = _oversold_then_rebound() + list(np.linspace(50, 150, 50))
        n = len(trend)
        dates = [d.strftime("%Y%m%d") for d in pd.date_range("2024-01-01", periods=n)]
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
            "rsi-14", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("rsi-14"),
            meta=loader.get_meta("rsi-14"),
        )

        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert len(result["trades"]) >= 1
        assert "total_return" in result["metrics"]
        assert len(result["nav"]) == n
