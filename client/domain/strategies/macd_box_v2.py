"""MACD 顶部削节箱体与底部承接箱体 v2（量能位置过滤）

在 v1（`macd_box`）基础上，**只对买点**追加两个"当时可知"的过滤条件：

  ① 量能趋势：近 5 日均量 / 近 20 日均量 >= `min_vol_trend`
  ② 位置分位：收盘价在近 60 日区间的分位 <= `max_pos_60d`

**依据**（`docs/2026-09-29-macd-box买卖点质量研究.md`，全市场 4161 只 / 111,368 个信号，
三个前瞻窗口同向）：

| 买点条件 | 保留率 | 前瞻10日收益 | 胜率 |
|---|---|---|---|
| 基线（v1） | 100% | +1.107% | 49.1% |
| 量能趋势≥1.2 且 低位≤30 | 6.6% | +4.953% | 63.2% |

研究同时给出一个**反例**：加均线趋势过滤（站上 MA20/MA60）会让买点**变差**
（+0.747% / 46.9%，低于基线）——该策略是均值回归抄底型，加均线等于把抄底变成追高。
故 v2 **不加任何均线条件**。

**卖出端与 v1 完全一致**（保持与 v1 对比时归因干净：差异只来自买点过滤）。

实现上 `from .macd_box import` 复用 v1 的纯函数，不复制判定逻辑——v1 若修正，
v2 自动跟随，不产生第二套口径。
"""
from __future__ import annotations

from typing import Any, Optional, Sequence

import numpy as np

from .base import ABaseStrategy
from .indicators import macd
from .macd_box import (
    _bars_since_last,
    detect_pin_bars as _v1_detect_pin_bars,
    evaluate_bar,
    scan_recent_buy as _v1_scan_recent_buy,
)
from .macd_box import STRATEGY_META as _V1_META

#: 位置分位窗口（根）
_POS_WINDOW = 60
#: 量能趋势的快/慢均量窗口（根）
_VOL_FAST = 5
_VOL_SLOW = 20

#: v2 新增的两个买点过滤参数默认值
DEFAULT_MIN_VOL_TREND = 1.2
DEFAULT_MAX_POS_60D = 30.0

STRATEGY_META = {
    "name": "MACD 箱体 v2（量能位置过滤）",
    "category": "indicator",
    "timeframe": "1d",
    "params": {**_V1_META["params"],
               "min_vol_trend": DEFAULT_MIN_VOL_TREND,
               "max_pos_60d": DEFAULT_MAX_POS_60D},
    "params_desc": {**_V1_META["params_desc"],
                    "min_vol_trend": "买点量能趋势门槛(近5日均量/近20日均量，<=0 关闭)",
                    "max_pos_60d": "买点位置分位上限(收盘价在近60日区间分位，>=100 关闭)"},
    "logic": ("红柱品字形跌破箱体下沿卖出(与 v1 相同); "
              "绿柱品字形放量突破上沿买入, 且要求量能趋势与低位(全市场实测买点胜率 49.1%→63.2%)"),
}


def _buy_filter_ok(close: np.ndarray, vol: np.ndarray, i: int,
                   min_vol_trend: float, max_pos_60d: float) -> bool:
    """买点过滤：量能趋势 + 位置分位（只用到第 i 根及之前的数据）

    两个条件都可关闭（`min_vol_trend<=0` / `max_pos_60d>=100`），关闭后
    行为退化为 v1（便于做对照实验）。

    数据不足（`i < 60`）时返回 False —— 位置分位需要 60 根窗口，不拿不完整
    窗口下判断（保守：少发一个信号，好过发错的）。

    Args:
        close: 收盘价序列（至少到第 i 根）
        vol: 成交量序列（至少到第 i 根）
        i: 当前 bar 下标
        min_vol_trend: 量能趋势下限（<=0 关闭）
        max_pos_60d: 位置分位上限（>=100 关闭）

    Returns:
        True 表示通过全部启用的条件
    """
    n = i + 1
    if n < _POS_WINDOW:
        return False

    if min_vol_trend and min_vol_trend > 0:
        if n < _VOL_SLOW:
            return False
        avg_slow = float(np.nanmean(vol[i - _VOL_SLOW:i]))
        avg_fast = float(np.nanmean(vol[i - _VOL_FAST:i]))
        if avg_slow <= 0 or avg_fast / avg_slow < float(min_vol_trend):
            return False

    if max_pos_60d is not None and float(max_pos_60d) < 100:
        w = close[i - _POS_WINDOW:i + 1]
        lo, hi = float(np.min(w)), float(np.max(w))
        if hi <= lo:
            return False
        if (float(close[i]) - lo) / (hi - lo) * 100 > float(max_pos_60d):
            return False
    return True


def detect_pin_bars(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                    hist: np.ndarray, expiry: int = 12, min_strength: float = 0.6,
                    vol: Optional[np.ndarray] = None, min_volume_ratio: float = 1.0,
                    min_vol_trend: float = DEFAULT_MIN_VOL_TREND,
                    max_pos_60d: float = DEFAULT_MAX_POS_60D) -> dict:
    """v1 的全序列标注 + **买点过滤**（供回测图表，卖出标记不受影响）

    与 v1 的差异：多一个 `close` 参数（位置分位需要收盘价序列）。图表的 B/S
    标注必须与回测实际成交同口径，否则会出现"图上标的买点 ≠ 实际买入"。

    Returns:
        与 v1 同构：{"red_centers": [...], "green_centers": [...], "signals": [...]}
        （signals 中 type=="buy" 的已按过滤条件剔除）
    """
    res = _v1_detect_pin_bars(high, low, hist, expiry=expiry,
                              min_strength=min_strength, vol=vol,
                              min_volume_ratio=min_volume_ratio)
    if vol is None or close is None:
        return res
    close_a = np.asarray(close, dtype=float)
    vol_a = np.asarray(vol, dtype=float)
    res["signals"] = [
        s for s in res["signals"]
        if s.get("type") != "buy"
        or _buy_filter_ok(close_a, vol_a, int(s["idx"]), min_vol_trend, max_pos_60d)
    ]
    return res


def scan_recent_buy(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                    vol: np.ndarray, date_strs: list, *,
                    params: dict, lookback_days: int = 5) -> list:
    """v1 的选股口径 + **买点过滤**（供全市场选股）

    先走 v1 的 `scan_recent_buy` 拿到买点（含"首次突破"去重），再按
    (date → 下标) 回查位置做过滤 —— 不复制 v1 的扫描逻辑。
    """
    hits = _v1_scan_recent_buy(high, low, close, vol, date_strs,
                               params=params, lookback_days=lookback_days)
    if not hits:
        return []
    close_a = np.asarray(close, dtype=float)
    vol_a = np.asarray(vol, dtype=float)
    idx_of = {str(d): i for i, d in enumerate(date_strs)}
    mvt = float(params.get("min_vol_trend", DEFAULT_MIN_VOL_TREND))
    mp = float(params.get("max_pos_60d", DEFAULT_MAX_POS_60D))

    kept: list = []
    for h in hits:
        i = idx_of.get(str(h.get("date")))
        if i is None:
            continue
        if _buy_filter_ok(close_a, vol_a, i, mvt, mp):
            kept.append(h)
    return kept


class Strategy(ABaseStrategy):
    """MACD 品字形箱体策略 v2（买点加量能趋势 + 低位过滤）

    与 v1 的 `Strategy` 逐行同构，**唯一差异**是买入信号追加
    `_buy_filter_ok`（卖出、去抖、信号记录口径完全一致）。
    """
    params = (
        ("macd_fast", 12), ("macd_slow", 26), ("macd_signal", 9),
        ("min_bars", 30), ("debounce_bars", 12), ("box_expiry", 12),
        ("min_strength", 0.6), ("min_volume_ratio", 1.0),
        ("min_vol_trend", DEFAULT_MIN_VOL_TREND),
        ("max_pos_60d", DEFAULT_MAX_POS_60D),
    )

    def __init__(self):
        self._close: list[float] = []
        self._high: list[float] = []
        self._low: list[float] = []
        self._vol: list[float] = []
        self._dates: list[str] = []
        self._last_buy_date: str | None = None
        self._last_sell_date: str | None = None

    def _next_logic(self):
        date = self.data.datetime.date(0).strftime("%Y%m%d")
        close = float(self.data.close[0])
        high = float(self.data.high[0])
        low = float(self.data.low[0])
        vol = float(self.data.volume[0])
        self._close.append(close)
        self._high.append(high)
        self._low.append(low)
        self._vol.append(vol)
        self._dates.append(date)

        if len(self._close) < self.p.min_bars:
            return
        close_a = np.asarray(self._close)
        high_a = np.asarray(self._high)
        low_a = np.asarray(self._low)
        vol_a = np.asarray(self._vol)
        dates_a = np.asarray(self._dates, dtype=str)

        dif, dea, hist = macd(close_a, fast=self.p.macd_fast,
                              slow=self.p.macd_slow, signal=self.p.macd_signal)
        i = len(close_a) - 1
        if i < 5 or np.isnan(hist[i]):
            return

        # 判定走共用纯函数（与全市场选股同一口径，避免两套逻辑漂移）
        r = evaluate_bar(high_a, low_a, close_a, vol_a, hist, i,
                         box_expiry=self.p.box_expiry,
                         min_strength=self.p.min_strength,
                         min_volume_ratio=self.p.min_volume_ratio)
        if r["signal"] == "hold":
            return

        # v2 的唯一差异：买入信号追加量能趋势 + 低位过滤（卖出端不设条件）
        if r["signal"] == "buy" and not _buy_filter_ok(
                close_a, vol_a, i, self.p.min_vol_trend, self.p.max_pos_60d):
            return

        # 去抖：同方向信号需间隔 debounce_bars 根
        if r["signal"] == "sell":
            if (self._last_sell_date is not None and
                    _bars_since_last(dates_a, self._last_sell_date) < self.p.debounce_bars):
                return
            self._last_sell_date = date
        else:
            if (self._last_buy_date is not None and
                    _bars_since_last(dates_a, self._last_buy_date) < self.p.debounce_bars):
                return
            self._last_buy_date = date
        self._signal(r["signal"], r["reason"])
