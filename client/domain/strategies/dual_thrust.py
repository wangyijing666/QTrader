"""
双重推力策略（Dual Thrust）— 日内突破

参考 tqsdk-strategies 04_dual_thrust（上世纪 80 年代 Michael Chalek 提出）：
  Range = 前一交易日的最高价 − 最低价
  上轨 = 开盘价 + k1 × Range；下轨 = 开盘价 − k2 × Range
  价格上穿上轨 → 买入；下穿下轨 → 卖出

类别：日内突破；评价周期：1 分钟。

实现形态：以「前一日 H-L」为 Range，当日开盘价为中心建轨道；日内状态在日期
翻转时重置。不做尾盘强制平仓（A 股 T+1）。遵循 02-04 三步规范。
"""
from datetime import date
from math import isfinite
from typing import Optional

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "双重推力",
    "category": "indicator",
    "timeframe": "1m",
    "params": {"k1": 0.5, "k2": 0.5, "min_bars": 35},
    "params_desc": {"k1": "上轨系数(开盘价 + k1×前日Range)",
                    "k2": "下轨系数(开盘价 − k2×前日Range)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "Range=前日高低幅; 开盘价±k×Range 建轨道; 上破上轨买入, 下破下轨卖出",
}


class Strategy(ABaseStrategy):
    """双重推力策略（Backtrader 原生形态）

    以昨日 H-L 为 Range，当日开盘价 ± k×Range 建上下轨；上穿上轨 → 买，
    下穿下轨 → 卖。第一个交易日无前日 Range，不判定。
    """

    params = (("k1", 0.5), ("k2", 0.5), ("min_bars", 35))

    def __init__(self) -> None:
        self._cur_date: Optional[date] = None
        self._prev_range: Optional[float] = None
        self._day_high: Optional[float] = None
        self._day_low: Optional[float] = None
        self._day_open: Optional[float] = None
        self._up: Optional[float] = None
        self._down: Optional[float] = None
        self._prev_close: Optional[float] = None

    def _reset_day(self, d: date) -> None:
        # 结算上一日的 H-L 作为新一日的 Range
        if self._day_high is not None and self._day_low is not None:
            self._prev_range = self._day_high - self._day_low
        self._cur_date = d
        self._day_high = None
        self._day_low = None
        self._day_open = None
        self._up = None
        self._down = None
        self._prev_close = None

    def _next_logic(self) -> None:
        d = self.data.datetime.date(0)
        if d != self._cur_date:
            self._reset_day(d)
        high = float(self.data.high[0])
        low = float(self.data.low[0])
        close = float(self.data.close[0])
        self._day_high = high if self._day_high is None else max(self._day_high, high)
        self._day_low = low if self._day_low is None else min(self._day_low, low)

        if self._day_open is None:
            self._day_open = float(self.data.open[0])
            if (self._prev_range is not None and self._prev_range > 0
                    and isfinite(self._day_open) and self._day_open > 0):
                self._up = self._day_open + self.p.k1 * self._prev_range
                self._down = self._day_open - self.p.k2 * self._prev_range

        if self._up is None or self._down is None or self._prev_close is None or len(self) < self.p.min_bars:
            self._prev_close = close
            return

        if self._prev_close <= self._up and close > self._up:
            self._signal("buy", f"上破双重推力上轨{self._up:.2f} (收盘{close:.2f})")
        elif self._prev_close >= self._down and close < self._down:
            self._signal("sell", f"下破双重推力下轨{self._down:.2f} (收盘{close:.2f})")
        self._prev_close = close
