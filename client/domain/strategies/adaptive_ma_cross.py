"""
动态自适应双均线策略（spec 79，abu AbuDoubleMaBuy 融合移植）

快线固定（默认 5 日）；慢线周期**不固定**——每月重算一次：在
[resample_min, resample_max] 候选周期里，选使慢线「日间变化率绝对均值」
首次低于 change_threshold 的**最大**周期（慢线越平越稳；找不到就用
resample_min）。金叉买入 / 死叉卖出。

类别：趋势（自适应）；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "动态自适应双均线",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"fast": 5, "resample_min": 10, "resample_max": 100,
               "change_threshold": 0.12, "resample_days": 20, "min_bars": 110},
    "params_desc": {"fast": "快线周期（固定）",
                    "resample_min": "慢线最短周期",
                    "resample_max": "慢线最长周期",
                    "change_threshold": "慢线平稳阈值(%，日间变化率均值)",
                    "resample_days": "慢线重算间隔(交易日)",
                    "min_bars": "最小所需 K 线数"},
    "logic": "慢线周期按波动自适应月度重选; 快线上穿慢线金叉买入, 死叉卖出",
}


def pick_slow_period(close: np.ndarray, lo: int = 10, hi: int = 100,
                     threshold: float = 0.12, window: int = 20) -> int:
    """自适应慢线周期（79-SPEC 纯函数）：从 hi 向 lo 扫描，取慢线「日间变化率
    绝对均值」（最近 window 个 MA 值，**百分比口径**）首次 ≤ threshold 的最大
    周期；无满足者用 lo（快速反应）。

    评估口径：每个候选 period 需要 `window + period` 根收盘——period 根做
    MA 预热、window 个 MA 值量平滑度。threshold 单位为 %（默认 0.12%：
    横盘时长周期变化 ~0.01% 通过、强趋势 ~0.5-1% 不通过 → 自适应缩短）。
    """
    c_all = close[np.isfinite(close)]
    need = window + hi
    if len(c_all) < need:
        return lo  # 数据不足以评估最长候选 → 稳妥取最短（快速反应）
    c = c_all[-need:]
    for period in range(hi, lo - 1, -1):
        ma = np.convolve(c, np.ones(period) / period, mode="valid")
        ma = ma[-window:]  # 最近 window 个 MA 值（统一基准）
        if len(ma) < 2:
            continue
        changes = np.abs(np.diff(ma) / ma[:-1]) * 100.0
        if float(changes.mean()) <= threshold:
            return period
    return lo


class Strategy(ABaseStrategy):
    """动态自适应双均线策略

    慢线周期每 resample_days 根 bar 重算；慢线用**纯函数逐根计算**
    （rolling mean）而非 bt 指标——运行中途创建 bt.SMA 无法回填历史
    （预热从创建点重数，取值 IndexError），纯函数与 indicators.py 契约
    一致。金叉买/死叉卖。
    """

    params = (
        ("fast", 5), ("resample_min", 10), ("resample_max", 100),
        ("change_threshold", 0.12), ("resample_days", 20), ("min_bars", 110),
    )

    def __init__(self):
        self._fast = bt.indicators.SMA(self.data.close, period=self.p.fast)
        self._slow_period = None
        self._last_pick = -10 ** 9

    def _rolling_mean(self, idx: int, period: int, offset: int = 0) -> float:
        """close[idx-1-offset-period+1 … idx-1-offset] 的均值（offset=0 当前 bar，
        1 前一根）；长度不足返回 NaN"""
        arr = self.data.close.array
        end = idx - offset
        if end < period:
            return float("nan")
        return float(np.mean(arr[end - period:end]))

    def _ensure_slow(self, idx: int) -> None:
        """慢线周期按周期重算（月度节奏）"""
        if self._slow_period is not None and idx - self._last_pick < self.p.resample_days:
            return
        closes = np.asarray(self.data.close.array[:idx], dtype=float)
        self._slow_period = pick_slow_period(closes, self.p.resample_min,
                                             self.p.resample_max,
                                             self.p.change_threshold,
                                             window=min(self.p.resample_days, idx))
        self._last_pick = idx

    def _next_logic(self):
        if len(self) < self.p.min_bars or len(self) < self.p.resample_max + self.p.fast:
            return
        idx = len(self)
        self._ensure_slow(idx)
        fast_now, fast_prev = float(self._fast[0]), float(self._fast[-1])
        slow_now = self._rolling_mean(idx, self._slow_period)
        slow_prev = self._rolling_mean(idx, self._slow_period, offset=1)
        if any(np.isnan(v) for v in (fast_now, fast_prev, slow_now, slow_prev)):
            return
        crossed_up = fast_prev <= slow_prev and fast_now > slow_now
        crossed_down = fast_prev >= slow_prev and fast_now < slow_now
        if crossed_up:
            self._signal("buy", f"快线{self.p.fast}上穿自适应慢线"
                                f"{self._slow_period}(金叉 {fast_now:.2f}>{slow_now:.2f})")
        elif crossed_down:
            self._signal("sell", f"快线{self.p.fast}下穿自适应慢线"
                                 f"{self._slow_period}(死叉 {fast_now:.2f}<{slow_now:.2f})")
