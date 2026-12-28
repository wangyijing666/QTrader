"""
双均线策略（MA 金叉/死叉）— 趋势跟踪

参考 Backtrader 教学案例"1-双均线策略.py"：
  快线(默认 MA10)上穿慢线(默认 MA30) → 金叉买入
  快线(默认 MA10)下穿慢线(默认 MA30) → 死叉卖出

类别：趋势跟踪；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，CrossOver 判断金叉/死叉，
  signal_only 双用途（回测记录 bt_signals / 信号评估存 latest_signal）
"""
import backtrader as bt
from typing import Optional

from .indicators import sma
from .base import ABaseStrategy

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "双均线金叉死叉",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"fast": 10, "slow": 30, "min_bars": 30},
    "params_desc": {"fast": "快线周期(MA)", "slow": "慢线周期(MA)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "快线上穿慢线(金叉)买入; 快线下穿慢线(死叉)卖出, 趋势跟踪",
}


class Strategy(ABaseStrategy):
    """双均线金叉/死叉策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：CrossOver 在快线上穿慢线当根为 +1、
    下穿当根为 -1，产生 buy/sell 信号写入 bt_signals（回测撮合用）
    或 latest_signal（signal_only 信号评估用）。
    """

    params = (
        ("fast", 10), ("slow", 30), ("min_bars", 30),
    )

    def __init__(self):
        self.ma_fast = bt.indicators.SMA(self.data.close, period=self.p.fast)
        self.ma_slow = bt.indicators.SMA(self.data.close, period=self.p.slow)
        self.crossover = bt.indicators.CrossOver(self.ma_fast, self.ma_slow)

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        # 金叉：快线上穿慢线
        if self.crossover[0] > 0:
            self._signal(
                "buy",
                f"快线MA{self.p.fast}上穿慢线MA{self.p.slow} 金叉 "
                f"(MA{self.p.fast}={self.ma_fast[0]:.2f} > "
                f"MA{self.p.slow}={self.ma_slow[0]:.2f})",
            )
        # 死叉：快线下穿慢线
        elif self.crossover[0] < 0:
            self._signal(
                "sell",
                f"快线MA{self.p.fast}下穿慢线MA{self.p.slow} 死叉 "
                f"(MA{self.p.fast}={self.ma_fast[0]:.2f} < "
                f"MA{self.p.slow}={self.ma_slow[0]:.2f})",
            )
