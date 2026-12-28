"""
RSI 超买超卖策略 — 均值回归（逆势）

参考 Backtrader 教学案例"3-RSI策略.py"：
  RSI 下穿超卖线（默认 30） → 买入（超卖反弹）
  RSI 上穿超买线（默认 70） → 卖出（超买回落）

类别：反转；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，末两根 RSI 关系
  反转判定超卖/超买穿越，signal_only 双用途（回测记录 bt_signals /
  信号评估存 latest_signal）

与参考案例的差异（详见 02-05-内置策略族SPEC §3.3）：参考案例按持仓
状态持续判断（RSI<30 连续买入），本项目为"信号生成器"架构，改为穿越事件
驱动——只在首次下穿超卖线当根发一次 buy、首次上穿超买线当根发一次 sell，
信号天然不重复，与 ma-crossover / macd-cross 的 CrossOver 语义一致。
"""
import backtrader as bt
import numpy as np
from typing import Optional

from .indicators import rsi
from .base import ABaseStrategy

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "RSI 超买超卖",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"rsi_period": 14, "oversold": 30, "overbought": 70, "min_bars": 20},
    "params_desc": {"rsi_period": "RSI 周期", "oversold": "超卖阈值(下穿买入)",
                    "overbought": "超买阈值(上穿卖出)", "min_bars": "最小所需 K 线数"},
    "logic": "RSI下穿超卖线买入; RSI上穿超买线卖出, 均值回归",
}


class Strategy(ABaseStrategy):
    """RSI 超买超卖策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：末两根 RSI 关系反转判定穿越——
    RSI 前一根 ≥ oversold 且当前根 < oversold（下穿超卖线）→ buy；
    RSI 前一根 ≤ overbought 且当前根 > overbought（上穿超买线）→ sell。
    信号写入 bt_signals（回测撮合用）或 latest_signal（signal_only 信号评估用）。
    """

    params = (
        ("rsi_period", 14), ("oversold", 30), ("overbought", 70),
        ("min_bars", 20),
    )

    def __init__(self):
        self.rsi = bt.indicators.RSI(self.data.close, period=self.p.rsi_period)

    def _next_logic(self):
        # 预热：RSI 最早在 rsi_period + 1 根数据后出首个值（默认 15 根），
        # min_bars 默认 20 保证 RSI 已就绪，规避 NaN 误判
        if len(self) < self.p.min_bars:
            return
        prev = self.rsi[-1]
        curr = self.rsi[0]
        if np.isnan(prev) or np.isnan(curr):
            return
        # 超卖：RSI 下穿超卖线
        if prev >= self.p.oversold and curr < self.p.oversold:
            self._signal(
                "buy",
                f"RSI{self.p.rsi_period}下穿超卖线{self.p.oversold} "
                f"(RSI={curr:.2f} < {self.p.oversold})",
            )
        # 超买：RSI 上穿超买线
        elif prev <= self.p.overbought and curr > self.p.overbought:
            self._signal(
                "sell",
                f"RSI{self.p.rsi_period}上穿超买线{self.p.overbought} "
                f"(RSI={curr:.2f} > {self.p.overbought})",
            )
