"""
日内动量策略（Intraday Momentum）— 日内动量

参考 tqsdk-strategies 10_momentum_breakout：
  近 N 分钟 ROC（变动率）上穿正阈值 → 买入（日内动能转强）
  下穿负阈值 → 卖出（日内动能转弱）

ROC = (当前收盘 − N 根前收盘) / N 根前收盘 × 100。日内动量仅用当日 bar。

类别：日内动量；评价周期：1 分钟。

实现形态：当日 close 序列在日期翻转时重置；ROC 穿越事件驱动。不做尾盘强制
平仓（A 股 T+1）。遵循 02-04 三步规范。
"""
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "日内动量",
    "category": "indicator",
    "timeframe": "1m",
    "params": {"mom_period": 15, "threshold": 0.3, "min_bars": 30},
    "params_desc": {"mom_period": "动量窗口(近N根 ROC)", "threshold": "触发阈值(百分比)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "近N分钟ROC上穿阈值买入; 下穿负阈值卖出, 日内动量跟踪",
}


class Strategy(ABaseStrategy):
    """日内动量策略（Backtrader 原生形态）

    当日 ROC 上穿 +threshold → 买；下穿 −threshold → 卖。
    """

    params = (("mom_period", 15), ("threshold", 0.3), ("min_bars", 30))

    def __init__(self):
        self._cur_date = None
        self._closes: list[float] = []

    def _reset_day(self, d) -> None:
        self._cur_date = d
        self._closes = []

    def _next_logic(self):
        d = self.data.datetime.date(0)
        if d != self._cur_date:
            self._reset_day(d)
        self._closes.append(float(self.data.close[0]))
        i = len(self._closes) - 1
        if len(self) < self.p.min_bars or i < self.p.mom_period:
            return
        base_now = self._closes[i - self.p.mom_period]
        base_prev = self._closes[i - 1 - self.p.mom_period]
        if base_now <= 0 or base_prev <= 0:
            return
        roc_now = (self._closes[i] - base_now) / base_now * 100
        roc_prev = (self._closes[i - 1] - base_prev) / base_prev * 100
        if roc_prev <= self.p.threshold and roc_now > self.p.threshold:
            self._signal("buy", f"日内动量上穿{self.p.threshold}% (ROC={roc_now:.2f}%)")
        elif roc_prev >= -self.p.threshold and roc_now < -self.p.threshold:
            self._signal("sell", f"日内动量下穿-{self.p.threshold}% (ROC={roc_now:.2f}%)")
