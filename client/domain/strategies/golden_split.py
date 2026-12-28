"""
黄金分割回调买入策略（spec 79，abu AbuUpDownGolden 融合移植）

trend-dip 的精化版：长线上涨趋势中，回调至黄金分割位（默认 0.382）——
昨日收盘在分割位下方、今日收盘收回分割位上方（回踩确认）→ 买入；
长线趋势破坏（角度 < 0）卖出。

分割位计算：swing_low/high 取 trend_n 日窗口内的收盘极值（abu AbuTLGolden 同构）。

类别：趋势回调（关键位）；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy
from .indicators import poly_fit_deg

STRATEGY_META = {
    "name": "黄金分割回调买入",
    "category": "trend",
    "timeframe": "1d",
    "params": {"trend_n": 60, "angle_threshold": 15.0, "low_level": 0.382,
               "min_bars": 70},
    "params_desc": {"trend_n": "长线趋势窗口(亦为分割位 swing 窗口)",
                    "angle_threshold": "长线上涨角度门槛(度)",
                    "low_level": "黄金分割位(0.382)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "长线趋势中昨收跌破0.382分割位、今收收回其上(回踩确认)则买入; 长线角度转负卖出",
}


class Strategy(ABaseStrategy):
    """黄金分割回调买入策略"""

    params = (
        ("trend_n", 60), ("angle_threshold", 15.0), ("low_level", 0.382),
        ("min_bars", 70),
    )

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        closes = np.asarray(self.data.close.array[:len(self)], dtype=float)
        deg = poly_fit_deg(closes, self.p.trend_n)
        if deg is None:
            return
        if self.position:
            if deg < 0:
                self._signal("sell", f"长线趋势破坏（角度 {deg:.1f}<0），离场")
            return
        if deg < self.p.angle_threshold:
            return
        window = closes[-self.p.trend_n:]
        swing_high, swing_low = float(window.max()), float(window.min())
        if swing_high <= swing_low:
            return
        level = swing_high - (swing_high - swing_low) * self.p.low_level
        prev_close = float(self.data.close[-1])
        close = float(self.data.close[0])
        # 回踩确认：昨收在分割位下、今收回上（abu AbuUpDownGolden 同口径）
        if prev_close < level <= close:
            self._signal("buy", f"黄金分割{self.p.low_level}回踩确认：昨收 {prev_close:.2f}"
                                f"<分割位 {level:.2f}≤今收 {close:.2f}（长线角度 {deg:.1f}）")
