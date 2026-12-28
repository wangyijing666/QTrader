"""
威廉指标策略（Williams %R）— 摆动超买超卖

参考 tqsdk-strategies 19_williams_r：
  %R 上穿超卖线（−80）→ 买入（价格由区间底部回升）
  %R 下穿超买线（−20）→ 卖出（价格自区间顶部回落）

%R = (N 日最高 − 收盘) / (N 日最高 − N 日最低) × ( −100 )，取值 [−100, 0]。
用 backtrader WilliamsR 计算，穿越事件驱动。

类别：摆动反转；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "威廉指标 %R",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"wr_period": 14, "oversold": -80.0, "overbought": -20.0,
               "min_bars": 20},
    "params_desc": {"wr_period": "威廉 %R 周期", "oversold": "超卖线(上穿买入)",
                    "overbought": "超买线(下穿卖出)", "min_bars": "最小所需 K 线数"},
    "logic": "%R上穿超卖线(-80)买入; 下穿超买线(-20)卖出, 威廉指标摆动",
}


class Strategy(ABaseStrategy):
    """威廉指标 %R 策略（Backtrader 原生形态）

    %R 上穿超卖线（默认 −80）→ 买；下穿超买线（默认 −20）→ 卖。
    """

    params = (
        ("wr_period", 14), ("oversold", -80.0), ("overbought", -20.0),
        ("min_bars", 20),
    )

    def __init__(self):
        self.wr = bt.indicators.WilliamsR(self.data, period=self.p.wr_period)

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        w, pw = float(self.wr[0]), float(self.wr[-1])
        if np.isnan(w) or np.isnan(pw):
            return
        if pw <= self.p.oversold and w > self.p.oversold:
            self._signal("buy", f"%R上穿超卖线{self.p.oversold:.0f} (%R={w:.1f})")
        elif pw >= self.p.overbought and w < self.p.overbought:
            self._signal("sell", f"%R下穿超买线{self.p.overbought:.0f} (%R={w:.1f})")
