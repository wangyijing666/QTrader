"""
黄金坑战法（MA20 穿越 + 黄金坑形态过滤）

来源：B站《黄金坑战法》BV1Cuuq6PErv（UP：澜庭观盘），契约见
`spec/planned (待实现)/02-20-黄金坑战法策略SPEC.md`。

一句话：**只在「前期拉升 → 横盘平台 → 放量长上影（洗盘）」形态成立后，
等收盘价上穿 MA20 买入；收盘价跌破 MA20 卖出**（止损止盈合一）。

买卖点（确定）：
  买点：close 上穿 MA20（前一根 ≤ MA20、当根 > MA20），且连续 confirm_days
        根收盘 ≥ MA20（默认 2，对应"保持两到三天不跌破"）
  卖点：close 跌破 MA20——唯一卖点，不设独立止盈

形态过滤（可关）：
  1. 前期拉升：窗口内最低点到其后最高点涨幅 ≥ pullback_gain
  2. 横盘平台：拉升顶与上影日之间存在振幅 ≤ platform_max_range、
     长度 ≥ platform_min_days 的窄幅区间
  3. 放量长上影：上影 ≥ shadow_ratio × 实体、占振幅 ≥ 30%，且量 ≥ 5 日均量 × vol_ratio
     （UP 主明确：无放量的上影线一律忽略）

分时真假坑判据（`classify_intraday_wash`，独立纯函数）：
  洗盘 = 盘中快速冲高至接近涨停 + 冲高在前半段 + 全天贴近均价线；
  出货 = 急拉慢跌（高点之后绝大部分时间在下行）。

类别：形态/波段；评价周期：日线。

实现形态遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(ABaseStrategy)：next() 由 Backtrader 驱动，累积数组后调用
  detect_pattern / sma 纯函数，signal_only 双用途
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import numpy as np
import backtrader as bt

from .base import ABaseStrategy
from .indicators import sma

logger = logging.getLogger(__name__)

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "黄金坑",
    "category": "pattern",
    "timeframe": "1d",
    "params": {
        "ma_period": 20, "confirm_days": 2, "use_pattern_filter": True,
        "min_bars": 90,
        "pullback_gain": 0.15, "pullback_lookback": 90,
        "platform_max_range": 0.12, "platform_min_days": 10,
        "shadow_ratio": 2.0, "vol_ratio": 1.5, "shadow_lookback": 60,
        "wash_dates": None,
    },
    "params_desc": {
        "ma_period": "生命线均线周期（买卖基准）",
        "confirm_days": "上穿后需连续站稳的天数",
        "use_pattern_filter": "是否要求黄金坑形态成立",
        "min_bars": "最小所需 K 线数",
        "pullback_gain": "前期拉升最小涨幅",
        "pullback_lookback": "拉升检测窗口（根）",
        "platform_max_range": "横盘平台最大振幅",
        "platform_min_days": "平台最少持续天数",
        "shadow_ratio": "长上影判定：上影 / 实体 倍数门槛",
        "vol_ratio": "放量判定：相对 5 日均量倍数门槛",
        "shadow_lookback": "放量长上影回看窗口（根）",
    },
    "logic": "黄金坑：拉升+横盘+放量长上影后收盘上穿MA20买入；收盘跌破MA20卖出",
}

_SHADOW_MIN_RANGE_PCT = 0.30
"""上影占当日振幅的最小比例（长上影判定的一部分）"""

_VOL_AVG_BARS = 5
"""放量比较所用的均量窗口（根）"""


# ── 形态检测纯函数 ──

def find_pullback_end(close: np.ndarray, end_idx: int, lookback: int,
                      min_gain: float) -> Optional[int]:
    """在 [end_idx-lookback+1, end_idx] 内检测「前期拉升」

    口径：窗口内最低点到其后最高点的涨幅 >= min_gain。
    返回该最高点下标（拉升顶），否则 None。
    """
    rng = find_pullback_range(close, end_idx, lookback, min_gain)
    return rng[1] if rng else None


def find_platform(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                  start_idx: int, end_idx: int,
                  max_range: float, min_days: int) -> Optional[tuple[int, int]]:
    """在 [start_idx, end_idx] 内找振幅 <= max_range 且长度 >= min_days 的横盘平台

    返回 (起点下标, 终点下标)；未找到返回 None。滑窗查找（序列长度有限，O(n^2) 可接受）。
    """
    if end_idx - start_idx + 1 < min_days:
        return None
    for s in range(start_idx, end_idx - min_days + 2):
        for e in range(s + min_days - 1, end_idx + 1):
            h = float(np.max(high[s:e + 1]))
            l = float(np.min(low[s:e + 1]))
            if l > 0 and (h - l) / l <= max_range:
                return (s, e)
    return None


def has_platform(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                 start_idx: int, end_idx: int,
                 max_range: float, min_days: int) -> bool:
    """[start_idx, end_idx] 内是否存在横盘平台（`find_platform` 的布尔封装）"""
    return find_platform(high, low, close, start_idx, end_idx,
                         max_range, min_days) is not None


def find_pullback_range(close: np.ndarray, end_idx: int, lookback: int,
                        min_gain: float) -> Optional[tuple[int, int]]:
    """找「前期拉升」区间：窗口内最低点 → 其后的最高点

    返回 (最低点下标, 最高点下标)；涨幅 < min_gain 则 None。
    """
    start = max(0, end_idx - lookback + 1)
    window = np.asarray(close[start:end_idx + 1], dtype=float)
    if window.size < 2:
        return None
    lo_off = int(np.argmin(window))
    hi_off = lo_off + int(np.argmax(window[lo_off:]))
    lo, hi = float(window[lo_off]), float(window[hi_off])
    if lo <= 0 or (hi - lo) / lo < min_gain:
        return None
    return (start + lo_off, start + hi_off)


def find_volume_shadow(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                       close: np.ndarray, volume: np.ndarray,
                       end_idx: int, lookback: int,
                       shadow_ratio: float, vol_ratio: float) -> Optional[int]:
    """在 [end_idx-lookback+1, end_idx] 内找最近的「放量长上影日」

    Returns: 该日下标，未找到返回 None。
    """
    start = max(_VOL_AVG_BARS, end_idx - lookback + 1)
    for k in range(end_idx, start - 1, -1):
        o, h, l, c = (float(open_[k]), float(high[k]),
                      float(low[k]), float(close[k]))
        rng = h - l
        if rng <= 0:
            continue
        upper = h - max(o, c)
        body = abs(c - o)
        # 长上影：上影显著长于实体，且占当日振幅达到门槛
        if upper < shadow_ratio * max(body, rng * 0.05):
            continue
        if upper / rng < _SHADOW_MIN_RANGE_PCT:
            continue
        # 放量：>= 前 5 日均量 × vol_ratio
        avg = float(np.mean(volume[k - _VOL_AVG_BARS:k]))
        if avg > 0 and float(volume[k]) >= avg * vol_ratio:
            return k
    return None


def detect_pattern(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                   close: np.ndarray, volume: np.ndarray, i: int,
                   *, pullback_lookback: int, pullback_gain: float,
                   platform_max_range: float, platform_min_days: int,
                   shadow_ratio: float, vol_ratio: float,
                   shadow_lookback: int) -> dict[str, Any]:
    """检测第 i 根之前是否形成黄金坑形态（拉升 → 平台 → 放量长上影）

    命中时额外返回各段边界（下标）与文字说明，供回测图表标注形态，
    让使用者能逐段核对算法识别是否符合预期。

    Returns:
        {"matched": bool, "reason": str,
         "shadow_idx": int|None, "pullback_peak": int|None,
         "pullback_start": int|None, "platform": (int, int)|None,
         "detail": str|None}
    """
    miss = {"matched": False, "shadow_idx": None, "pullback_peak": None,
            "pullback_start": None, "platform": None, "detail": None}

    k = find_volume_shadow(open_, high, low, close, volume, end_idx=i - 1,
                           lookback=shadow_lookback,
                           shadow_ratio=shadow_ratio, vol_ratio=vol_ratio)
    if k is None:
        return {**miss, "reason": "未见放量长上影"}

    p_range = find_pullback_range(close, k, lookback=pullback_lookback,
                                  min_gain=pullback_gain)
    if p_range is None:
        return {**miss, "reason": "未见前期拉升", "shadow_idx": k}
    p_start, peak = p_range

    plat = find_platform(high, low, close, peak + 1, k - 1,
                         platform_max_range, platform_min_days)
    if plat is None:
        return {**miss, "reason": "未见横盘平台", "shadow_idx": k,
                "pullback_peak": peak, "pullback_start": p_start}

    # 形态成立：汇总可标注的边界与文字说明（供图表逐段核对）
    base = float(close[p_start])
    peak_px = float(close[peak])
    gain_pct = (peak_px - base) / base * 100 if base > 0 else 0.0
    plat_days = plat[1] - plat[0] + 1
    avg_vol = float(np.mean(volume[k - _VOL_AVG_BARS:k])) if k >= _VOL_AVG_BARS else 0.0
    vol_ratio_actual = (float(volume[k]) / avg_vol) if avg_vol > 0 else 0.0
    rng = float(high[k]) - float(low[k])
    upper = float(high[k]) - max(float(open_[k]), float(close[k]))
    shadow_pct = (upper / rng * 100) if rng > 0 else 0.0

    detail = (f"前期拉升 {gain_pct:+.0f}% → 横盘 {plat_days} 天 → "
              f"放量长上影（量比 {vol_ratio_actual:.1f}x，上影占振幅 {shadow_pct:.0f}%）")
    return {"matched": True, "reason": "拉升+横盘+放量长上影",
            "shadow_idx": k, "pullback_peak": peak, "pullback_start": p_start,
            "platform": plat, "detail": detail}


def _last_cross_up(close: np.ndarray, ma: np.ndarray) -> Optional[int]:
    """最近一次收盘价上穿均线的下标（前一根 ≤ MA、当根 > MA）"""
    for j in range(len(close) - 1, 0, -1):
        if np.isnan(ma[j]) or np.isnan(ma[j - 1]):
            continue
        if close[j - 1] <= ma[j - 1] and close[j] > ma[j]:
            return j
    return None


def evaluate_bar(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                 close: np.ndarray, vol: np.ndarray, ma: np.ndarray, i: int,
                 *, params: dict[str, Any]) -> dict[str, Any]:
    """判断第 i 根 K 线是否产生买卖信号（纯函数）

    这是**回测与选股扫描共用的单一判定源**——`Strategy._next_logic` 与
    `scan_recent_buy` 都调它，避免两处口径漂移。只回答"这一根是否触发"，
    不管持仓状态（持仓约束由调用方处理）。

    Args:
        ma: 预先算好的均线序列（避免每次重算，扫描全序列时是 O(n^2)）

    Returns:
        {"signal": "buy" | "sell" | "hold", "reason": str}
    """
    ma_period = int(params["ma_period"])
    if np.isnan(ma[i]) or np.isnan(ma[i - 1]):
        return {"signal": "hold", "reason": ""}

    # 卖点：收盘价跌破均线
    if close[i] < ma[i] and close[i - 1] >= ma[i - 1]:
        return {"signal": "sell",
                "reason": f"收盘 {close[i]:.2f} 跌破 MA{ma_period} {ma[i]:.2f}"}

    # 买点：上穿 + 连续 confirm_days 根站稳（仅确认完成当根触发，天然不重复）
    d = int(params["confirm_days"])
    cross = _last_cross_up(close[:i + 1], ma[:i + 1])
    if cross is None or cross + d - 1 != i:
        return {"signal": "hold", "reason": ""}
    if not np.all(close[cross:cross + d] >= ma[cross:cross + d]):
        return {"signal": "hold", "reason": ""}

    reason = f"收盘 {close[i]:.2f} 上穿 MA{ma_period} {ma[i]:.2f}"
    shadow_idx: Optional[int] = None
    if params.get("use_pattern_filter", True):
        pat = detect_pattern(
            open_[:i + 1], high[:i + 1], low[:i + 1], close[:i + 1], vol[:i + 1], i,
            pullback_lookback=int(params["pullback_lookback"]),
            pullback_gain=float(params["pullback_gain"]),
            platform_max_range=float(params["platform_max_range"]),
            platform_min_days=int(params["platform_min_days"]),
            shadow_ratio=float(params["shadow_ratio"]),
            vol_ratio=float(params["vol_ratio"]),
            shadow_lookback=int(params["shadow_lookback"]),
        )
        if not pat["matched"]:
            return {"signal": "hold", "reason": ""}
        reason += f" + 黄金坑（{pat['reason']}）"
        shadow_idx = pat["shadow_idx"]
    return {"signal": "buy", "reason": reason, "shadow_idx": shadow_idx}


def scan_recent_buy(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                    close: np.ndarray, vol: np.ndarray,
                    date_strs: list[str], *,
                    params: dict[str, Any], lookback_days: int = 5) -> list[dict[str, Any]]:
    """扫描序列末尾 lookback_days 根内的买入信号（供全市场选股用）

    Args:
        params: 同 `evaluate_bar`；`min_bars` 未给时用 90
        lookback_days: 回看根数（"近 N 日 buy"的 N）

    Returns:
        [{"date", "signal", "reason", "price"}, ...]，无命中返回 []
    """
    n = len(close)
    if n < int(params.get("min_bars", 90)):
        return []
    ma = sma(np.asarray(close, dtype=float), int(params["ma_period"]))
    hits: list[dict[str, Any]] = []
    for i in range(max(0, n - lookback_days), n):
        r = evaluate_bar(open_, high, low, close, vol, ma, i, params=params)
        if r["signal"] == "buy":
            hits.append({"date": date_strs[i], "signal": "buy",
                         "reason": r["reason"], "price": float(close[i])})
    return hits


# ── 分时真假坑判据 ──

def classify_intraday_wash(bars: dict[str, Any], *, limit_pct: float = 0.09,
                           early_ratio: float = 0.5, vwap_tol: float = 0.01,
                           fall_ratio: float = 0.6) -> dict[str, Any]:
    """判定某日分钟序列的主力意图

    Args:
        bars: {"close", "high", "volume", "pre_close"} 的数组（分钟级）
        limit_pct: 「快速冲高至接近涨停」的涨幅门槛
        early_ratio: 冲高点必须出现在前此比例内（"瞬间拉板"）
        vwap_tol: 收盘价相对当日均价（VWAP）的最大偏离
        fall_ratio: 高点之后下跌步数占比门槛（"慢跌"）

    Returns:
        {"verdict": "wash" | "distribution" | "unknown", "reason": str, "metrics": dict}
    """
    close = np.asarray(bars["close"], dtype=float)
    if close.size == 0:
        return {"verdict": "unknown", "reason": "无数据", "metrics": {}}
    high = np.asarray(bars.get("high", close), dtype=float)
    vol = np.asarray(bars.get("volume", np.ones_like(close)), dtype=float)
    pre = bars.get("pre_close")
    base = float(pre) if pre else float(close[0])
    if base <= 0 or close.size < 10:
        return {"verdict": "unknown", "reason": "数据不足", "metrics": {}}

    n = close.size
    peak_idx = int(np.argmax(high))
    peak_gain = float(high[peak_idx]) / base - 1.0
    total_vol = float(vol.sum())
    vwap = (float((close * vol).sum()) / total_vol) if total_vol > 0 else float(close.mean())
    close_dev = abs(float(close[-1]) - vwap) / vwap if vwap > 0 else 1.0

    metrics = {"peak_gain": round(peak_gain, 4),
               "peak_position": round(peak_idx / n, 3),
               "close_vs_vwap": round(close_dev, 4), "vwap": round(vwap, 3)}

    # 洗盘：盘中瞬间拉板 + 高点在前半段 + 全天贴近均价线
    if (peak_gain >= limit_pct and peak_idx / n <= early_ratio
            and close_dev <= vwap_tol):
        return {"verdict": "wash",
                "reason": f"盘中冲高 {peak_gain:.1%}（前 {peak_idx / n:.0%} 时段）"
                          f"且收盘贴近均价（偏离 {close_dev:.2%}）",
                "metrics": metrics}

    # 出货：急拉慢跌——高点之后绝大部分时间在下行
    after = close[peak_idx:]
    if after.size >= 5:
        down = int((np.diff(after) < 0).sum())
        ratio = down / (after.size - 1)
        metrics["fall_ratio"] = round(ratio, 3)
        if ratio >= fall_ratio:
            return {"verdict": "distribution",
                    "reason": f"高点之后 {ratio:.0%} 时段下行（急拉慢跌）",
                    "metrics": metrics}

    return {"verdict": "unknown", "reason": "形态不明确", "metrics": metrics}


# ── 图表形态标注（回测可插拔：引擎按策略 key 调用） ──

def calc_pattern_marks(kline: dict[str, Any], merged: dict[str, Any],
                       signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为每个买入信号标出「前期拉升 / 横盘平台 / 放量长上影」各段边界

    供前端在 K 线上逐段高亮并附文字说明，使用者可据此核对算法识别是否符合预期
    （黄金坑形态的可视化验证）。计算失败时返回空列表。
    """
    try:
        dates = [str(d) for d in kline["dates"]]
        idx_of = {d: i for i, d in enumerate(dates)}
        close = np.asarray(kline["close"], dtype=float)
        high = np.asarray(kline["high"], dtype=float)
        low = np.asarray(kline["low"], dtype=float)
        open_ = np.asarray(kline["open"], dtype=float)
        # 用 `is not None` 而非真值判断：volume 可能是 ndarray，多元素数组求布尔值会抛错
        raw_vol = kline.get("volume")
        vol = (np.asarray(raw_vol, dtype=float)
               if raw_vol is not None else np.ones_like(close))

        marks: list[dict[str, Any]] = []
        for sig in signals:
            if sig.get("signal") != "buy":
                continue
            i = idx_of.get(str(sig.get("date")))
            if i is None:
                continue
            r = detect_pattern(
                open_, high, low, close, vol, i,
                pullback_lookback=int(merged.get("pullback_lookback", 90)),
                pullback_gain=float(merged.get("pullback_gain", 0.15)),
                platform_max_range=float(merged.get("platform_max_range", 0.12)),
                platform_min_days=int(merged.get("platform_min_days", 10)),
                shadow_ratio=float(merged.get("shadow_ratio", 2.0)),
                vol_ratio=float(merged.get("vol_ratio", 1.5)),
                shadow_lookback=int(merged.get("shadow_lookback", 60)),
            )
            if not r["matched"]:
                continue
            marks.append({
                "buy_date": dates[i],
                "pullback_start": dates[r["pullback_start"]],
                "pullback_peak": dates[r["pullback_peak"]],
                "platform_start": dates[r["platform"][0]],
                "platform_end": dates[r["platform"][1]],
                "shadow_date": dates[r["shadow_idx"]],
                "detail": r["detail"],
            })
        return marks
    except Exception:
        logger.exception("黄金坑形态标注计算失败，置空")
        return []


class Strategy(ABaseStrategy):
    """黄金坑战法（Backtrader 原生形态）

    与全市场选股的 scan_recent_buy 共用同一套核心算法（sma / detect_pattern），
    只是由 Backtrader 的 next() 驱动。signal_only 双用途：
      - signal_only=False(回测): 信号记录到 bt_signals，由回测引擎统一撮合
      - signal_only=True(信号评估): 最新信号存 latest_signal，不下单
    """

    params = (
        ("ma_period", 20), ("confirm_days", 2), ("use_pattern_filter", True),
        ("min_bars", 90),
        ("pullback_gain", 0.15), ("pullback_lookback", 90),
        ("platform_max_range", 0.12), ("platform_min_days", 10),
        ("shadow_ratio", 2.0), ("vol_ratio", 1.5), ("shadow_lookback", 60),
        ("wash_dates", None),
    )

    def __init__(self):
        self._open: list[float] = []
        self._high: list[float] = []
        self._low: list[float] = []
        self._close: list[float] = []
        self._vol: list[float] = []
        self._dates: list[str] = []

    def _eval_params(self) -> dict[str, Any]:
        """当前参数转成 evaluate_bar 所需形式（回测与选股扫描共用同一份）"""
        return {
            "ma_period": self.p.ma_period,
            "confirm_days": self.p.confirm_days,
            "use_pattern_filter": self.p.use_pattern_filter,
            "min_bars": self.p.min_bars,
            "pullback_gain": self.p.pullback_gain,
            "pullback_lookback": self.p.pullback_lookback,
            "platform_max_range": self.p.platform_max_range,
            "platform_min_days": self.p.platform_min_days,
            "shadow_ratio": self.p.shadow_ratio,
            "vol_ratio": self.p.vol_ratio,
            "shadow_lookback": self.p.shadow_lookback,
        }

    # ── 主逻辑 ──

    def _next_logic(self):
        self._dates.append(self.data.datetime.date(0).strftime("%Y%m%d"))
        self._open.append(float(self.data.open[0]))
        self._high.append(float(self.data.high[0]))
        self._low.append(float(self.data.low[0]))
        self._close.append(float(self.data.close[0]))
        self._vol.append(float(self.data.volume[0]))

        n = len(self._close)
        if n < self.p.min_bars:
            return

        close = np.asarray(self._close, dtype=float)
        ma = sma(close, self.p.ma_period)
        i = n - 1
        r = evaluate_bar(
            np.asarray(self._open, dtype=float),
            np.asarray(self._high, dtype=float),
            np.asarray(self._low, dtype=float),
            close, np.asarray(self._vol, dtype=float), ma, i,
            params=self._eval_params(),
        )
        if r["signal"] == "hold":
            return
        # 持仓约束：空仓不卖、持仓不买（判定本身与持仓无关，见 evaluate_bar）
        if r["signal"] == "sell" and not self.position.size:
            return
        if r["signal"] == "buy" and self.position.size:
            return
        # 分时真假坑判据（可选）：要求异动日已被判为「洗盘」。
        # wash_dates 由外部对当日分钟数据跑 classify_intraday_wash 得到后注入；
        # 为 None 时跳过该层（仅用日线形态），见 02-20 spec §3.2。
        if (r["signal"] == "buy" and self.p.wash_dates is not None):
            sk = r.get("shadow_idx")
            if sk is None or self._dates[sk] not in set(self.p.wash_dates):
                return
            r["reason"] += "（分时=洗盘）"
        self._signal(r["signal"], r["reason"])
