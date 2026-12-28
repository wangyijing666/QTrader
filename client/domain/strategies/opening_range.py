"""
开盘区间突破策略（Opening Range Breakout / HANS123）— 日内突破

参考 HANS123 开盘区间突破（优宽量化 / tqsdk-strategies 13_opening_range_breakout）：
  开盘后前 N 分钟的高低点构成当日突破区间
  价格上破区间高点 → 买入
  价格下破区间低点 → 卖出

类别：日内突破；评价周期：1 分钟。

实现形态：日内状态（开盘区间/前收盘）在日期翻转时重置；不做尾盘强制平仓
（A 股 T+1，当日买入不可卖；卖出语义留给撮合层，与 intraday-t 一致）。
遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import backtrader as bt
from typing import Optional

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "开盘区间突破",
    "category": "indicator",
    "timeframe": "1m",
    "params": {"or_minutes": 30, "min_bars": 35},
    "params_desc": {"or_minutes": "开盘区间分钟数(前N分钟高低点为突破区间)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "开盘后前N分钟高低点构成区间; 上破高点买入, 下破低点卖出, 日内突破",
}


class Strategy(ABaseStrategy):
    """开盘区间突破策略（Backtrader 原生形态）

    当日开盘前 or_minutes 根的 high/low 构成区间；之后收盘价上破区间高点 → 买，
    下破区间低点 → 卖。用前一根收盘判定穿越。
    """

    params = (("or_minutes", 30), ("min_bars", 35))

    def __init__(self):
        self._cur_date = None
        self._or_high: Optional[float] = None
        self._or_low: Optional[float] = None
        self._day_bars = 0
        self._or_ready = False
        self._prev_close: Optional[float] = None

    def _reset_day(self, d) -> None:
        self._cur_date = d
        self._or_high = None
        self._or_low = None
        self._day_bars = 0
        self._or_ready = False
        self._prev_close = None

    def _next_logic(self):
        d = self.data.datetime.date(0)
        if d != self._cur_date:
            self._reset_day(d)
        high = float(self.data.high[0])
        low = float(self.data.low[0])
        close = float(self.data.close[0])
        self._day_bars += 1

        if self._day_bars <= self.p.or_minutes:
            self._or_high = high if self._or_high is None else max(self._or_high, high)
            self._or_low = low if self._or_low is None else min(self._or_low, low)
            if self._day_bars == self.p.or_minutes:
                self._or_ready = True
            self._prev_close = close
            return

        if not self._or_ready or self._prev_close is None or len(self) < self.p.min_bars:
            self._prev_close = close
            return

        if self._prev_close <= self._or_high and close > self._or_high:
            self._signal("buy", f"上破开盘{self.p.or_minutes}分钟区间高点"
                                f"{self._or_high:.2f} (收盘{close:.2f})")
        elif self._prev_close >= self._or_low and close < self._or_low:
            self._signal("sell", f"下破开盘{self.p.or_minutes}分钟区间低点"
                                 f"{self._or_low:.2f} (收盘{close:.2f})")
        self._prev_close = close
