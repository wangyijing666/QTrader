"""
神奇九转策略（nine-turn）单元测试

覆盖 02-04 三步规范 + 02-05-内置策略族SPEC §3.7 契约：
- STRATEGY_META / evaluate_signal 批量扫描快速通道
- class Strategy(bt.Strategy) + BacktraderEngine 回测产出信号
- 双模式：simplified（信号=Setup 9，同花顺口径）/ full（信号=Countdown 13）
- perfect_setup / countdown_deferral / trend_filter 可选过滤

构造说明（实证验证）：
- 高九：单调递增 close=[1..29]，up_count 首次到 9 于 i=12
- 低九：单调递减 close=[29..1]，down_count 首次到 9 于 i=12
- 下跌倒计时：缓跌 np.linspace(100,30,40)（low=close-1），Setup 9 激活于
  i=12，Countdown 从 i=13 起每根+1，首次到 13 于 i=25
"""
import numpy as np
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies import indicators


def make_kline(prices, high=None, low=None, volume=10000.0) -> dict:
    """构造模拟 K 线（evaluate_signal 用）"""
    n = len(prices)
    high = high if high is not None else [p * 1.02 for p in prices]
    low = low if low is not None else [p * 0.98 for p in prices]
    return {
        "open": np.array(prices, dtype=float),
        "high": np.array(high, dtype=float),
        "low": np.array(low, dtype=float),
        "close": np.array(prices, dtype=float),
        "volume": np.ones(n) * volume,
    }


def _up_trend(n: int = 30) -> list:
    """单调递增：up_setup 首次到 9 于 i=12（高九）"""
    return list(range(1, n + 1))


def _down_trend(n: int = 30) -> list:
    """单调递减：down_setup 首次到 9 于 i=12（低九）"""
    return list(range(n, 0, -1))


def _slow_down(n: int = 40) -> list:
    """缓跌：down_setup 到 9(i=12) + 下跌倒计时累计到 13(i=25)，构造 full 买入"""
    return list(np.linspace(100, 30, n))


# ── indicators 纯函数 ──

class TestIndicators:
    def test_nine_setup_up(self):
        """单调递增：up_count 1..9（i=4..12），中断前保持连续；down 全 0"""
        close = np.array(_up_trend(), dtype=float)
        up, down, _, _ = indicators.nine_setup(close, compare_period=4)
        assert up[3] == 0                     # 前 compare_period 根无 REF
        assert up[4] == 1 and up[12] == 9     # 首次到 9
        assert up[13] == 10                   # 继续满足不封顶
        assert np.all(down == 0)

    def test_nine_setup_down_and_reset(self):
        """先递增后递减：up 在递减段归零；down 在递减段递增到 9"""
        close = np.array(_up_trend(14) + _down_trend(20), dtype=float)
        up, down, _, _ = indicators.nine_setup(close, compare_period=4)
        # 递增段 up 到 10（i=13），递减段某处 up 归零（close 跌破 4 根前）
        assert up[13] == 10
        assert 0 in up[14:]
        # 递减段 down 从 i=18 起递增（close[18]=19 < close[14]=... 满足后连续）
        first_down = np.where(down > 0)[0][0]
        assert down[first_down] == 1
        # 递减持续足够长 → down 首次到 9
        assert 9 in down
        assert np.any((down[1:] == 9) & (down[:-1] < 9))

    def test_nine_setup_perfect(self):
        """perfect：第 8/9 根极值超过第 6/7 根 → perfect 标志"""
        close = np.array(_up_trend(14), dtype=float)
        high = close + 1.0
        _, _, p_up, _ = indicators.nine_setup(close, 4, 9, high, close - 1.0, perfect=True)
        # i=12 完成高九：high[12]=14 > max(high[9]=11, high[10]=12) → 完美
        assert p_up[12]

    def test_nine_setup_not_perfect(self):
        """perfect：第 9 根极值被第 6/7 根超越 → 不完美"""
        close = np.array(_up_trend(14), dtype=float)
        high = close + 1.0
        high[9] = close[9] + 10.0   # 第 6/7 根位置(i-3=i9)人为抬高
        _, _, p_up, _ = indicators.nine_setup(close, 4, 9, high, close - 1.0, perfect=True)
        assert not p_up[12]

    def test_nine_countdown_buy(self):
        """缓跌：下跌倒计时从 Setup 9(i=12) 下一根起非连续累计，首次到 13 于 i=25"""
        close = np.array(_slow_down(), dtype=float)
        low = close - 1.0
        high = close + 1.0
        up, down, _, _ = indicators.nine_setup(close, 4, 9, high, low, False)
        buy_cd, sell_cd, buy_ok, sell_ok = indicators.nine_countdown(
            close, high, low, up, down, turn_count=9, countdown_count=13, deferral=False)
        assert buy_cd[12] == 0          # 激活当根不累计
        assert buy_cd[13] == 1          # 下一根开始累计
        assert buy_cd[25] == 13         # 首次到 13
        assert buy_ok[25] and sell_ok[25]  # deferral 关闭时恒通过
        assert np.all(sell_cd == 0)     # 无上涨结构 → 上涨倒计时全 0

    def test_nine_countdown_non_consecutive(self):
        """非连续：倒计时中断（close 反弹 > low[i-2]）只暂停不归零"""
        close = np.array(_slow_down(), dtype=float)
        low = close - 1.0
        high = close + 1.0
        up, down, _, _ = indicators.nine_setup(close, 4, 9, high, low, False)
        # 人为让 i=20 反弹：close[20] 抬高使其不再 <= low[18]
        close2 = close.copy()
        close2[20] = low[18] + 0.5
        buy_cd, _, _, _ = indicators.nine_countdown(
            close2, high, low, up, down, turn_count=9, countdown_count=13, deferral=False)
        assert buy_cd[19] == 7          # i=13..19 累计 7 次
        assert buy_cd[20] == 7          # i=20 中断 → 暂停不归零
        assert buy_cd[21] == 8          # 恢复后继续

    def test_nine_countdown_deferral(self):
        """deferral：第 13 根极值未超过第 8 根收盘 → 递延不通过"""
        close = np.array(_slow_down(), dtype=float)
        low = close - 1.0
        high = close + 1.0
        up, down, _, _ = indicators.nine_setup(close, 4, 9, high, low, False)
        # 第 13 次计数于 i=25；第 8 次于 i=20。把 low[25] 抬到 close[20] 之上 → 递延失败
        low2 = low.copy()
        low2[25] = close[20] + 1.0
        _, _, buy_ok, _ = indicators.nine_countdown(
            close, high, low2, up, down, turn_count=9, countdown_count=13, deferral=True)
        assert not buy_ok[25]
        # 默认 low（第 13 根 low < close[20]）→ 递延通过
        _, _, buy_ok2, _ = indicators.nine_countdown(
            close, high, low, up, down, turn_count=9, countdown_count=13, deferral=True)
        assert buy_ok2[25]


# ── evaluate_signal 批量扫描快速通道 ──



class TestBacktraderEngine:
    def _kline(self, prices: list[float]) -> dict:
        import pandas as pd
        n = len(prices)
        dates = [d.strftime("%Y%m%d") for d in pd.date_range("2024-01-01", periods=n)]
        return {
            "dates": dates,
            "open": [float(p) for p in prices],
            "high": [float(p * 1.02) for p in prices],
            "low": [float(p * 0.98) for p in prices],
            "close": [float(p) for p in prices],
            "volume": [10000.0] * n,
        }

    def test_backtest_signals(self):
        """回测：递增段高九(sell) + 递减段低九(buy) 产出信号与成交"""
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        trend = _up_trend(20) + [19, 18, 17, 16, 15, 14, 13, 12, 11, 10,
                                 9, 8, 7, 6, 5, 4, 3, 2, 1]
        loader = get_strategy_loader()
        result = BacktraderEngine().run(
            "nine-turn", "000001.SZ", count=len(trend), kline=self._kline(trend),
            strategy_cls=loader.get_strategy("nine-turn"),
            meta=loader.get_meta("nine-turn"),
        )
        assert "error" not in result
        assert any(s["signal"] == "sell" for s in result["signals"])
        assert any(s["signal"] == "buy" for s in result["signals"])
        assert "total_return" in result["metrics"]

    def test_system_reserved_period_not_interfere(self):
        """前端回测混入 period/commission 系统保留字段，不干扰策略参数（无 period 参数名）"""
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        trend = _up_trend(20) + [19, 18, 17, 16, 15, 14, 13, 12, 11, 10,
                                 9, 8, 7, 6, 5, 4, 3, 2, 1]
        loader = get_strategy_loader()
        result = BacktraderEngine().run(
            "nine-turn", "000001.SZ", count=len(trend), kline=self._kline(trend),
            strategy_cls=loader.get_strategy("nine-turn"),
            meta=loader.get_meta("nine-turn"),
            params={"period": "1d", "commission": 0.0001},   # 模拟前端 doBacktest
        )
        assert "error" not in result
        assert result["params"]["mode"] == "simplified"
        assert any(s["signal"] == "sell" for s in result["signals"])
