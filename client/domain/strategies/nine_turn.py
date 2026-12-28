"""
神奇九转策略 — 反转（逆势）

基于 Tom DeMark 的 TD 序列（同花顺"神奇九转"口径）：
  上涨结构：连续 turn_count(9) 根收盘 > compare_period(4) 根前收盘 → 高九（顶部反转，卖出）
  下跌结构：连续 turn_count(9) 根收盘 < compare_period(4) 根前收盘 → 低九（底部反转，买入）
  中断即归零重计；信号在首次到达目标计数当根触发一次。

双模式（mode 参数切换，见 02-05-内置策略族SPEC §3.7）：
  simplified：信号 = Setup 首次到达 turn_count(9)（同花顺对齐）
  full      ：信号 = Countdown 首次到达 countdown_count(13)（原版 9+13，Setup 9 仅前置）

类别：反转；评价周期：分钟级（5m，1m 仅供展示）。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(bt.Strategy)：next() 由 Backtrader 驱动，收集数组后调用
  _core_signal（单一信号来源），signal_only 双用途

参数命名说明：min_bars 为最小所需 K 线数（预热）；period 为系统占用的
"K 线周期级别"字段，本策略周期由 strategy_loader 的 timeframe 决定，
故不使用 period 参数名（boll-band 历史 bug 教训，见 02-05-内置策略族SPEC §2.3）。
"""
import numpy as np
import backtrader as bt
from typing import Optional

from .indicators import nine_setup, nine_countdown
from .base import ABaseStrategy

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "神奇九转",
    "category": "indicator",
    "timeframe": "5m",
    "params": {"mode": "simplified", "compare_period": 4, "turn_count": 9,
               "countdown_count": 13, "perfect_setup": False,
               "countdown_deferral": False, "min_bars": 10,
               "trend_filter": "none"},
    "params_desc": {"mode": "版本: simplified=简化版9(同花顺) / full=原版9+13Countdown",
                    "compare_period": "Setup比较N根前收盘", "turn_count": "Setup目标长度",
                    "countdown_count": "Countdown目标长度(full)", "perfect_setup": "完美Setup过滤",
                    "countdown_deferral": "13vs8递延(full)", "min_bars": "最小所需K线数(需<compare_period+turn_count)",
                    "trend_filter": "趋势过滤: none(默认)/vmap(实验性右侧确认)"},
    "logic": "神奇九转：连续N根收盘>前4根收盘→高九卖出；<前4根收盘→低九买入。simplified信号=Setup9，full信号=Countdown13",
}


def _trend_ok(close: np.ndarray, volume: np.ndarray, td, i: int,
              direction: str, trend_filter: str) -> bool:
    """趋势过滤：trend_filter='vmap' 时做右侧确认（默认 none 直接放行）"""
    if trend_filter != "vmap":
        return True
    # 当日简化 VWAP = sum(close*volume)/sum(volume)（intraday_t 先例，按日重置）
    if td is not None and len(td) > i:
        cur = str(td[i])[:8]
        start = i
        while start > 0 and str(td[start - 1])[:8] == cur:
            start -= 1
    else:
        start = 0
    if volume is None:
        vwap = close[i]
    else:
        c = close[start:i + 1]
        v = volume[start:i + 1]
        denom = float(np.nansum(v))
        if denom <= 0:
            vwap = close[i]
        else:
            vwap = float(np.nansum(c * v) / denom)
    if direction == "buy":
        return close[i] >= vwap
    return close[i] <= vwap


def _core_signal(close, high, low, volume, td, i: int, params: dict) -> dict:
    """神奇九转核心信号逻辑（单一来源）

    由 bt.Strategy.next 调用（单一来源），避免 Backtrader 化后核心算法漂移。每次传入"截至当前的完整数组"，在 i 处判定是否首次到达
    目标计数（无前视）。

    Args:
        close/high/low: 截至当前的 K 线数组
        volume: 成交量数组（可为 None）
        td: trade_date 字符串数组（可为 None）
        i: 当前 bar 下标
        params: 合并后的策略参数

    Returns:
        {"signal": "buy"|"sell"|"hold", "reason": str}
    """
    close = np.asarray(close, dtype=float)
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    volume = np.asarray(volume, dtype=float) if volume is not None else None

    mode = params.get("mode", "simplified")
    compare_period = int(params.get("compare_period", 4))
    turn_count = int(params.get("turn_count", 9))
    countdown_count = int(params.get("countdown_count", 13))
    perfect_setup = bool(params.get("perfect_setup", False))
    countdown_deferral = bool(params.get("countdown_deferral", False))
    min_bars = int(params.get("min_bars", 10))
    trend_filter = params.get("trend_filter", "none")

    if i < min_bars:
        return {"signal": "hold"}
    if len(close) < i + 1:
        return {"signal": "hold"}

    up, down, p_up, p_down = nine_setup(close, compare_period, turn_count,
                                        high, low, perfect_setup)

    if mode == "full":
        buy_cd, sell_cd, buy_ok, sell_ok = nine_countdown(
            close, high, low, up, down, turn_count, countdown_count, countdown_deferral,
        )
        # 买入 = 下跌倒计时首次到达 countdown_count
        if (buy_cd[i] == countdown_count
                and (i == 0 or buy_cd[i - 1] < countdown_count)
                and (not countdown_deferral or buy_ok[i])
                and _trend_ok(close, volume, td, i, "buy", trend_filter)):
            return {"signal": "buy",
                    "reason": f"下跌倒计时{countdown_count}：低九后收盘≤2根前低累计{countdown_count}次，深度衰竭反转"}
        # 卖出 = 上涨倒计时首次到达 countdown_count
        if (sell_cd[i] == countdown_count
                and (i == 0 or sell_cd[i - 1] < countdown_count)
                and (not countdown_deferral or sell_ok[i])
                and _trend_ok(close, volume, td, i, "sell", trend_filter)):
            return {"signal": "sell",
                    "reason": f"上涨倒计时{countdown_count}：高九后收盘≥2根前高累计{countdown_count}次，深度衰竭反转"}
        return {"signal": "hold"}

    # simplified：信号 = Setup 首次到达 turn_count
    if up[i] == turn_count and (i == 0 or up[i - 1] < turn_count):
        if (not perfect_setup or p_up[i]) and _trend_ok(close, volume, td, i, "sell", trend_filter):
            return {"signal": "sell",
                    "reason": f"高九：连续{turn_count}根收盘>前{compare_period}根收盘，顶部反转"}
    if down[i] == turn_count and (i == 0 or down[i - 1] < turn_count):
        if (not perfect_setup or p_down[i]) and _trend_ok(close, volume, td, i, "buy", trend_filter):
            return {"signal": "buy",
                    "reason": f"低九：连续{turn_count}根收盘<前{compare_period}根收盘，底部反转"}
    return {"signal": "hold"}


class Strategy(ABaseStrategy):
    """神奇九转策略（Backtrader 原生形态）

    分钟线：next() 收集 close/high/low/volume/date 数组后调用 _core_signal，
    signal_only 双用途（回测收集 bt_signals / 信号评估取 latest_signal）。
    """

    params = (
        ("mode", "simplified"), ("compare_period", 4), ("turn_count", 9),
        ("countdown_count", 13), ("perfect_setup", False),
        ("countdown_deferral", False), ("min_bars", 10),
        ("trend_filter", "none"),
    )

    def __init__(self):
        self._close: list[float] = []
        self._high: list[float] = []
        self._low: list[float] = []
        self._vol: list[float] = []
        self._dates: list[str] = []

    def _next_logic(self):
        # 分钟线: datetime 含时分秒 → %Y%m%d%H%M%S（与 get_kline 分钟 dates 一致）
        date = self.data.datetime.datetime(0).strftime("%Y%m%d%H%M%S")
        close = float(self.data.close[0])
        high = float(self.data.high[0])
        low = float(self.data.low[0])
        vol = float(self.data.volume[0])
        self._close.append(close)
        self._high.append(high)
        self._low.append(low)
        self._vol.append(vol)
        self._dates.append(date)

        i = len(self._close) - 1
        params = {
            "mode": self.p.mode, "compare_period": self.p.compare_period,
            "turn_count": self.p.turn_count, "countdown_count": self.p.countdown_count,
            "perfect_setup": self.p.perfect_setup,
            "countdown_deferral": self.p.countdown_deferral,
            "min_bars": self.p.min_bars, "trend_filter": self.p.trend_filter,
        }
        result = _core_signal(
            self._close, self._high, self._low, self._vol,
            np.asarray(self._dates, dtype=str), i, params,
        )
        if result.get("signal", "hold") != "hold":
            self._signal(result["signal"], result["reason"])
