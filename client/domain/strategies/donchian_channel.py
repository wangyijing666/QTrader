"""
唐奇安通道突破策略（Donchian Channel）— 趋势突破

参考经典「海龟交易法则」的唐奇安通道突破系统（tqsdk-strategies
15_donchian_channel / 掘金量化经典策略）：
  收盘价上穿前 N 日最高价 → 突破买入
  收盘价跌破前 M 日最低价 → 跌破卖出

通道取「前一根」的 N 日极值判定，不含当前 bar，规避前视偏差。

类别：趋势突破；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "唐奇安通道突破",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"entry_period": 20, "exit_period": 10, "min_bars": 25},
    "params_desc": {"entry_period": "入场通道周期(上轨=前N日最高价)",
                    "exit_period": "出场通道周期(下轨=前M日最低价)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "收盘上穿前N日最高价买入; 收盘跌破前M日最低价卖出, 唐奇安通道趋势突破",
}


class Strategy(ABaseStrategy):
    """唐奇安通道突破策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：收盘价上穿前 entry_period 日最高价（上轨）→ 买；
    跌破前 exit_period 日最低价（下轨）→ 卖。通道取前一根极值，无前视。
    """

    params = (
        ("entry_period", 20), ("exit_period", 10), ("min_bars", 25),
    )

    def __init__(self):
        self.upper = bt.indicators.Highest(self.data.high, period=self.p.entry_period)
        self.lower = bt.indicators.Lowest(self.data.low, period=self.p.exit_period)

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        close = float(self.data.close[0])
        prev_close = float(self.data.close[-1])
        up = float(self.upper[-1])      # 前一根的 N 日最高（不含当前 bar）
        low = float(self.lower[-1])     # 前一根的 M 日最低
        if np.isnan(up) or np.isnan(low):
            return
        if prev_close <= up and close > up:
            self._signal("buy", f"收盘上穿唐奇安上轨{self.p.entry_period}日 "
                                f"(收盘{close:.2f} > 上轨{up:.2f})")
        elif prev_close >= low and close < low:
            self._signal("sell", f"收盘跌破唐奇安下轨{self.p.exit_period}日 "
                                 f"(收盘{close:.2f} < 下轨{low:.2f})")
