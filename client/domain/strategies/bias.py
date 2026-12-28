"""
乖离率策略（BIAS）— 均值回归（逆势）

参考 Backtrader 教学案例"5-乖离率策略.py"：
  乖离率 =（收盘价 - N 日均线）/ N 日均线 × 100%
  乖离率下穿超跌阈值（默认 -6%） → 买入（超跌反弹）
  乖离率上穿超涨阈值（默认 3%） → 卖出（超涨回落）

类别：均值回归；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，末两根乖离率与
  阈值关系反转判定穿越，signal_only 双用途（回测记录 bt_signals /
  信号评估存 latest_signal）

与参考案例的差异（详见 02-05-内置策略族SPEC §3.5）：参考案例按持仓
状态持续判断（乖离率连续低于阈值会重复发 buy），本项目为"信号生成器"
架构，改为穿越事件驱动——只在首次下穿买入阈值当根发一次 buy、首次
上穿卖出阈值当根发一次 sell，信号天然不重复，与 rsi-14 / boll-band /
ma-crossover / macd-cross 的穿越语义一致。

指标口径：bt.indicators.SMA 与 indicators.sma 均为简单移动平均，数值
一致（误差 < 1e-13）；均线周期参数用 bias_period 而非 period（避开系统
占用的"K线周期级别"字段，boll-band 历史 bug 教训，见 02-05-内置策略族SPEC §2.3）。
"""
import backtrader as bt
import numpy as np
from typing import Optional

from .base import ABaseStrategy
from .indicators import sma

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "乖离率",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"bias_period": 20, "buy_threshold": -6.0,
               "sell_threshold": 3.0, "min_bars": 25},
    "params_desc": {"bias_period": "乖离率均线周期", "buy_threshold": "超跌买入阈值(%)",
                    "sell_threshold": "超涨卖出阈值(%)", "min_bars": "最小所需 K 线数"},
    "logic": "乖离率下穿超跌阈值买入; 上穿超涨阈值卖出, 均值回归",
}


class Strategy(ABaseStrategy):
    """乖离率策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：末两根乖离率与阈值关系反转判定穿越——
    前一根 bias ≥ 买入阈值且当前根 < 买入阈值（下穿超跌）→ buy；
    前一根 bias ≤ 卖出阈值且当前根 > 卖出阈值（上穿超涨）→ sell。
    乖离率 =（收盘价 - SMA）/ SMA × 100%。
    信号写入 bt_signals（回测撮合用）或 latest_signal（signal_only 信号评估用）。
    """

    params = (
        ("bias_period", 20), ("buy_threshold", -6.0), ("sell_threshold", 3.0),
        ("min_bars", 25),
    )

    def __init__(self):
        self.sma = bt.indicators.SMA(self.data.close, period=self.p.bias_period)

    def _next_logic(self):
        # 预热：SMA 首值在 bias_period 根数据后出现（默认 20 根），
        # min_bars 默认 25 保证均线已就绪，规避 NaN 误判
        if len(self) < self.p.min_bars:
            return
        prev_ma = self.sma[-1]
        curr_ma = self.sma[0]
        if np.isnan(prev_ma) or np.isnan(curr_ma):
            return
        prev_bias = (self.data.close[-1] - prev_ma) / prev_ma * 100
        curr_bias = (self.data.close[0] - curr_ma) / curr_ma * 100
        # 超跌：乖离率下穿买入阈值
        if prev_bias >= self.p.buy_threshold and curr_bias < self.p.buy_threshold:
            self._signal(
                "buy",
                f"乖离率下穿超跌阈值{self.p.buy_threshold} "
                f"(BIAS={curr_bias:.2f}% < {self.p.buy_threshold}%)",
            )
        # 超涨：乖离率上穿卖出阈值
        elif prev_bias <= self.p.sell_threshold and curr_bias > self.p.sell_threshold:
            self._signal(
                "sell",
                f"乖离率上穿超涨阈值{self.p.sell_threshold} "
                f"(BIAS={curr_bias:.2f}% > {self.p.sell_threshold}%)",
            )
