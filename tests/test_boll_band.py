"""
布林带策略（boll-band）单元测试

参考 Backtrader 教学案例"4-布林带策略.py"：
收盘价下穿布林下轨买入，收盘价上穿布林上轨卖出（波动率均值回归）。

覆盖 Backtrader 化三步规范：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出信号/成交/BOLL 叠加数据

穿越构造说明（实证验证）：
- 陡跌（101→50）会在同一根同时穿越 1.5 与 2.0 带宽下轨，故参数覆盖测试
  用缓跌（101→80）数据，使 1.5 带（63）与 2.0 带（64）穿越点分离。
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


def _find_last_cross(prices, kind: str = "lower", period: int = 20,
                     devfactor: float = 2.0) -> int:
    """找到最后一个收盘价下穿下轨/上穿上轨的下标（用于截断到穿越当根）"""
    close = np.asarray(prices, dtype=float)
    _, upper, lower = indicators.bollinger(close, period=period, num_std=devfactor)
    for i in range(len(close) - 1, 0, -1):
        if np.isnan(lower[i]) or np.isnan(lower[i - 1]) \
                or np.isnan(upper[i]) or np.isnan(upper[i - 1]):
            continue
        if kind == "lower":
            if close[i - 1] >= lower[i - 1] and close[i] < lower[i]:
                return i
        else:
            if close[i - 1] <= upper[i - 1] and close[i] > upper[i]:
                return i
    return -1


def _oscillate(n: int = 60) -> list:
    """震荡段：价格交替 100/101，布林带收紧，价格停留在带内"""
    return [100 if i % 2 == 0 else 101 for i in range(n)]


def _down_cross() -> list:
    """震荡后急跌（收盘价下穿布林下轨），构造触下轨买入场景"""
    return _oscillate() + list(np.linspace(101, 50, 50))


def _up_cross() -> list:
    """震荡后急涨（收盘价上穿布林上轨），构造触上轨卖出场景"""
    return _oscillate() + list(np.linspace(101, 160, 50))


def _gentle_down() -> list:
    """震荡后缓跌（101→80）：1.5 带(63)与 2.0 带(64)穿越点分离，供参数覆盖测试"""
    return _oscillate() + list(np.linspace(101, 80, 40))


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def test_backtest_signals(self):
        """回测产出下穿下轨(buy)/上穿上轨(sell)信号 + 成交 + BOLL 叠加数据"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        # 震荡60 → 急跌50(下穿下轨买入) → 急涨160(上穿上轨卖出) 完整周期
        trend = _down_cross() + list(np.linspace(50, 160, 50))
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
            "boll-band", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("boll-band"),
            meta=loader.get_meta("boll-band"),
        )

        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert len(result["trades"]) >= 1
        assert "total_return" in result["metrics"]
        assert len(result["nav"]) == n
        # BOLL 叠加数据：三线按 K 线日期对齐，预热期为 None
        boll = result["boll_data"]
        assert boll is not None
        assert boll["period"] == 20
        assert boll["devfactor"] == 2.0
        assert len(boll["mid"]) == n and len(boll["upper"]) == n and len(boll["lower"]) == n
        assert boll["mid"][0] is None
        assert boll["mid"][19] is not None

    def test_period_level_param_ignored(self):
        """前端回测把 K 线周期级别作为 params.period 传入，不应覆盖 boll_period 参数

        回归：doBacktest 传 params={'period': btLevel, 'commission': ...}，
        若与策略参数 `period` 重名会被 '1d' 覆盖，BollingerBands(period='1d')
        报 unsupported operand type(s) for -: 'str' and 'int'。
        """
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        trend = _down_cross() + list(np.linspace(50, 160, 50))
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
            "boll-band", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("boll-band"),
            meta=loader.get_meta("boll-band"),
            params={"period": "1d", "commission": 0.0001},  # 模拟前端 doBacktest
        )

        assert "error" not in result
        assert result["params"]["boll_period"] == 20
        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
