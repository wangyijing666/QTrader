"""
VWAP 突破策略（Volume Weighted Average Price Breakout）— 日内突破

参考 tqsdk-strategies 34_vwap_breakout：
  日内累计 VWAP = Σ(价×量) / Σ量
  价格上穿 VWAP → 买入（价格由弱势转强）
  价格下穿 VWAP → 卖出（价格由强势转弱）

类别：日内趋势突破；评价周期：1 分钟。

实现形态：当日累计量价在日期翻转时重置；上/下穿用「前一根是否在 VWAP 上方」
状态判定。不做尾盘强制平仓（A 股 T+1）。遵循 02-04 三步规范。
"""
import backtrader as bt
from typing import Optional

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "VWAP 突破",
    "category": "indicator",
    "timeframe": "1m",
    "params": {"min_bars": 35},
    "params_desc": {"min_bars": "最小所需 K 线数"},
    "logic": "日内价格上穿累计VWAP买入; 下穿VWAP卖出, 日内均价突破",
}


class Strategy(ABaseStrategy):
    """VWAP 突破策略（Backtrader 原生形态）

    当日累计 VWAP = Σ(close×vol)/Σvol；价格由 VWAP 下方向上穿越 → 买，
    由上方向下穿越 → 卖。
    """

    params = (("min_bars", 35),)

    def __init__(self):
        self._cur_date = None
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._prev_above: Optional[bool] = None

    def _reset_day(self, d) -> None:
        self._cur_date = d
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._prev_above = None

    def _next_logic(self):
        d = self.data.datetime.date(0)
        if d != self._cur_date:
            self._reset_day(d)
        close = float(self.data.close[0])
        vol = float(self.data.volume[0])
        self._cum_pv += close * vol
        self._cum_v += vol
        if self._cum_v <= 0:
            return
        vwap = self._cum_pv / self._cum_v
        above = close > vwap
        if (self._prev_above is not None and len(self) >= self.p.min_bars):
            if not self._prev_above and above:
                self._signal("buy", f"上穿日内VWAP{vwap:.2f} (收盘{close:.2f})")
            elif self._prev_above and not above:
                self._signal("sell", f"下穿日内VWAP{vwap:.2f} (收盘{close:.2f})")
        self._prev_above = above
