"""
长线趋势短线回调低吸策略（spec 79，abu AbuUpDownTrend 融合移植）

「长做短」范式：
  买入 = 长线（trend_n 日）线性回归角度 ≥ angle_threshold（上涨趋势）
        + 今日收盘为近 dip_n 日最低（短线回调到位）
  卖出 = 趋势破坏（长线角度 < 0）

与 golden-pit（02-20）互补：黄金坑是 MA20 跌破收复 + 洗盘形态判据，
本策略是纯趋势回调结构。

类别：趋势回调；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy
from .indicators import poly_fit_deg

STRATEGY_META = {
    "name": "长线趋势短线回调低吸",
    "category": "trend",
    "timeframe": "1d",
    "params": {"trend_n": 60, "dip_n": 10, "angle_threshold": 15.0, "min_bars": 70},
    "params_desc": {"trend_n": "长线趋势窗口",
                    "dip_n": "短线回调窗口(收盘为其最低)",
                    "angle_threshold": "长线上涨角度门槛(度)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "长线角度>=门槛+收盘创dip_n日新低则低吸; 长线角度转负卖出",
}


class Strategy(ABaseStrategy):
    """长线趋势短线回调低吸策略"""

    params = (
        ("trend_n", 60), ("dip_n", 10), ("angle_threshold", 15.0), ("min_bars", 70),
    )

    def _long_deg(self, idx: int):
        closes = np.asarray(self.data.close.array[:idx], dtype=float)
        return poly_fit_deg(closes, self.p.trend_n)

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        deg = self._long_deg(len(self))
        if deg is None:
            return
        close = float(self.data.close[0])
        dip_low = min(float(self.data.low[-i]) for i in range(1, self.p.dip_n + 1))
        if self.position:
            if deg < 0:
                self._signal("sell", f"长线趋势破坏（角度 {deg:.1f}<0），离场")
            return
        # 短线回调到位：收盘价为近 dip_n 日最低（含当前 bar，abu 同口径）
        if deg >= self.p.angle_threshold and close <= dip_low:
            self._signal("buy", f"长线趋势回调低吸：长线角度 {deg:.1f}≥{self.p.angle_threshold}"
                                f"，收盘 {close:.2f} 为近{self.p.dip_n}日最低")
