"""
乖离率策略（bias）单元测试

参考 Backtrader 教学案例"5-乖离率策略.py"：
乖离率 = (收盘价 - SMA) / SMA * 100，下穿超跌阈值买入，上穿超涨阈值卖出。

覆盖 Backtrader 化三步规范：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出信号/成交/BIAS 叠加数据

穿越构造说明（实证验证）：
- 急跌（101→50）下穿 -6 于 68 根、急涨（101→160）上穿 +3 于 63 根
- 缓跌（101→80）下穿 -3（68 根）比 -6（99 根）更早，供参数覆盖测试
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


def _bias_series(prices, bias_period: int = 20) -> np.ndarray:
    """乖离率序列 = (close - SMA) / SMA * 100"""
    close = np.asarray(prices, dtype=float)
    s = indicators.sma(close, period=bias_period)
    return (close - s) / s * 100


def _find_last_cross(prices, kind: str = "buy", bias_period: int = 20,
                     buy_threshold: float = -6.0,
                     sell_threshold: float = 3.0) -> int:
    """找到最后一个乖离率下穿买入阈值/上穿卖出阈值的下标（用于截断到穿越当根）"""
    bias = _bias_series(prices, bias_period)
    for i in range(len(bias) - 1, 0, -1):
        if np.isnan(bias[i]) or np.isnan(bias[i - 1]):
            continue
        if kind == "buy":
            if bias[i - 1] >= buy_threshold and bias[i] < buy_threshold:
                return i
        else:
            if bias[i - 1] <= sell_threshold and bias[i] > sell_threshold:
                return i
    return -1


def _oscillate(n: int = 60) -> list:
    """震荡段：价格交替 100/101，均线约 100.5，乖离率在阈值区间内"""
    return [100 if i % 2 == 0 else 101 for i in range(n)]


def _down_cross() -> list:
    """震荡后急跌（乖离率下穿超跌阈值），构造超跌买入场景"""
    return _oscillate() + list(np.linspace(101, 50, 50))


def _up_cross() -> list:
    """震荡后急涨（乖离率上穿超涨阈值），构造超涨卖出场景"""
    return _oscillate() + list(np.linspace(101, 160, 50))


def _gentle_down() -> list:
    """震荡后缓跌（101→80）：-3 带(68)与 -6 带(99)穿越点分离，供参数覆盖测试"""
    return _oscillate() + list(np.linspace(101, 80, 40))


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def test_backtest_signals(self):
        """回测产出下穿超跌(buy)/上穿超涨(sell)信号 + 成交 + BIAS 叠加数据"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        # 震荡60 → 急跌50(下穿超跌买入) → 急涨160(上穿超涨卖出) 完整周期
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
            "bias", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("bias"),
            meta=loader.get_meta("bias"),
        )

        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert len(result["trades"]) >= 1
        assert "total_return" in result["metrics"]
        assert len(result["nav"]) == n
        # BIAS 叠加数据：百分比序列按 K 线日期对齐，预热期为 None
        bias = result["bias_data"]
        assert bias is not None
        assert bias["period"] == 20
        assert bias["buy_threshold"] == -6.0
        assert bias["sell_threshold"] == 3.0
        assert len(bias["bias"]) == n
        assert bias["bias"][0] is None
        assert bias["bias"][19] is not None

    def test_period_level_param_ignored(self):
        """前端回测把 K 线周期级别作为 params.period 传入，不应覆盖 bias_period 参数

        回归：doBacktest 传 params={'period': btLevel, 'commission': ...}，
        若与策略参数 `period` 重名会被 '1d' 覆盖（boll-band 历史 bug）。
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
            "bias", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("bias"),
            meta=loader.get_meta("bias"),
            params={"period": "1d", "commission": 0.0001},  # 模拟前端 doBacktest
        )

        assert "error" not in result
        assert result["params"]["bias_period"] == 20
        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
