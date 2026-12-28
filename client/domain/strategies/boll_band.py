"""
布林带策略 — 波动率均值回归（逆势）

参考 Backtrader 教学案例"4-布林带策略.py"：
  收盘价下穿布林下轨 → 买入（触下轨回归）
  收盘价上穿布林上轨 → 卖出（触上轨回归）

类别：波动率（均值回归）；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，末两根收盘价与
  布林带关系反转判定穿越，signal_only 双用途（回测记录 bt_signals /
  信号评估存 latest_signal）

与参考案例的差异（详见 02-05-内置策略族SPEC §3.4）：参考案例按持仓
状态持续判断（close 连续低于下轨会重复发 buy），本项目为"信号生成器"
架构，改为穿越事件驱动——只在首次下穿下轨当根发一次 buy、首次上穿
上轨当根发一次 sell，信号天然不重复，与 rsi-14 / ma-crossover /
macd-cross 的穿越语义一致。

指标口径：bt.indicators.BollingerBands（SMA 中轨 + 总体标准差）与
indicators.bollinger（np.std 默认 ddof=0）、前端 calcBOLL（sqrt(Σ/n)）
三端口径一致（数值误差 < 1e-11）。
"""
import backtrader as bt
import numpy as np
from typing import Optional

from .base import ABaseStrategy
from .indicators import bollinger

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
# 参数名用 boll_period 而非 period：系统内 `period` 已被占用为"K线周期级别"
# （1d/1m），前端回测/扫描会把 period 混入策略 params，重名会被字符串覆盖
STRATEGY_META = {
    "name": "布林带",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"boll_period": 20, "devfactor": 2.0, "min_bars": 25},
    "params_desc": {"boll_period": "布林带中轨周期", "devfactor": "标准差倍数(带宽)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "收盘价下穿布林下轨买入; 上穿布林上轨卖出, 波动率均值回归",
}


class Strategy(ABaseStrategy):
    """布林带策略（Backtrader 原生形态）

    next() 由 Backtrader 驱动：末两根收盘价与布林下/上轨关系反转判定穿越——
    前一根 close ≥ 下轨且当前根 < 下轨（下穿下轨）→ buy；
    前一根 close ≤ 上轨且当前根 > 上轨（上穿上轨）→ sell。
    信号写入 bt_signals（回测撮合用）或 latest_signal（signal_only 信号评估用）。
    """

    params = (
        ("boll_period", 20), ("devfactor", 2.0), ("min_bars", 25),
    )

    def __init__(self):
        self.boll = bt.indicators.BollingerBands(
            self.data.close, period=self.p.boll_period, devfactor=self.p.devfactor)

    def _next_logic(self):
        # 预热：布林带首值在 boll_period 根数据后出现（默认 20 根），
        # min_bars 默认 25 保证上下轨已就绪，规避 NaN 误判
        if len(self) < self.p.min_bars:
            return
        prev_close = self.data.close[-1]
        curr_close = self.data.close[0]
        prev_lower = self.boll.bot[-1]
        curr_lower = self.boll.bot[0]
        prev_upper = self.boll.top[-1]
        curr_upper = self.boll.top[0]
        if any(np.isnan(x) for x in
               (prev_lower, curr_lower, prev_upper, curr_upper)):
            return
        # 触下轨：收盘价下穿布林下轨
        if prev_close >= prev_lower and curr_close < curr_lower:
            self._signal(
                "buy",
                f"收盘价下穿布林下轨{self.p.boll_period} ({curr_close:.2f} < "
                f"{curr_lower:.2f})",
            )
        # 触上轨：收盘价上穿布林上轨
        elif prev_close <= prev_upper and curr_close > curr_upper:
            self._signal(
                "sell",
                f"收盘价上穿布林上轨{self.p.boll_period} ({curr_close:.2f} > "
                f"{curr_upper:.2f})",
            )
