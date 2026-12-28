"""
动量策略（momentum）单元测试

参考 Backtrader 教学案例"6-动量策略.py"：
ROC（N 日变化率）上穿买入阈值买入，下穿负卖出阈值卖出（趋势跟踪）。

覆盖 Backtrader 化三步规范：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出信号/成交/ROC 叠加数据

穿越构造说明（实证验证）：
- 急涨（101→160）ROC 上穿 +5 于 64 根、急跌（101→50）下穿 -5 于 65 根
- 缓涨（101→140）上穿 +2（62 根）比 +5（66 根）更早，供参数覆盖测试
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


def _find_last_cross(prices, kind: str = "buy", period: int = 20,
                     buy_threshold: float = 5.0,
                     sell_threshold: float = 5.0) -> int:
    """找到最后一个 ROC 上穿买入阈值/下穿负卖出阈值的下标（用于截断到穿越当根）"""
    close = np.asarray(prices, dtype=float)
    r = indicators.roc(close, period=period)
    for i in range(len(r) - 1, 0, -1):
        if np.isnan(r[i]) or np.isnan(r[i - 1]):
            continue
        if kind == "buy":
            if r[i - 1] <= buy_threshold and r[i] > buy_threshold:
                return i
        else:
            if r[i - 1] >= -sell_threshold and r[i] < -sell_threshold:
                return i
    return -1


def _oscillate(n: int = 60) -> list:
    """震荡段：价格交替 100/101，ROC 约 0，停留在阈值区间内"""
    return [100 if i % 2 == 0 else 101 for i in range(n)]


def _up_cross() -> list:
    """震荡后急涨（ROC 上穿买入阈值），构造动量上穿买入场景"""
    return _oscillate() + list(np.linspace(101, 160, 50))


def _down_cross() -> list:
    """震荡后急跌（ROC 下穿负卖出阈值），构造动量下穿卖出场景"""
    return _oscillate() + list(np.linspace(101, 50, 50))


def _gentle_up() -> list:
    """震荡后缓涨（101→140）：上穿 +2(62) 比 +5(66) 更早，供参数覆盖测试"""
    return _oscillate() + list(np.linspace(101, 140, 40))


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def test_backtest_signals(self):
        """回测产出上穿买入(buy)/下穿卖出(sell)信号 + 成交 + ROC 叠加数据"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        # 震荡60 → 急涨160(上穿买入) → 急跌60(下穿卖出) 完整周期
        trend = _up_cross() + list(np.linspace(160, 60, 50))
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
            "momentum", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("momentum"),
            meta=loader.get_meta("momentum"),
        )

        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert len(result["trades"]) >= 1
        assert "total_return" in result["metrics"]
        assert len(result["nav"]) == n
        # ROC 叠加数据：百分比序列按 K 线日期对齐，预热期为 None
        roc_data = result["roc_data"]
        assert roc_data is not None
        assert roc_data["period"] == 20
        assert roc_data["buy_threshold"] == 5.0
        assert roc_data["sell_threshold"] == 5.0
        assert len(roc_data["roc"]) == n
        assert roc_data["roc"][0] is None
        assert roc_data["roc"][20] is not None

    def test_period_level_param_ignored(self):
        """前端回测把 K 线周期级别作为 params.period 传入，不应覆盖 momentum_period 参数

        回归：doBacktest 传 params={'period': btLevel, 'commission': ...}，
        若与策略参数 `period` 重名会被 '1d' 覆盖（boll-band 历史 bug）。
        """
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        trend = _up_cross() + list(np.linspace(160, 60, 50))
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
            "momentum", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("momentum"),
            meta=loader.get_meta("momentum"),
            params={"period": "1d", "commission": 0.0001},  # 模拟前端 doBacktest
        )

        assert "error" not in result
        assert result["params"]["momentum_period"] == 20
        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
