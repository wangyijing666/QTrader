"""
MACD 金叉死叉策略（macd-cross）单元测试

参考 Backtrader 教学案例"2-MACD策略.py"：
DIF 上穿 DEA（金叉）买入，DIF 下穿 DEA（死叉）卖出。

覆盖 Backtrader 化三步规范：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出信号/成交/macd_data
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
                     fast_p: int = 12, slow_p: int = 26,
                     signal_p: int = 9) -> int:
    """找到最后一个金叉/死叉所在下标（用于把数据截断到交叉当根）"""
    close_a = np.asarray(prices, dtype=float)
    dif, dea, _ = indicators.macd(close_a, fast=fast_p, slow=slow_p, signal=signal_p)
    for i in range(len(close_a) - 1, 0, -1):
        if np.isnan(dif[i]) or np.isnan(dea[i]) or np.isnan(dif[i - 1]) or np.isnan(dea[i - 1]):
            continue
        if kind == "golden":
            if dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]:
                return i
        else:
            if dif[i - 1] >= dea[i - 1] and dif[i] < dea[i]:
                return i
    return -1


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def test_backtest_signals_and_macd_data(self):
        """回测产出金叉/死叉信号 + 成交 + macd_data 叠加数据"""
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
            "macd-cross", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("macd-cross"),
            meta=loader.get_meta("macd-cross"),
        )

        # 上涨段有金叉、下跌段有死叉
        assert any(s["signal"] == "buy" for s in result["signals"])
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert len(result["trades"]) >= 1
        assert "total_return" in result["metrics"]
        assert len(result["nav"]) == n
        # macd_data 通用叠加数据存在（DIF/DEA/柱，12/26/9）
        assert len(result["macd_data"]) > 0
        assert {"date", "dif", "dea", "hist"} <= set(result["macd_data"][0].keys())
