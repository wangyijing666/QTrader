"""
KDJ 随机指标策略 — 摆动超买超卖

参考 tqsdk-strategies 07_kdj_signal：
  K 线上穿 D 线且处于低位（超卖）→ 买入
  K 线下穿 D 线且处于高位（超买）→ 卖出

%（RSV）=(收盘−N 日最低)/(N 日最高−N 日最低)×100；K=SMA(RSV,3)，D=SMA(K,3)。
用 backtrader Stochastic 的 percK/percD 计算，穿越事件驱动。

类别：摆动反转；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "KDJ 随机指标",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"kdj_period": 9, "kdj_d": 3, "oversold": 20, "overbought": 80,
               "min_bars": 20},
    "params_desc": {"kdj_period": "RSV 计算周期", "kdj_d": "K/D 平滑周期",
                    "oversold": "超卖阈值(D 低于此值且 K 上穿 D 才买)",
                    "overbought": "超买阈值(D 高于此值且 K 下穿 D 才卖)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "低位K上穿D买入; 高位K下穿D卖出, KDJ随机指标摆动",
}


class Strategy(ABaseStrategy):
    """KDJ 随机指标策略（Backtrader 原生形态）

    bt.indicators.Stochastic 产出 percK/percD。低位（D<oversold）K 上穿 D → 买；
    高位（D>overbought）K 下穿 D → 卖。
    """

    params = (
        ("kdj_period", 9), ("kdj_d", 3), ("oversold", 20), ("overbought", 80),
        ("min_bars", 20),
    )

    def __init__(self):
        self.sto = bt.indicators.Stochastic(
            self.data, period=self.p.kdj_period,
            period_dfast=self.p.kdj_d, period_dslow=self.p.kdj_d,
        )

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        k, d = float(self.sto.percK[0]), float(self.sto.percD[0])
        pk, pd_ = float(self.sto.percK[-1]), float(self.sto.percD[-1])
        if np.isnan(k) or np.isnan(d) or np.isnan(pk) or np.isnan(pd_):
            return
        if pk <= pd_ and k > d and d < self.p.oversold:
            self._signal("buy", f"低位K上穿D (K={k:.1f} > D={d:.1f} < {self.p.oversold})")
        elif pk >= pd_ and k < d and d > self.p.overbought:
            self._signal("sell", f"高位K下穿D (K={k:.1f} < D={d:.1f} > {self.p.overbought})")
