"""
MACD 底/顶背离策略（macd-divergence）— 反转

逻辑：
- 收盘价创回看窗口新低，但 DIF 未创新低 → 底背离，发出买入信号
- 收盘价创回看窗口新高，但 DIF 未创新高 → 顶背离，发出卖出信号

实现遵循 02-04 三步规范：STRATEGY_META + bt.Strategy + _next_logic。
信号只在背离首次出现时发出，并通过 debounce_bars 抑制连续重复信号。
"""
from __future__ import annotations

import numpy as np
import backtrader as bt

from .base import ABaseStrategy


STRATEGY_META = {
    "name": "MACD 底/顶背离",
    "category": "indicator",
    "timeframe": "1d",
    "params": {
        "macd_fast": 12, "macd_slow": 26, "macd_signal": 9,
        "lookback": 60, "min_bars": 35, "debounce_bars": 10,
        "min_strength": 0.02,
    },
    "params_desc": {
        "macd_fast": "MACD 快线周期",
        "macd_slow": "MACD 慢线周期",
        "macd_signal": "MACD 信号线周期",
        "lookback": "背离检测回看窗口",
        "min_bars": "最小所需 K 线数",
        "debounce_bars": "同向信号最小间隔 K 线数",
        "min_strength": "DIF 背离最小相对强度",
    },
    "logic": "价格创新低但DIF未创新低时买入；价格创新高但DIF未创新高时卖出",
}


def detect_divergence(close, dif, index: int, *, lookback: int = 60,
                      min_strength: float = 0.02) -> dict:
    """检测当前 bar 的 MACD 底/顶背离。

    Args:
        close: 收盘价序列
        dif: 与 close 对齐的 DIF 序列
        index: 当前 bar 下标
        lookback: 回看窗口长度（含当前 bar）
        min_strength: DIF 差异的最小相对强度，避免把微小噪声判为背离

    Returns:
        {"kind": "bottom"|"top"|None, "strength": float, "detail": str}
    """
    empty = {"kind": None, "strength": 0.0, "detail": ""}
    if index < lookback:
        return empty

    closes = np.asarray(close[index - lookback:index + 1], dtype=float)
    difs = np.asarray(dif[index - lookback:index + 1], dtype=float)
    if len(closes) < 5 or len(difs) != len(closes):
        return empty

    prev_close = closes[:-1]
    prev_dif = difs[:-1]
    valid = ~(np.isnan(prev_close) | np.isnan(prev_dif))
    if not valid.any() or np.isnan(closes[-1]) or np.isnan(difs[-1]):
        return empty

    prev_close = prev_close[valid]
    prev_dif = prev_dif[valid]
    curr_close = float(closes[-1])
    curr_dif = float(difs[-1])
    eps = max(abs(float(min_strength)), 0.001)

    prev_low = float(np.min(prev_close))
    prev_high = float(np.max(prev_close))
    if curr_close <= prev_low:
        prior_low_dif = float(np.min(prev_dif))
        required = prior_low_dif + max(abs(prior_low_dif) * eps, 0.001)
        if curr_dif > required:
            strength = min(abs(curr_dif - prior_low_dif) /
                           max(abs(prior_low_dif), 0.001), 1.0)
            return {
                "kind": "bottom", "strength": strength,
                "detail": f"价格新低{curr_close:.2f}但DIF未新低"
                          f"（{curr_dif:.4f}>{prior_low_dif:.4f}）",
            }

    if curr_close >= prev_high:
        prior_high_dif = float(np.max(prev_dif))
        required = prior_high_dif - max(abs(prior_high_dif) * eps, 0.001)
        if curr_dif < required:
            strength = min(abs(prior_high_dif - curr_dif) /
                           max(abs(prior_high_dif), 0.001), 1.0)
            return {
                "kind": "top", "strength": strength,
                "detail": f"价格新高{curr_close:.2f}但DIF未新高"
                          f"（{curr_dif:.4f}<{prior_high_dif:.4f}）",
            }

    return empty


class Strategy(ABaseStrategy):
    """MACD 底/顶背离策略（Backtrader 原生形态）。"""

    params = (
        ("macd_fast", 12), ("macd_slow", 26), ("macd_signal", 9),
        ("lookback", 60), ("min_bars", 35), ("debounce_bars", 10),
        ("min_strength", 0.02),
    )

    def __init__(self):
        self.macd = bt.indicators.MACD(
            self.data.close,
            period_me1=self.p.macd_fast,
            period_me2=self.p.macd_slow,
            period_signal=self.p.macd_signal,
        )
        self._last_signal_bar: int | None = None

    def _next_logic(self):
        size = self.p.lookback + 1
        if len(self) < max(self.p.min_bars, size):
            return
        if (self._last_signal_bar is not None and
                len(self) - self._last_signal_bar < self.p.debounce_bars):
            return

        close = np.asarray(self.data.close.get(size=size), dtype=float)
        dif = np.asarray(self.macd.macd.get(size=size), dtype=float)
        result = detect_divergence(
            close, dif, len(close) - 1,
            lookback=self.p.lookback, min_strength=self.p.min_strength,
        )
        kind = result.get("kind")
        if kind == "bottom":
            self._signal("buy", f"MACD底背离：{result['detail']}")
            self._last_signal_bar = len(self)
        elif kind == "top":
            self._signal("sell", f"MACD顶背离：{result['detail']}")
            self._last_signal_bar = len(self)
