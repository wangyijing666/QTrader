"""
CCI 顺势指标策略（Commodity Channel Index）— 摆动/趋势

参考 tqsdk-strategies 08_cci_breakout：
  CCI 上穿 +100 → 买入（趋势转强）
  CCI 下穿 −100 → 卖出（趋势转弱）

CCI = (典型价 − MA(典型价)) / (0.015 × 平均绝对偏差)。
用 backtrader CommodityChannelIndex 计算，穿越事件驱动。

类别：摆动/趋势；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "CCI 顺势指标",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"cci_period": 14, "overbought": 100.0, "oversold": -100.0,
               "min_bars": 20},
    "params_desc": {"cci_period": "CCI 周期", "overbought": "超买阈值(上穿买入)",
                    "oversold": "超卖阈值(下穿卖出)", "min_bars": "最小所需 K 线数"},
    "logic": "CCI上穿+100买入; CCI下穿-100卖出, 顺势指标突破",
}


class Strategy(ABaseStrategy):
    """CCI 顺势指标策略（Backtrader 原生形态）

    CCI 上穿 +100 → 买；下穿 −100 → 卖。
    """

    params = (
        ("cci_period", 14), ("overbought", 100.0), ("oversold", -100.0),
        ("min_bars", 20),
    )

    def __init__(self):
        self.cci = bt.indicators.CommodityChannelIndex(
            self.data, period=self.p.cci_period)

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        c, pc = float(self.cci[0]), float(self.cci[-1])
        if np.isnan(c) or np.isnan(pc):
            return
        if pc <= self.p.overbought and c > self.p.overbought:
            self._signal("buy", f"CCI上穿+{self.p.overbought:.0f} (CCI={c:.1f})")
        elif pc >= self.p.oversold and c < self.p.oversold:
            self._signal("sell", f"CCI下穿{self.p.oversold:.0f} (CCI={c:.1f})")
