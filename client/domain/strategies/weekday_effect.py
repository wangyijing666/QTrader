"""
周几效应策略（spec 79，abu AbuFactorBuyWD 融合移植）

日历效应（自我更新）：每 resample_days 个交易日重算一次——对最近
weeks×5 个交易日，按「今日周几」分组统计「次日上涨」的频率；买入条件
（abu 三条）：昨日下跌 + 今日开盘低于昨收 + 明日是统计出的高上涨概率周几。
卖出：跌破 min_hold 低点或趋势破坏由通用出场族承担；本策略内建
「次日转弱即卖」——收盘跌破近 hold_n 日最低。

日历效应天然脆弱：单次回测结果**不得**解读为策略可用性（70-总纲纪律）。

类别：日历/统计；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范。
"""
import numpy as np
import backtrader as bt

from .base import ABaseStrategy

STRATEGY_META = {
    "name": "周几效应",
    "category": "calendar",
    "timeframe": "1d",
    "params": {"weeks": 8, "recalc_days": 20, "min_prob": 0.5,
               "hold_n": 10, "min_bars": 60},
    "params_desc": {"weeks": "统计窗口（周）",
                    "recalc_days": "概率重算间隔(交易日)",
                    "min_prob": "次日上涨概率下限",
                    "hold_n": "内建出场：跌破前N日最低",
                    "min_bars": "最小所需 K 线数"},
    "logic": "按周几统计次日上涨频率(月度重算); 昨跌+今开低+明日高概率周几则买入; 跌破前N日最低卖出",
}


def weekday_probs(dates: np.ndarray, closes: np.ndarray,
                  window: int = 40) -> dict[int, float]:
    """按「今日周几」统计次日上涨频率（79-SPEC 纯函数）

    Args:
        dates: YYYYMMDD 字符串数组（与 closes 等长）
        closes: 收盘价数组
        window: 统计窗口（最近 window 根，按周几分组）

    Returns:
        {周几0-4: 次日上涨频率}；样本 < 2 的周几不给 0.5+ 的分（返回 0.0）
    """
    n = min(window, len(closes) - 1)
    if n < 5:
        return {}
    up_next = closes[1:] > closes[:-1]           # 长度 n+... 对齐：今日 i → 次日 i+1
    stats: dict[int, list] = {}
    for i in range(len(closes) - n, len(closes)):
        if i >= len(closes) - 1:
            continue  # 次日未知
        try:
            wd = _weekday(str(dates[i]))
        except (ValueError, TypeError):
            continue
        stats.setdefault(wd, []).append(bool(up_next[i]))
    return {wd: sum(v) / len(v) for wd, v in stats.items() if len(v) >= 2}


def _weekday(yyyymmdd: str) -> int:
    """YYYYMMDD → 周几（0=周一 … 4=周五；周末返回 5+ 由调用方自然排除）"""
    import datetime
    return datetime.datetime.strptime(yyyymmdd, "%Y%m%d").weekday()


class Strategy(ABaseStrategy):
    """周几效应策略"""

    params = (
        ("weeks", 8), ("recalc_days", 20), ("min_prob", 0.5),
        ("hold_n", 10), ("min_bars", 60),
    )

    def __init__(self):
        self._probs: dict[int, float] = {}
        self._last_calc = -10 ** 9

    def _ensure_probs(self) -> None:
        """把 Backtrader 数值日期转成统计函数需要的日期字符串。"""
        idx = len(self)
        if self._probs and idx - self._last_calc < self.p.recalc_days:
            return
        dates = np.array([bt.num2date(d).strftime("%Y%m%d")
                          for d in self.data.datetime.array[:idx]], dtype=str)
        closes = np.asarray(self.data.close.array[:idx], dtype=float)
        self._probs = weekday_probs(dates, closes, self.p.weeks * 5)
        self._last_calc = idx

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        self._ensure_probs()
        close = float(self.data.close[0])
        prev_close = float(self.data.close[-1])
        open_ = float(self.data.open[0])
        # 内建出场：跌破前 hold_n 日最低（不含当前 bar）
        hold_low = min(float(self.data.low[-i]) for i in range(1, self.p.hold_n + 1))
        if self.position and close < hold_low:
            self._signal("sell", f"收盘跌破前{self.p.hold_n}日最低 {close:.2f}<{hold_low:.2f}")
            return
        # 买入三条件（abu 同构）：昨天下跌 / 今天开盘也下跌 / 明天是高概率周几
        if prev_close >= close:
            return  # 今天已经上涨 → 不满足"昨日跌+今开低"的回调语境
        if not (prev_close < float(self.data.close[-2]) and open_ < prev_close):
            return
        if not self.position:
            tmr_wd = (_weekday(self.data.datetime.date(0).strftime("%Y%m%d")) + 1) % 7
            if tmr_wd > 4:
                return  # 明天是周末
            p = self._probs.get(tmr_wd, 0.0)
            if self._probs and p == max(self._probs.values()) and p >= self.p.min_prob:
                self._signal("buy", f"周几效应：明日周{tmr_wd + 1}历史上涨概率 {p:.0%}，"
                                    f"昨跌今开低(今开{open_:.2f}<昨收{prev_close:.2f})")
