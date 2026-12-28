"""
肯特纳通道策略（Keltner Channel）— 波动率通道突破

参考 tqsdk-strategies 21_keltner_channel：
  中轨 = EMA(收盘, N)；上/下轨 = 中轨 ± mult × ATR(N)
  收盘价上穿下轨→买（原文上穿通道），本项目取「上穿上轨→买、下穿下轨→卖」
  的趋势突破语义（与唐奇安通道呼应）。

类别：波动通道突破；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "肯特纳通道",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"kc_period": 20, "kc_multiplier": 1.5, "min_bars": 25},
    "params_desc": {"kc_period": "通道周期(EMA 与 ATR 共用)",
                    "kc_multiplier": "ATR 倍数(通道宽度)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "收盘上穿 EMA+mult×ATR 上轨买入; 下穿下轨卖出, 波动率通道突破",
}


class Strategy(ABaseStrategy):
    """肯特纳通道策略（Backtrader 原生形态）

    上/下轨 = EMA(close) ± mult × ATR。收盘上穿上轨→买，下穿下轨→卖；
    用前一根轨道值与当前收盘判定穿越。
    """

    params = (
        ("kc_period", 20), ("kc_multiplier", 1.5), ("min_bars", 25),
    )

    def __init__(self):
        self.ema = bt.indicators.EMA(self.data.close, period=self.p.kc_period)
        self.atr = bt.indicators.ATR(self.data, period=self.p.kc_period)

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        close = float(self.data.close[0])
        prev_close = float(self.data.close[-1])
        ema, atr = float(self.ema[0]), float(self.atr[0])
        pema, patr = float(self.ema[-1]), float(self.atr[-1])
        if np.isnan(atr) or np.isnan(patr):
            return
        mult = self.p.kc_multiplier
        upper, lower = ema + mult * atr, ema - mult * atr
        pupper, plower = pema + mult * patr, pema - mult * patr
        if prev_close <= pupper and close > upper:
            self._signal("buy", f"收盘上穿肯特纳上轨 (收盘{close:.2f} > 上轨{upper:.2f})")
        elif prev_close >= plower and close < lower:
            self._signal("sell", f"收盘下穿肯特纳下轨 (收盘{close:.2f} < 下轨{lower:.2f})")
