"""
分时做 T 策略 — 日内回转交易信号评估

核心框架：三重验证（量价 + MACD 红绿柱 + 形态）
评价周期：1 分钟 K 线（分时图）

信号清单（按优先级排列）：
  买入（做正 T）：
    1. 水上金叉 + 放量 → 买入
    2. 该绿不绿 → 买入
    3. N字上涨 + 放量 → 买入
  卖出（做反 T）：
    1. 水下死叉 + 放量 → 卖出
    2. 顶背离 + 缩量 → 卖出
    3. 量价背离（遇压力位）→ 卖出
    4. 乖离率 > 3% + 缩量 → 卖出
    5. 该红不红 → 卖出
"""
import numpy as np
import backtrader as bt
from typing import Optional

from .indicators import macd
from .base import ABaseStrategy

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "分时做T系统：量价+MACD红绿柱",
    "category": "indicator",
    "timeframe": "1m",
    "params": {"macd_fast": 12, "macd_slow": 26, "macd_signal": 9,
               "min_bars": 30, "debounce_bars": 15, "position_pct": 0.1,
               "min_signal_strength": 0.3},
    "params_desc": {"macd_fast": "MACD 快线周期", "macd_slow": "MACD 慢线周期",
                    "macd_signal": "MACD 信号线周期", "min_bars": "最小所需 K 线数",
                    "debounce_bars": "同方向信号防重复间隔(根)", "position_pct": "每次回转仓位比例",
                    "min_signal_strength": "信号强度过滤阈值"},
    "logic": "三重验证（量价+MACD红绿柱+形态）日内做T：水上金叉+放量买入，水下死叉/顶背离/量价背离/乖离率卖出",
}


def _bars_since_last(td, last_date) -> int:
    """距上次触发日期经过的 bar 数（基于当前窗口 trade_date 序列）

    H2：滚动窗口下绝对 bar 下标恒定，改用日期键；上次日期已滚出窗口时
    视为远超 debounce，返回极大值。
    """
    td_str = [str(x) for x in td]
    try:
        last_pos = len(td_str) - 1 - td_str[::-1].index(str(last_date))
    except ValueError:
        return 10 ** 9
    return len(td_str) - 1 - last_pos


def _is_above_zero(dif: np.ndarray, dea: np.ndarray, i: int) -> bool:
    """判断 DIF 和 DEA 是否在零轴之上"""
    return not np.isnan(dif[i]) and not np.isnan(dea[i]) and dif[i] > 0 and dea[i] > 0


def _is_below_zero(dif: np.ndarray, dea: np.ndarray, i: int) -> bool:
    """判断 DIF 和 DEA 是否在零轴之下"""
    return not np.isnan(dif[i]) and not np.isnan(dea[i]) and dif[i] < 0 and dea[i] < 0


def _check_golden_cross(dif: np.ndarray, dea: np.ndarray, i: int, lookback: int = 3) -> bool:
    """检测金叉：DIF 从下方上穿 DEA（发生在最近 lookback 根内）"""
    for j in range(max(1, i - lookback + 1), i + 1):
        if (not np.isnan(dif[j]) and not np.isnan(dea[j])
                and not np.isnan(dif[j - 1]) and not np.isnan(dea[j - 1])):
            if dif[j - 1] <= dea[j - 1] and dif[j] > dea[j]:
                return True
    return False


def _check_death_cross(dif: np.ndarray, dea: np.ndarray, i: int, lookback: int = 3) -> bool:
    """检测死叉：DIF 从上方下穿 DEA（发生在最近 lookback 根内）"""
    for j in range(max(1, i - lookback + 1), i + 1):
        if (not np.isnan(dif[j]) and not np.isnan(dea[j])
                and not np.isnan(dif[j - 1]) and not np.isnan(dea[j - 1])):
            if dif[j - 1] >= dea[j - 1] and dif[j] < dea[j]:
                return True
    return False


def _check_top_divergence(close: np.ndarray, dif: np.ndarray,
                           i: int, lookback: int = 15) -> dict:
    """检测顶背离：股价创新高但 MACD 黄白线未创新高

    Returns:
        {"found": bool, "strength": float}  strength: 0~1
    """
    if i < lookback:
        return {"found": False, "strength": 0.0}

    # 找最近 lookback 根内的最高价及其位置
    window_close = close[max(0, i - lookback): i + 1]
    window_dif = dif[max(0, i - lookback): i + 1]

    if len(window_close) < 5:
        return {"found": False, "strength": 0.0}

    # 股价创新高：当前价为窗口内最高
    if close[i] < np.nanmax(window_close[:-1]):
        return {"found": False, "strength": 0.0}

    # 检查 DIF 是否也创新高
    # 排除 NaN 后比较
    valid_dif = window_dif[~np.isnan(window_dif)]
    if len(valid_dif) < 3:
        return {"found": False, "strength": 0.0}

    dif_now = dif[i]
    dif_peak_before = np.nanmax(window_dif[:-1])

    if np.isnan(dif_now) or np.isnan(dif_peak_before):
        return {"found": False, "strength": 0.0}

    if dif_now >= dif_peak_before * 0.98:  # 接近或超过前高
        return {"found": False, "strength": 0.0}

    # 背离强度：DIF 差距越大强度越高
    strength = min(abs(dif_peak_before - dif_now) / max(abs(dif_peak_before), 0.001), 1.0)
    return {"found": True, "strength": strength}


def _check_bottom_divergence(close: np.ndarray, dif: np.ndarray,
                              i: int, lookback: int = 15) -> dict:
    """检测底背离：股价创新低但 MACD 黄白线未创新低

    Returns:
        {"found": bool, "strength": float}
    """
    if i < lookback:
        return {"found": False, "strength": 0.0}

    window_close = close[max(0, i - lookback): i + 1]
    window_dif = dif[max(0, i - lookback): i + 1]

    if len(window_close) < 5:
        return {"found": False, "strength": 0.0}

    # 股价创新低
    if close[i] > np.nanmin(window_close[:-1]):
        return {"found": False, "strength": 0.0}

    valid_dif = window_dif[~np.isnan(window_dif)]
    if len(valid_dif) < 3:
        return {"found": False, "strength": 0.0}

    dif_now = dif[i]
    dif_trough_before = np.nanmin(window_dif[:-1])

    if np.isnan(dif_now) or np.isnan(dif_trough_before):
        return {"found": False, "strength": 0.0}

    if dif_now <= dif_trough_before * 1.02:
        return {"found": False, "strength": 0.0}

    strength = min(abs(dif_now - dif_trough_before) / max(abs(dif_trough_before), 0.001), 1.0)
    return {"found": True, "strength": strength}


def _check_deviation(close: np.ndarray,
                      volume: np.ndarray, i: int, lookback: int = 10) -> dict:
    """检测乖离率：现价偏离 VWAP 超过 3% 且缩量

    Uses simplified VWAP = sum(close*volume)/sum(volume) for robustness.
    Only triggers when deviation is in a reasonable range (3%~20%).
    """
    if i < 10:
        return {"found": False, "deviation_pct": 0.0, "volume_shrinking": False}

    vol = volume[: i + 1]
    if np.nansum(vol) <= 0:
        return {"found": False, "deviation_pct": 0.0, "volume_shrinking": False}

    # VWAP = sum(close * volume) / sum(volume)
    vwap = np.nansum(close[: i + 1] * vol) / np.nansum(vol)
    if vwap <= 0:
        return {"found": False, "deviation_pct": 0.0, "volume_shrinking": False}

    deviation = (close[i] - vwap) / vwap * 100

    # 判断缩量：近 5 根的平均量 < 之前 10 根的平均量
    if i >= 15:
        recent_vol = np.nanmean(volume[i - 4: i + 1])
        prev_vol = np.nanmean(volume[max(0, i - 14): i - 4])
    else:
        recent_vol = np.nanmean(volume[: i + 1])
        prev_vol = recent_vol

    shrinking = prev_vol > 0 and recent_vol < prev_vol * 0.8

    # 仅在乖离率 3%~20% 范围内触发（排除异常值）
    found = 3.0 < abs(deviation) < 20.0 and shrinking

    return {
        "found": found,
        "deviation_pct": round(deviation, 2),
        "volume_shrinking": shrinking,
    }


def _check_vol_price_divergence(close: np.ndarray, volume: np.ndarray,
                                 i: int, lookback: int = 10) -> dict:
    """检测量价背离：价格上涨但成交量萎缩

    Returns:
        {"found": bool, "strength": float}
    """
    if i < lookback:
        return {"found": False, "strength": 0.0}

    # 价格在涨：当前价比 lookback 前高
    if close[i] <= close[max(0, i - lookback)]:
        return {"found": False, "strength": 0.0}

    # 量在缩：最近 5 根均量 < 之前 lookback 根均量
    recent_vol = np.nanmean(volume[max(0, i - 4): i + 1])
    prev_vol = np.nanmean(volume[max(0, i - lookback): max(0, i - 4)])

    if prev_vol <= 0:
        return {"found": False, "strength": 0.0}

    vol_ratio = recent_vol / prev_vol
    if vol_ratio > 0.8:
        return {"found": False, "strength": 0.0}

    strength = min((1 - vol_ratio) * 2, 1.0)
    return {"found": True, "strength": strength}


def _check_volume_confirmation(volume: np.ndarray, i: int, lookback: int = 10) -> dict:
    """检测放量：当前量 > 之前 lookback 根均量的 1.2 倍

    Returns:
        {"confirmed": bool, "ratio": float}
    """
    if i < 1:
        return {"confirmed": False, "ratio": 0.0}

    recent_vol = volume[i]
    prev_avg = np.nanmean(volume[max(0, i - lookback): i])

    if prev_avg <= 0:
        return {"confirmed": False, "ratio": 0.0}

    ratio = recent_vol / prev_avg
    return {"confirmed": ratio > 1.2, "ratio": round(ratio, 2)}


def _check_should_green_not_green(hist: np.ndarray, i: int, lookback: int = 20) -> dict:
    """检测该绿不绿：红柱理应变绿但没变绿，重新变长

    算法：
      1. 在最近 lookback 根中找到红柱峰值
      2. 峰值后红柱缩短（hist 递减），但始终保持在正值
      3. 递减到谷底后重新开始增长（重新变长）

    Returns:
        {"found": bool, "strength": float}
    """
    if i < 5:
        return {"found": False, "strength": 0.0}

    start = max(0, i - lookback)
    window = hist[start: i + 1]
    if len(window) < 5:
        return {"found": False, "strength": 0.0}

    # 窗口内必须有红柱（正值）
    pos_mask = window > 0
    if not np.any(pos_mask):
        return {"found": False, "strength": 0.0}

    # 找峰值（最大红柱）
    peak_local = np.argmax(window)
    peak_val = window[peak_local]
    if peak_val <= 0:
        return {"found": False, "strength": 0.0}

    # 峰值不能是最新的位置（需要看到后续的缩短和再增长）
    if peak_local >= len(window) - 3:
        return {"found": False, "strength": 0.0}

    # 峰值后找到谷底（降转升的转折点）
    after_peak = window[peak_local:]
    trough_local = np.argmin(after_peak)
    trough_val = after_peak[trough_local]

    # 谷底必须在零轴之上（没有变成绿柱）
    if trough_val <= 0:
        return {"found": False, "strength": 0.0}

    # 当前位置必须在谷底之上（重新变长）
    current_val = window[-1]
    if current_val <= trough_val:
        return {"found": False, "strength": 0.0}

    # 谷底必须在 current 之前（确实有反弹）
    global_trough = start + peak_local + trough_local
    if global_trough >= i:
        return {"found": False, "strength": 0.0}

    # 强度 = 反弹幅度 / 前一段跌幅（越大越好）
    decline = peak_val - trough_val
    rise = current_val - trough_val
    if decline <= 0 or rise <= 0:
        return {"found": False, "strength": 0.0}
    strength = min(rise / max(decline, 0.001), 1.0)

    return {"found": True, "strength": strength}


def _check_should_red_not_red(hist: np.ndarray, i: int, lookback: int = 20) -> dict:
    """检测该红不红：绿柱理应变红但没变红，重新变长（绝对值方向）

    算法：
      1. 在最近 lookback 根中找到绿柱谷值（hist 最小值）
      2. 谷值后绿柱缩短（|hist| 递减），但始终保持在负值
      3. 递减到峰值后重新开始增长（|hist| 重新变长）

    Returns:
        {"found": bool, "strength": float}
    """
    if i < 5:
        return {"found": False, "strength": 0.0}

    start = max(0, i - lookback)
    window = hist[start: i + 1]
    if len(window) < 5:
        return {"found": False, "strength": 0.0}

    # 窗口内必须有绿柱（负值）
    neg_mask = window < 0
    if not np.any(neg_mask):
        return {"found": False, "strength": 0.0}

    # 找谷值（最小绿柱）
    trough_local = np.argmin(window)
    trough_val = window[trough_local]
    if trough_val >= 0:
        return {"found": False, "strength": 0.0}

    # 谷值不能是最新的位置
    if trough_local >= len(window) - 3:
        return {"found": False, "strength": 0.0}

    # 谷值后找峰值（降转升的转折点，即 |hist| 最小点）
    after_trough = window[trough_local:]
    # 找最接近零轴的位置（|hist| 最小）
    peak_local_abs = np.argmin(np.abs(after_trough))
    peak_val = after_trough[peak_local_abs]

    # 峰值必须在零轴之下（没有变成红柱）
    if peak_val >= 0:
        return {"found": False, "strength": 0.0}

    # 当前位置比峰值更负（重新变长）
    current_val = window[-1]
    if current_val >= peak_val:
        return {"found": False, "strength": 0.0}

    # 强度
    decline_abs = abs(trough_val) - abs(peak_val)
    rise_abs = abs(current_val) - abs(peak_val)
    if decline_abs <= 0 or rise_abs <= 0:
        return {"found": False, "strength": 0.0}
    strength = min(rise_abs / max(decline_abs, 0.001), 1.0)

    return {"found": True, "strength": strength}


def _check_n_shape_rise(close: np.ndarray, volume: np.ndarray,
                         i: int, lookback: int = 0) -> dict:
    """检测 N 字上涨形态：三个依次抬高的推动波

    N 字上涨特征：
      1. 三个高点（H1 < H2 < H3）依次抬高
      2. 两个回调低点（L1 < L2）依次抬高
      3. 每波推动放量，回调缩量

    Returns:
        {"found": bool, "strength": float}
    """
    if i < 10:
        return {"found": False, "strength": 0.0}

    start = max(0, i - max(lookback, 20)) if lookback else 0
    prices = close[start: i + 1]
    vols = volume[start: i + 1]

    if len(prices) < 10:
        return {"found": False, "strength": 0.0}

    # 用差分符号变化找局部极值点
    diffs = np.diff(prices)
    peaks = []
    troughs = []

    for j in range(1, len(diffs)):
        if diffs[j - 1] > 0 and diffs[j] <= 0:
            peaks.append((j, prices[j]))
        elif diffs[j - 1] < 0 and diffs[j] >= 0:
            troughs.append((j, prices[j]))

    # 需要至少 3 个高点和 2 个低点
    if len(peaks) < 3 or len(troughs) < 2:
        return {"found": False, "strength": 0.0}

    # 取最后 3 个高点和 2 个低点
    p3 = peaks[-3:]
    t2 = troughs[-2:]

    # 三个高点依次抬高
    if not (p3[0][1] < p3[1][1] < p3[2][1]):
        return {"found": False, "strength": 0.0}

    # 两个低点依次抬高
    if not (t2[0][1] < t2[1][1]):
        return {"found": False, "strength": 0.0}

    # 高点必须在低点之后交替出现
    if not (p3[0][0] < t2[0][0] < p3[1][0] < t2[1][0] < p3[2][0]):
        return {"found": False, "strength": 0.0}

    # 成交量验证
    avg_vol = np.nanmean(vols)
    vol_ok = False
    for p_idx, _ in p3:
        vol_window = vols[max(0, p_idx - 2): min(len(vols), p_idx + 1)]
        if np.nanmean(vol_window) > avg_vol * 1.1:
            vol_ok = True
            break

    strength = 0.5
    if vol_ok:
        height_ratio = (p3[2][1] - p3[0][1]) / p3[0][1]
        strength = min(height_ratio * 10, 1.0)

    return {"found": True, "strength": strength}


def _core_signal(close, high, low, volume, amount, td, i: int,
                 params: dict, last_buy_date, last_sell_date):
    """分时做T核心信号逻辑（单一来源）

    从原信号逻辑提取，由 bt.Strategy.next 调用（单一来源），
    避免 Backtrader 化后核心算法漂移。

    Args:
        close/high/low/volume/amount: 截至当前的 K 线数组
        td: trade_date 字符串数组
        i: 当前 bar 下标
        params: 合并后的策略参数
        last_buy_date / last_sell_date: 上次买入/卖出触发日期（None 表示未触发）

    Returns:
        (result, new_last_buy_date, new_last_sell_date)
        result: {"signal","reason","qty_pct","signals_detail"}
    """
    close = np.asarray(close, dtype=float)
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    volume = np.asarray(volume, dtype=float) if volume is not None else None
    td = np.asarray(td, dtype=str) if td is not None else None

    if close is None or len(close) < 30:
        return {"signal": "hold"}, last_buy_date, last_sell_date

    macd_fast = params.get("macd_fast", 12)
    macd_slow = params.get("macd_slow", 26)
    macd_signal = params.get("macd_signal", 9)
    min_bars = params.get("min_bars", 30)
    debounce_bars = params.get("debounce_bars", 15)
    position_pct = params.get("position_pct", 0.1)
    min_signal_strength = params.get("min_signal_strength", 0.3)

    if i < min_bars:
        return {"signal": "hold"}, last_buy_date, last_sell_date

    dif, dea, hist = macd(close, fast=macd_fast, slow=macd_slow, signal=macd_signal)
    if np.isnan(dif[i]) or np.isnan(hist[i]):
        return {"signal": "hold"}, last_buy_date, last_sell_date

    current_date = str(td[-1]) if (td is not None and len(td) > 0) else None
    if current_date is not None:
        can_buy = (last_buy_date is None) or _bars_since_last(td, last_buy_date) >= debounce_bars
        can_sell = (last_sell_date is None) or _bars_since_last(td, last_sell_date) >= debounce_bars
    else:
        can_buy = True
        can_sell = True

    # ── 第一步：评估所有信号 ──
    green_not = _check_should_green_not_green(hist, i)
    red_not = _check_should_red_not_red(hist, i)
    golden_cross = _check_golden_cross(dif, dea, i)
    death_cross = _check_death_cross(dif, dea, i)
    above_zero = _is_above_zero(dif, dea, i)
    below_zero = _is_below_zero(dif, dea, i)
    top_div = _check_top_divergence(close, dif, i)
    bot_div = _check_bottom_divergence(close, dif, i)
    vol_conf = _check_volume_confirmation(volume, i) if volume is not None else {"confirmed": False, "ratio": 0}
    vp_div = _check_vol_price_divergence(close, volume, i) if volume is not None else {"found": False}
    vol_shrinking = vp_div
    deviation = _check_deviation(close, volume, i) if volume is not None else {"found": False}
    n_shape = _check_n_shape_rise(close, volume, i) if volume is not None else {"found": False}

    # ── 第二步：按维度归类信号 ──
    buy_signals: list[dict] = []
    sell_signals: list[dict] = []

    if green_not["found"]:
        buy_signals.append({"name": "该绿不绿", "dim": "macd", "strength": green_not["strength"]})
    if golden_cross and above_zero:
        if vol_conf["confirmed"]:
            buy_signals.append({"name": "水上金叉", "dim": "macd", "strength": min(vol_conf["ratio"] / 2, 1.0)})
        elif not vol_shrinking["found"]:
            buy_signals.append({"name": "水上金叉", "dim": "macd", "strength": 0.3})
    if n_shape["found"]:
        buy_signals.append({"name": "N字上涨", "dim": "pattern", "strength": n_shape["strength"]})

    if red_not["found"]:
        sell_signals.append({"name": "该红不红", "dim": "macd", "strength": red_not["strength"]})
    if death_cross and below_zero:
        if vol_conf["confirmed"]:
            sell_signals.append({"name": "水下死叉", "dim": "macd", "strength": min(vol_conf["ratio"] / 2, 1.0)})
        elif not vol_shrinking["found"]:
            sell_signals.append({"name": "水下死叉", "dim": "macd", "strength": 0.3})
    if top_div["found"]:
        if vol_shrinking["found"]:
            sell_signals.append({"name": "顶背离", "dim": "macd", "strength": top_div["strength"]})
    if vp_div["found"]:
        sell_signals.append({"name": "量价背离", "dim": "vol_price", "strength": vp_div["strength"]})
    if deviation["found"]:
        sell_signals.append({"name": "乖离率", "dim": "vol_price", "strength": min(abs(deviation["deviation_pct"]) / 10, 1.0)})

    buy_signals = [s for s in buy_signals if s["strength"] >= min_signal_strength]
    sell_signals = [s for s in sell_signals if s["strength"] >= min_signal_strength]

    # ── 第三步：三重验证投票 ──
    # 三个维度的投票必须同源：只用**通过 min_signal_strength 门槛**的信号。
    # vol_price 维度无需额外过滤——放量成立要求 ratio > 1.2，
    # 其 strength = min(ratio/2, 1.0) >= 0.6，恒在门槛之上。
    vol_price_verdict = "neutral"
    vol_price_detail = ""
    if vol_conf["confirmed"] and not vp_div["found"]:
        vol_price_verdict = "buy"
        vol_price_detail = f"放量{vol_conf['ratio']}x"
    elif vp_div["found"]:
        vol_price_verdict = "sell"
        vol_price_detail = f"量价背离(强度{vp_div['strength']:.1f})"
    elif deviation["found"]:
        vol_price_verdict = "sell"
        vol_price_detail = f"乖离率{deviation['deviation_pct']}%"
    else:
        vol_price_detail = "中性"

    macd_verdict = "neutral"
    macd_detail_parts: list[str] = []
    for bs in buy_signals:
        if bs["dim"] == "macd":
            macd_detail_parts.append(bs["name"])
    for ss in sell_signals:
        if ss["dim"] == "macd":
            macd_detail_parts.append(ss["name"])
    macd_buy = sum(1 for bs in buy_signals if bs["dim"] == "macd")
    macd_sell = sum(1 for ss in sell_signals if ss["dim"] == "macd")
    if macd_buy > macd_sell:
        macd_verdict = "buy"
    elif macd_sell > macd_buy:
        macd_verdict = "sell"
    macd_detail = "+".join(macd_detail_parts) if macd_detail_parts else "中性"

    # pattern 维度：取过滤后的 pattern 买票（此前用 n_shape["found"] 原始判定，
    # 弱 N 字照样投买票，与"放量"凑够 2 票 → 出现"买入:无"仍成交的流水）
    pattern_verdict = "neutral"
    pattern_detail = "中性"
    pattern_buys = [bs for bs in buy_signals if bs["dim"] == "pattern"]
    if pattern_buys:
        pattern_verdict = "buy"
        pattern_detail = f"N字上涨(强度{pattern_buys[0]['strength']:.1f})"

    # ── 第四步：汇总投票 + 置信度 ──
    dimensions = {
        "vol_price": {"verdict": vol_price_verdict, "detail": vol_price_detail},
        "macd": {"verdict": macd_verdict, "detail": macd_detail},
        "pattern": {"verdict": pattern_verdict, "detail": pattern_detail},
    }
    buy_votes = sum(1 for d in dimensions.values() if d["verdict"] == "buy")
    sell_votes = sum(1 for d in dimensions.values() if d["verdict"] == "sell")
    neutral_votes = 3 - buy_votes - sell_votes
    total_buy_strength = sum(bs["strength"] for bs in buy_signals)
    total_sell_strength = sum(ss["strength"] for ss in sell_signals)

    def calc_confidence(votes: int, total_strength: float, opposite_votes: int) -> int:
        if votes == 0:
            return 0
        dim_score = votes / 3.0
        sig_score = min(total_strength / max(votes, 1), 1.0) if total_strength > 0 else 0.3
        combined = dim_score * 0.7 + sig_score * 0.3
        penalty = 1.0 if opposite_votes == 0 else max(0.5, 1.0 - opposite_votes * 0.2)
        return round(combined * penalty * 100)

    buy_confidence = calc_confidence(buy_votes, total_buy_strength, sell_votes)
    sell_confidence = calc_confidence(sell_votes, total_sell_strength, buy_votes)

    def fmt_dim(dim_key: str) -> str:
        d = dimensions[dim_key]
        icon = {"buy": "+", "sell": "-", "neutral": "="}[d["verdict"]]
        return f"{icon}{d['detail']}"

    reason_parts = [fmt_dim("vol_price"), fmt_dim("macd"), fmt_dim("pattern")]
    buy_names_ordered = [bs["name"] for bs in buy_signals]
    sell_names_ordered = [ss["name"] for ss in sell_signals]
    all_signals_str = f"买入:{'+'.join(buy_names_ordered) if buy_names_ordered else '无'} | 卖出:{'+'.join(sell_names_ordered) if sell_names_ordered else '无'}"

    signals_detail = {
        "buy": buy_signals,
        "sell": sell_signals,
        "dimensions": dimensions,
        "buy_votes": buy_votes,
        "sell_votes": sell_votes,
        "neutral_votes": neutral_votes,
        "total_buy_strength": round(total_buy_strength, 2),
        "total_sell_strength": round(total_sell_strength, 2),
        "buy_confidence": buy_confidence,
        "sell_confidence": sell_confidence,
    }

    # ── 第五步：组合决策（谨慎原则）──
    should_buy = (
        buy_votes >= 2
        and buy_confidence >= 40
        and (sell_votes == 0 or buy_confidence > sell_confidence)
    )
    should_sell = (
        sell_votes >= 2
        and sell_confidence >= 40
        and (buy_votes == 0 or sell_confidence > buy_confidence)
    )

    if should_buy and can_buy:
        new_buy = current_date if current_date is not None else last_buy_date
        buy_names = [bs["name"] for bs in buy_signals]
        return ({
            "signal": "buy",
            "reason": f"{'+'.join(buy_names)} | {all_signals_str} | {'|'.join(reason_parts)} [置信度:{buy_confidence}% 三重验证:{buy_votes}/{buy_votes+sell_votes}]",
            "qty_pct": position_pct,
            "signals_detail": signals_detail,
        }, new_buy, last_sell_date)

    if should_sell and can_sell:
        new_sell = current_date if current_date is not None else last_sell_date
        sell_names = [ss["name"] for ss in sell_signals]
        return ({
            "signal": "sell",
            "reason": f"{'+'.join(sell_names)} | {all_signals_str} | {'|'.join(reason_parts)} [置信度:{sell_confidence}% 三重验证:{sell_votes}/{buy_votes+sell_votes}]",
            "qty_pct": position_pct,
            "signals_detail": signals_detail,
        }, last_buy_date, new_sell)

    return {"signal": "hold", "signals_detail": signals_detail}, last_buy_date, last_sell_date


class Strategy(ABaseStrategy):
    """分时做T策略（Backtrader 原生形态）

    三重验证（量价 + MACD 红绿柱 + 形态）日内做T，核心逻辑共用 _core_signal。
    signal_only 双用途（回测收集 bt_signals / 信号评估取 latest_signal）。
    """
    params = (
        ("macd_fast", 12), ("macd_slow", 26), ("macd_signal", 9),
        ("min_bars", 30), ("debounce_bars", 15), ("position_pct", 0.1),
        ("min_signal_strength", 0.3),
    )

    def __init__(self):
        self._close: list[float] = []
        self._high: list[float] = []
        self._low: list[float] = []
        self._vol: list[float] = []
        self._amt: list[float] = []
        self._dates: list[str] = []
        self._last_buy_date: str | None = None
        self._last_sell_date: str | None = None

    def _next_logic(self):
        # 分钟线: datetime 含时分秒 → %Y%m%d%H%M%S（与 get_kline 1m dates 一致）
        date = self.data.datetime.datetime(0).strftime("%Y%m%d%H%M%S")
        close = float(self.data.close[0])
        high = float(self.data.high[0])
        low = float(self.data.low[0])
        vol = float(self.data.volume[0])
        amt = close * vol  # amount 未接入 PandasData, 用 close*vol 近似(与 _core_signal 的兜底一致)
        self._close.append(close)
        self._high.append(high)
        self._low.append(low)
        self._vol.append(vol)
        self._amt.append(amt)
        self._dates.append(date)

        i = len(self._close) - 1
        params = {
            "macd_fast": self.p.macd_fast, "macd_slow": self.p.macd_slow,
            "macd_signal": self.p.macd_signal, "min_bars": self.p.min_bars,
            "debounce_bars": self.p.debounce_bars, "position_pct": self.p.position_pct,
            "min_signal_strength": self.p.min_signal_strength,
        }
        result, new_buy, new_sell = _core_signal(
            self._close, self._high, self._low, self._vol, self._amt,
            np.asarray(self._dates, dtype=str), i, params,
            self._last_buy_date, self._last_sell_date,
        )
        self._last_buy_date = new_buy
        self._last_sell_date = new_sell

        if result.get("signal", "hold") != "hold":
            self._signal(result["signal"], result["reason"],
                         qty_pct=result.get("qty_pct"),
                         signals_detail=result.get("signals_detail"))
