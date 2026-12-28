"""
动量策略（Momentum）— 趋势跟踪（顺势）

参考 Backtrader 教学案例"6-动量策略.py"：
  ROC（N 日变化率）=（当前收盘 - N 日前收盘）/ N 日前收盘 × 100%
  ROC 上穿买入阈值（默认 +5%） → 买入（动能转强，追突破）
  ROC 下穿负卖出阈值（默认 -5%） → 卖出（动能转弱，止盈/止损）

类别：趋势跟踪；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，末两根 ROC 与
  阈值关系反转判定穿越，signal_only 双用途（回测记录 bt_signals /
  信号评估存 latest_signal）

与参考案例的差异（详见 02-05-内置策略族SPEC §3.6）：参考案例按持仓状态
持续判断（ROC 连续 > 阈值会重复发 buy），本项目为"信号生成器"架构，改为
穿越事件驱动——只在首次上穿买入阈值当根发一次 buy、首次下穿负卖出阈值
当根发一次 sell，信号天然不重复，与 rsi-14 / boll-band / bias /
ma-crossover / macd-cross 的穿越语义一致。

指标口径：bt.indicators.ROC100 与 indicators.roc 数值完全一致（实证误差
0.0）；观察周期参数用 momentum_period 而非 period（避开系统占用的"K线
周期级别"字段，boll-band 历史 bug 教训，见 02-05-内置策略族SPEC §2.3）。
"""
import backtrader as bt
import numpy as np
from typing import Optional

from .base import ABaseStrategy
from .indicators import roc

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "动量",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"momentum_period": 20, "buy_threshold": 5.0,
               "sell_threshold": 5.0, "min_bars": 25},
    "params_desc": {"momentum_period": "动量观察周期", "buy_threshold": "买入阈值(%)",
                    "sell_threshold": "卖出阈值(%)", "min_bars": "最小所需 K 线数"},
    "logic": "ROC上穿买入阈值买入; 下穿负卖出阈值卖出, 动量趋势跟踪",
}


class Strategy(ABaseStrategy):
    """动量策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：末两根 ROC 与阈值关系反转判定穿越——
    前一根 roc ≤ 买入阈值且当前根 > 买入阈值（上穿）→ buy；
    前一根 roc ≥ -卖出阈值且当前根 < -卖出阈值（下穿）→ sell。
    ROC =（当前收盘 - N 日前收盘）/ N 日前收盘 × 100%。
    信号写入 bt_signals（回测撮合用）或 latest_signal（signal_only 信号评估用）。
    """

    params = (
        ("momentum_period", 20), ("buy_threshold", 5.0), ("sell_threshold", 5.0),
        ("min_bars", 25),
    )

    def __init__(self):
        self.roc = bt.indicators.ROC100(self.data.close, period=self.p.momentum_period)

    def _next_logic(self):
        # 预热：ROC 首值在 momentum_period 根数据后出现（默认 20 根），
        # min_bars 默认 25 保证 ROC 已就绪，规避 NaN 误判
        if len(self) < self.p.min_bars:
            return
        prev = self.roc[-1]
        curr = self.roc[0]
        if np.isnan(prev) or np.isnan(curr):
            return
        # 动量上穿：ROC 上穿买入阈值
        if prev <= self.p.buy_threshold and curr > self.p.buy_threshold:
            self._signal(
                "buy",
                f"ROC上穿买入阈值{self.p.buy_threshold} "
                f"(ROC={curr:.2f}% > {self.p.buy_threshold}%)",
            )
        # 动量下穿：ROC 下穿负卖出阈值
        elif prev >= -self.p.sell_threshold and curr < -self.p.sell_threshold:
            self._signal(
                "sell",
                f"ROC下穿卖出阈值-{self.p.sell_threshold} "
                f"(ROC={curr:.2f}% < -{self.p.sell_threshold}%)",
            )
