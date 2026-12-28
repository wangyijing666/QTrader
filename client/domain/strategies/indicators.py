"""
技术指标计算函数（纯 numpy，无外部依赖）
"""
import math
from typing import Optional

import numpy as np


def sma(data: np.ndarray, period: int) -> np.ndarray:
    """简单移动平均

    用前缀和差分一次向量化（O(n)），替代逐窗口切片求均值（O(n×period)），
    数值结果与 np.mean 逐窗口一致（同序累加，误差 < 1e-13）。
    """
    if period <= 0:
        raise ValueError("period 必须为正整数")
    result = np.full(len(data), np.nan)
    if len(data) < period:
        return result
    csum = np.cumsum(np.asarray(data, dtype=float))
    result[period - 1:] = (csum[period - 1:]
                           - np.concatenate([[0.0], csum[:-period]])) / period
    return result


def ema(data: np.ndarray, period: int) -> np.ndarray:
    """指数移动平均（NaN-safe）"""
    result = np.full(len(data), np.nan)
    multiplier = 2 / (period + 1)

    # 找到第一个不含 NaN 的完整窗口作为种子值
    for start in range(0, len(data) - period + 1):
        window = data[start:start + period]
        if not np.any(np.isnan(window)):
            result[start + period - 1] = np.mean(window)
            break
    else:
        return result  # 数据不足，全 NaN

    for i in range(start + period, len(data)):
        if np.isnan(data[i]):
            # RH4：中段 NaN（停牌/数据缺口）用前值前向填充，避免 NaN 传染后续全部值
            result[i] = result[i - 1]
            continue
        result[i] = (data[i] - result[i - 1]) * multiplier + result[i - 1]

    return result


def macd(data: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9):
    """MACD 指标，返回 (dif, dea, macd_histogram)"""
    ema_fast = ema(data, fast)
    ema_slow = ema(data, slow)
    dif = ema_fast - ema_slow
    dea = ema(dif, signal)
    hist = 2 * (dif - dea)
    return dif, dea, hist


def roc(data: np.ndarray, period: int = 20) -> np.ndarray:
    """变化率 ROC（Rate of Change）：(当前 - N日前) / N日前 * 100

    与 bt.indicators.ROC100 数值一致（实证误差 0.0）。
    """
    result = np.full(len(data), np.nan)
    for i in range(period, len(data)):
        if data[i - period] != 0:
            result[i] = (data[i] - data[i - period]) / data[i - period] * 100
    return result


def nine_setup(close: np.ndarray, compare_period: int = 4, turn_count: int = 9,
               high: np.ndarray = None, low: np.ndarray = None,
               perfect: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """九转 Setup 计数（同花顺神奇九转口径）

    上涨结构：收盘价连续 > compare_period 根前收盘价 → up_count 递增（中断归零）；
    下跌结构：收盘价连续 < compare_period 根前收盘价 → down_count 递增（中断归零）。
    与同花顺 EVERY(C>REF(C,4),9) 口径一致，完成目标 turn_count 由调用方判定。

    Args:
        close: 收盘价序列
        compare_period: 比较 N 根前收盘（同花顺固定 4）
        turn_count: Setup 完成目标长度（默认 9）
        high/low: 最高/最低价（perfect=True 时需要）
        perfect: 是否计算"完美 Setup"（第 8/9 根极值超过第 6/7 根）

    Returns:
        (up_count, down_count, perfect_up, perfect_down)
        perfect_up[i]/perfect_down[i]：仅在该根恰好完成 Setup（== turn_count）时有意义
    """
    n = len(close)
    up = np.zeros(n)
    down = np.zeros(n)
    for i in range(compare_period, n):
        if close[i] > close[i - compare_period]:
            up[i] = up[i - 1] + 1
        if close[i] < close[i - compare_period]:
            down[i] = down[i - 1] + 1

    p_up = np.zeros(n, dtype=bool)
    p_down = np.zeros(n, dtype=bool)
    if perfect and high is not None and low is not None:
        for i in range(turn_count - 1, n):
            if up[i] == turn_count:
                # 完美卖出 Setup：第 turn_count-1(i-1)/turn_count(i) 根最高价 > 第 turn_count-3(i-3)/turn_count-2(i-2) 根最高价
                p_up[i] = (high[i] > max(high[i - 3], high[i - 2])
                           or high[i - 1] > max(high[i - 3], high[i - 2]))
            if down[i] == turn_count:
                # 完美买入 Setup：第 turn_count-1(i-1)/turn_count(i) 根最低价 < 第 turn_count-3(i-3)/turn_count-2(i-2) 根最低价
                p_down[i] = (low[i] < min(low[i - 3], low[i - 2])
                             or low[i - 1] < min(low[i - 3], low[i - 2]))
    return up, down, p_up, p_down


def nine_countdown(close: np.ndarray, high: np.ndarray, low: np.ndarray,
                   up_setup: np.ndarray, down_setup: np.ndarray,
                   turn_count: int = 9, countdown_count: int = 13,
                   deferral: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """九转 Countdown 计数（原版 TD Sequential 第二阶段，仅 full 模式）

    Setup 完成当根启动对应倒计时，**非连续**计数（中断只暂停、不归零）：
      下跌倒计时（buy） ：收盘 ≤ 2 根前最低价 → 计数 +1（DeMark 官方口径 close vs 2 根前 low）
      上涨倒计时（sell）：收盘 ≥ 2 根前最高价 → 计数 +1
    到达 countdown_count 后封顶。deferral=True 时启用 13 vs 8 递延：
    第 countdown_count 次计数的极值需超过第 8 次计数的收盘价才确认。

    Args:
        close/high/low: OHLC 序列
        up_setup/down_setup: nine_setup 产出的 Setup 计数
        turn_count: Setup 完成目标（9）
        countdown_count: Countdown 目标（13）
        deferral: 是否启用 13 vs 8 递延

    Returns:
        (buy_cd, sell_cd, buy_ok, sell_ok)
        buy_ok[i]/sell_ok[i]：deferral=False 时恒为 True；deferral=True 时仅在第
        countdown_count 次计数该根有意义（递延通过为 True）
    """
    n = len(close)
    buy_cd = np.zeros(n)
    sell_cd = np.zeros(n)
    buy_ok = np.ones(n, dtype=bool)
    sell_ok = np.ones(n, dtype=bool)
    buy_active = False
    sell_active = False
    buy_cnt = 0
    sell_cnt = 0
    buy_idx8 = -1
    sell_idx8 = -1
    for i in range(n):
        # Setup 完成当根启动对应倒计时（该根只激活不累加，Countdown 从下一根开始）
        if down_setup[i] == turn_count:
            buy_active = True
            buy_cnt = 0
        elif buy_active and i >= 2 and close[i] <= low[i - 2]:
            # 累加（非连续：中断暂停不归零）
            buy_cnt += 1
            if buy_cnt == 8:
                buy_idx8 = i
            if buy_cnt >= countdown_count:
                buy_cnt = countdown_count
        if up_setup[i] == turn_count:
            sell_active = True
            sell_cnt = 0
        elif sell_active and i >= 2 and close[i] >= high[i - 2]:
            sell_cnt += 1
            if sell_cnt == 8:
                sell_idx8 = i
            if sell_cnt >= countdown_count:
                sell_cnt = countdown_count
        buy_cd[i] = buy_cnt
        sell_cd[i] = sell_cnt
        if deferral:
            if buy_cd[i] == countdown_count and buy_idx8 >= 0:
                buy_ok[i] = low[i] <= close[buy_idx8]
            if sell_cd[i] == countdown_count and sell_idx8 >= 0:
                sell_ok[i] = high[i] >= close[sell_idx8]
    return buy_cd, sell_cd, buy_ok, sell_ok


def rsi(data: np.ndarray, period: int = 14) -> np.ndarray:
    """相对强弱指标 RSI"""
    result = np.full(len(data), np.nan)
    if len(data) <= period:
        return result
    deltas = np.diff(data)
    gains = np.where(deltas > 0, deltas, 0)
    losses = np.where(deltas < 0, -deltas, 0)

    avg_gain = np.mean(gains[:period])
    avg_loss = np.mean(losses[:period])

    if avg_loss == 0:
        result[period] = 100
    else:
        rs = avg_gain / avg_loss
        result[period] = 100 - (100 / (1 + rs))

    for i in range(period + 1, len(data)):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        if avg_loss == 0:
            result[i] = 100
        else:
            rs = avg_gain / avg_loss
            result[i] = 100 - (100 / (1 + rs))

    return result


def bollinger(data: np.ndarray, period: int = 20, num_std: float = 2.0):
    """布林带，返回 (middle, upper, lower)

    std 用前缀和差分求窗口总体标准差（O(n)），替代逐窗口 np.std（O(n×period)），
    口径与 np.std(ddof=0) 一致（E[x²]-E[x]²，单趟方差浮点误差微负时钳制为 0）。
    """
    middle = sma(data, period)
    std = np.full(len(data), np.nan)
    if len(data) >= period:
        x = np.asarray(data, dtype=float)
        csum = np.cumsum(x)
        csum2 = np.cumsum(x * x)
        csum_shift = np.concatenate([[0.0], csum[:-period]])
        csum2_shift = np.concatenate([[0.0], csum2[:-period]])
        sums = csum[period - 1:] - csum_shift
        sums2 = csum2[period - 1:] - csum2_shift
        mean = sums / period
        var = np.maximum(sums2 / period - mean * mean, 0.0)
        std[period - 1:] = np.sqrt(var)
    upper = middle + num_std * std
    lower = middle - num_std * std
    return middle, upper, lower


def poly_fit_deg(close: np.ndarray, n: int = 20) -> Optional[float]:
    """近 n 日收盘线性回归角度（度，(-90, 90)，79-SPEC 单一真源）

    价格尺度不变式：先归一 c/c[0]*100 再拟合（斜率 = %/bar）——与
    feature_extractor 年度特征同口径（73-SPEC）；数据不足 n / 首价非正 → None。
    """
    import math
    c = np.asarray(close, dtype=float)
    c = c[np.isfinite(c)]
    if len(c) < n or c[0] <= 0:
        return None
    c = c[-n:]
    y = c / c[0] * 100.0
    slope = float(np.polyfit(np.arange(len(y), dtype=float), y, 1)[0])
    return round(math.degrees(math.atan(slope)), 2)


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """平均真实波幅 ATR"""
    result = np.full(len(close), np.nan)
    tr = np.full(len(close), np.nan)
    for i in range(1, len(close)):
        tr[i] = max(high[i] - low[i],
                    abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]))
    for i in range(period, len(close)):
        result[i] = np.mean(tr[i - period + 1:i + 1])
    return result


def keltner(high: np.ndarray, low: np.ndarray, close: np.ndarray,
            period: int = 20, multiplier: float = 1.5):
    """肯特纳通道，返回 (middle, upper, lower)"""
    middle = sma(close, period)
    atr_val = atr(high, low, close, period)
    upper = middle + multiplier * atr_val
    lower = middle - multiplier * atr_val
    return middle, upper, lower


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14):
    """ADX 趋势强度指标，返回 (plus_di, minus_di, adx)"""
    up = np.full(len(close), np.nan)
    down = np.full(len(close), np.nan)
    for i in range(1, len(close)):
        up[i] = high[i] - high[i - 1]
        down[i] = low[i - 1] - low[i]

    tr = np.full(len(close), np.nan)
    for i in range(1, len(close)):
        tr[i] = max(high[i] - low[i],
                    abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]))

    atr_val = atr(high, low, close, period)

    plus_dm = np.where((up > down) & (up > 0), up, 0)
    minus_dm = np.where((down > up) & (down > 0), down, 0)

    plus_di = np.full(len(close), np.nan)
    minus_di = np.full(len(close), np.nan)
    adx_val = np.full(len(close), np.nan)

    for i in range(period, len(close)):
        sum_plus = np.mean(plus_dm[i - period + 1:i + 1])
        sum_minus = np.mean(minus_dm[i - period + 1:i + 1])
        if atr_val[i] and atr_val[i] > 0:
            plus_di[i] = 100 * sum_plus / atr_val[i]
            minus_di[i] = 100 * sum_minus / atr_val[i]

    dx = np.full(len(close), np.nan)
    for i in range(period, len(close)):
        if not np.isnan(plus_di[i]) and not np.isnan(minus_di[i]) \
                and (plus_di[i] + minus_di[i]) > 0:
            dx[i] = abs(plus_di[i] - minus_di[i]) / (plus_di[i] + minus_di[i]) * 100

    for i in range(period * 2 - 1, len(close)):
        adx_val[i] = np.mean(dx[i - period + 1:i + 1])

    return plus_di, minus_di, adx_val


def weekly_trend(dates: np.ndarray, close: np.ndarray,
                 period: int = 8) -> tuple[np.ndarray, np.ndarray]:
    """周线趋势判定（02-18 多周期过滤）：日 K 重采样为周 K 后逐周判断

    收盘 > 前 period 周最高价 → "up"；< 前 period 周最低价 → "down"；其他
    （含周线预热期）→ "neutral"。通道取前一根周的值（不含当前周，无前视）。

    Args:
        dates: YYYYMMDD 字符串数组（日 K）
        close: 日收盘价序列
        period: 周线通道周期

    Returns:
        (trend_by_day, week_high_by_day)：均为与日线等长的数组；trend 取值
        "up"/"down"/"neutral"，week_high 为该日所属周的收盘价（供重采样对齐）
    """
    import pandas as pd

    n = len(close)
    trend = np.full(n, "neutral", dtype=object)
    idx = pd.to_datetime(pd.Series([str(d)[:8] for d in dates], dtype=str),
                         format="%Y%m%d")
    week_key = idx.dt.strftime("%G-%V")  # ISO 周（周一为首日）

    # 按周分组聚合周收盘/周最高/周最低
    wk_close = {}
    wk_high = {}
    wk_low = {}
    for i in range(n):
        k = week_key[i]
        c = float(close[i])
        wk_close[k] = c  # 组内最后一日即周收盘（dates 升序）
        h = wk_high.get(k)
        if h is None or c > h:
            wk_high[k] = c
        l = wk_low.get(k)
        if l is None or c < l:
            wk_low[k] = c

    keys = list(wk_close.keys())
    pos = {k: j for j, k in enumerate(keys)}
    week_trend = ["neutral"] * len(keys)

    def _wk_high_before(k: str) -> float:
        """截至上一根周的最高价（滚动窗口，不含当前周）"""
        j = pos[k]
        if j == 0:
            return math.nan
        lo = max(0, j - period)
        return max(wk_high[keys[j2]] for j2 in range(lo, j))

    def _wk_low_before(k: str) -> float:
        j = pos[k]
        if j == 0:
            return math.nan
        lo = max(0, j - period)
        return min(wk_low[keys[j2]] for j2 in range(lo, j))

    for j, k in enumerate(keys):
        if j == 0:
            continue
        hi = _wk_high_before(k)
        lo = _wk_low_before(k)
        if not math.isnan(hi) and wk_close[k] > hi:
            week_trend[j] = "up"
        elif not math.isnan(lo) and wk_close[k] < lo:
            week_trend[j] = "down"

    for i in range(n):
        trend[i] = week_trend[pos[week_key[i]]]
    return trend, np.array([wk_close[week_key[i]] for i in range(n)])


def cci(high: np.ndarray, low: np.ndarray, close: np.ndarray,
        period: int = 14) -> np.ndarray:
    """顺势指标 CCI = (典型价 − MA(典型价)) / (0.015 × 平均绝对偏差)

    典型价 = (高+低+收)/3。口径与 bt.indicators.CommodityChannelIndex 一致。
    """
    tp = (np.asarray(high, dtype=float) + np.asarray(low, dtype=float)
          + np.asarray(close, dtype=float)) / 3.0
    n = len(tp)
    result = np.full(n, np.nan)
    ma = sma(tp, period)
    for i in range(period - 1, n):
        window = tp[i - period + 1:i + 1]
        md = np.mean(np.abs(window - ma[i]))
        if md > 0:
            result[i] = (tp[i] - ma[i]) / (0.015 * md)
    return result


def kdj(high: np.ndarray, low: np.ndarray, close: np.ndarray,
        period: int = 9, d_period: int = 3) -> tuple[np.ndarray, np.ndarray]:
    """KDJ 随机指标，返回 (K, D)

    K = 100×(收盘−N 日最低)/(N 日最高−N 日最低)（未平滑，与
    bt.indicators.Stochastic 的 percK 一致）；D = SMA(K, d_period)（percD）。
    """
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    close = np.asarray(close, dtype=float)
    n = len(close)
    k = np.full(n, np.nan)
    for i in range(period - 1, n):
        hh = np.max(high[i - period + 1:i + 1])
        ll = np.min(low[i - period + 1:i + 1])
        k[i] = 100.0 * (close[i] - ll) / (hh - ll) if hh > ll else 50.0
    # D = SMA(K, d_period)：K 前导为 NaN，不能用前缀和 sma（NaN 会传染），逐窗均
    d = np.full(n, np.nan)
    for i in range(period - 1 + d_period - 1, n):
        window = k[i - d_period + 1:i + 1]
        if not np.any(np.isnan(window)):
            d[i] = np.mean(window)
    return k, d


def williams_r(high: np.ndarray, low: np.ndarray, close: np.ndarray,
               period: int = 14) -> np.ndarray:
    """威廉指标 %R = (N 日最高 − 收盘)/(N 日最高 − N 日最低) × (−100)，取值 [−100, 0]

    口径与 bt.indicators.WilliamsR 一致。
    """
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    close = np.asarray(close, dtype=float)
    n = len(close)
    result = np.full(n, np.nan)
    for i in range(period - 1, n):
        hh = np.max(high[i - period + 1:i + 1])
        ll = np.min(low[i - period + 1:i + 1])
        result[i] = (hh - close[i]) / (hh - ll) * -100.0 if hh > ll else 0.0
    return result
