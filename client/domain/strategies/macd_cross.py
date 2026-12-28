"""
MACD 金叉死叉策略（MACD 交叉）— 趋势跟踪

参考 Backtrader 教学案例"2-MACD策略.py"：
  DIF 上穿 DEA → 金叉买入
  DIF 下穿 DEA → 死叉卖出

类别：趋势跟踪；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，MACD + CrossOver
  判断金叉/死叉，signal_only 双用途（回测记录 bt_signals / 信号评估存 latest_signal）
"""
import backtrader as bt
from typing import Optional

from .indicators import macd
from .base import ABaseStrategy

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "MACD 金叉死叉",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "min_bars": 35},
    "params_desc": {"macd_fast": "MACD 快线周期", "macd_slow": "MACD 慢线周期",
                    "macd_signal": "MACD 信号线周期", "min_bars": "最小所需 K 线数"},
    "logic": "DIF上穿DEA(金叉)买入; DIF下穿DEA(死叉)卖出, 趋势跟踪",
}


class Strategy(ABaseStrategy):
    """MACD 金叉死叉策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：bt.indicators.CrossOver(MACD.macd, MACD.signal)
    在 DIF 上穿 DEA 当根为 +1、下穿当根为 -1，产生 buy/sell 信号写入
    bt_signals（回测撮合用）或 latest_signal（signal_only 信号评估用）。
    """

    params = (
        ("macd_fast", 12), ("macd_slow", 26), ("macd_signal", 9),
        ("min_bars", 35),
    )

    def __init__(self):
        self.macd = bt.indicators.MACD(
            self.data.close,
            period_me1=self.p.macd_fast,
            period_me2=self.p.macd_slow,
            period_signal=self.p.macd_signal,
        )
        self.crossover = bt.indicators.CrossOver(self.macd.macd, self.macd.signal)

    def _next_logic(self):
        # 预热：DEA 最早在 macd_slow + macd_signal - 1（默认 34）根出现，
        # min_bars 默认 35 保证 DIF/DEA 已就绪，规避 NaN 误判
        if len(self) < self.p.min_bars:
            return
        # 金叉：DIF 上穿 DEA
        if self.crossover[0] > 0:
            self._signal(
                "buy",
                f"DIF上穿DEA 金叉 (DIF={self.macd.macd[0]:.4f} > "
                f"DEA={self.macd.signal[0]:.4f})",
            )
        # 死叉：DIF 下穿 DEA
        elif self.crossover[0] < 0:
            self._signal(
                "sell",
                f"DIF下穿DEA 死叉 (DIF={self.macd.macd[0]:.4f} < "
                f"DEA={self.macd.signal[0]:.4f})",
            )
