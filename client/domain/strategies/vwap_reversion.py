"""
VWAP 均值回归策略（VWAP Mean Reversion）— 日内回归

参考 tqsdk-strategies 18/31_vwap_mean_reversion：
  价格显著低于日内 VWAP（偏离超过阈值）→ 买入（超跌回归预期）
  价格回升至 VWAP 上方 → 卖出（回归到位）
  镜像：价格显著高于 VWAP → 卖出；回落至 VWAP 下方 → 买入

类别：日内均值回归；评价周期：1 分钟。

实现形态：当日累计 VWAP 在日期翻转时重置；用三态（空闲/持多/持空）避免同一
偏离重复触发。不做尾盘强制平仓（A 股 T+1）。遵循 02-04 三步规范。
"""
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "VWAP 均值回归",
    "category": "indicator",
    "timeframe": "1m",
    "params": {"dev_pct": 1.5, "min_bars": 30},
    "params_desc": {"dev_pct": "触发偏离阈值(价格偏离VWAP百分比)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "价格偏离日内VWAP超阈值反向买入; 回归VWAP上方/下方卖出, 日内均值回归",
}


class Strategy(ABaseStrategy):
    """VWAP 均值回归策略（Backtrader 原生形态）

    偏离日内 VWAP 超过 dev_pct：向下偏离（超跌）→ 买，向上偏离（超涨）→ 卖；
    价格回归到 VWAP 另一侧后平仓（状态复位）。
    """

    params = (("dev_pct", 1.5), ("min_bars", 30))

    def __init__(self):
        self._cur_date = None
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._state = 0   # 0=空闲, 1=超跌入场(持多), -1=超涨入场(持空)

    def _reset_day(self, d) -> None:
        self._cur_date = d
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._state = 0

    def _next_logic(self):
        d = self.data.datetime.date(0)
        if d != self._cur_date:
            self._reset_day(d)
        close = float(self.data.close[0])
        vol = float(self.data.volume[0])
        self._cum_pv += close * vol
        self._cum_v += vol
        if self._cum_v <= 0 or len(self) < self.p.min_bars:
            return
        vwap = self._cum_pv / self._cum_v
        dev = (close - vwap) / vwap * 100
        if self._state == 0:
            if dev <= -self.p.dev_pct:
                self._signal("buy", f"价格偏离日内VWAP {dev:.2f}% 超跌回归 "
                                    f"(收盘{close:.2f} < VWAP{vwap:.2f})")
                self._state = 1
            elif dev >= self.p.dev_pct:
                self._signal("sell", f"价格偏离日内VWAP +{dev:.2f}% 超涨回归 "
                                     f"(收盘{close:.2f} > VWAP{vwap:.2f})")
                self._state = -1
        elif self._state == 1 and dev >= 0:
            self._signal("sell", f"价格回归日内VWAP (收盘{close:.2f} ≥ VWAP{vwap:.2f})")
            self._state = 0
        elif self._state == -1 and dev <= 0:
            self._signal("buy", f"价格回归日内VWAP (收盘{close:.2f} ≤ VWAP{vwap:.2f})")
            self._state = 0
