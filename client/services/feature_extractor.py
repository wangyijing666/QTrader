"""
因子快照提取器 — 对单只股票计算 talib 全量因子 + 历史分位数

供 AI 信号评审（signal_reviewer）消费：策略产生信号后，评审器取该信号
发生时刻的因子快照作为证据，交由 LLM 综合判断信号强弱。

设计（02-xx spec）：
  - 从 MySQL `trade_stock_daily` 读单股最近 K 线（含真实 volume），确定性计算
  - 因子组：动量（RSI/ROC/MACD/CCI/MOM/ADX/STOCH/TRIX）+ 趋势（MA/EMA/
    BOLL/SAR）+ 量能（MFI/OBV/量比/AROON）+ 波动（ATR/STDDEV）
  - 分位数：关键因子在近一年（默认 250 根）历史中的百分位，给 LLM 相对位置
  - 形态：复用 pattern_scanner 的 61 种 CDL 最后一根信号
  - 纯计算无 LLM，可 TDD 全量验证；NaN 统一转 None，volume 全 0 量能因子容错
"""
from __future__ import annotations

import math
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd
import talib

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT / "qmt_collect") not in sys.path:
    sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import execute_query  # noqa: E402

from client.services.pattern_scanner import _scan_stock, get_pattern_name  # noqa: E402
from client.services.market_env import get_market_env as _get_market_env  # noqa: E402

FACTOR_LOOKBACK = 120     # 因子计算用最近根数（覆盖 SMA60/MACD 预热）
PERCENTILE_WINDOW = 250   # 分位数历史窗口（近一年约 250 交易日）
MIN_BARS = 30             # 最低 K 线根数（不足抛 ValueError）
ANNUAL_WINDOW = 252       # 73-SPEC 年度特征最大窗口（abu AbuFeatureDeg/Price 同构）

# 分位数覆盖的关键因子
_PERCENTILE_KEYS = (
    "rsi", "roc", "macd_hist", "cci", "mom", "adx", "stoch_k",
    "mfi", "atr_pct", "natr", "stddev20", "bias20", "volume",
)


def _latest_date() -> str:
    """trade_stock_daily 最新交易日（YYYY-MM-DD），无数据返回空串

    MAX(trade_date) 走二级索引毫秒级，无需缓存。
    """
    rows = execute_query("SELECT MAX(trade_date) AS latest FROM trade_stock_daily")
    if not rows or not rows[0]["latest"]:
        return ""
    return str(rows[0]["latest"])


def _load_kline(stock_code: str, date: str | None, bars: int) -> pd.DataFrame:
    """读单股最近 bars 根日K（MySQL trade_stock_daily）

    Args:
        stock_code: 股票代码
        date: 截止交易日（YYYY-MM-DD），None 取最新
        bars: 返回最近根数

    Returns:
        DataFrame，列 trade_date/open/high/low/close/volume，按日期升序

    Raises:
        ValueError: 该股无数据
    """
    if date:
        ref = pd.Timestamp(date)
    else:
        latest = _latest_date()
        if not latest:
            raise ValueError(f"trade_stock_daily 无数据: {stock_code}")
        ref = pd.Timestamp(latest)

    # 自然日缓冲（约 2.5 自然日/交易日，覆盖长假）
    start = (ref - timedelta(days=int(bars * 2.5))).strftime("%Y-%m-%d")
    end = ref.strftime("%Y-%m-%d")

    rows = execute_query(
        "SELECT trade_date, open_price, high_price, low_price, close_price, volume "
        "FROM trade_stock_daily "
        "WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s "
        "ORDER BY trade_date",
        tuple([stock_code, start, end]),
    )
    if not rows:
        raise ValueError(f"无 K 线数据: {stock_code} @ {end}")

    df = pd.DataFrame(rows)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    for col in ("open_price", "high_price", "low_price", "close_price"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df = df.rename(columns={
        "open_price": "open", "high_price": "high",
        "low_price": "low", "close_price": "close",
    })
    df = df.tail(bars).reset_index(drop=True)
    return df[["trade_date", "open", "high", "low", "close", "volume"]]


def _percentile(series: np.ndarray, value: float) -> int:
    """value 在 series 中的百分位（0~100 整数，下限开）

    Args:
        series: 历史序列
        value: 当前值

    Returns:
        0~100 整数；series 为空返回 0
    """
    series = np.asarray(series, dtype=float)
    series = series[np.isfinite(series)]
    if len(series) == 0:
        return 0
    return int(round(float((series < value).mean()) * 100))


def _safe(arr: Optional[np.ndarray], ndigits: int = 4) -> Optional[float]:
    """ndarray 末值转 float；空/NaN 返回 None"""
    if arr is None or len(arr) == 0:
        return None
    v = float(arr[-1])
    if not np.isfinite(v):
        return None
    return round(v, ndigits)


def _calc_factors(df: pd.DataFrame) -> dict[str, Any]:
    """基于 DataFrame 计算末值因子字典（NaN→None）"""
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)

    macd_dif, macd_dea, macd_hist = talib.MACD(c, 12, 26, 9)
    boll_up, boll_mid, boll_low = talib.BBANDS(c, 20, 2.0, 2.0)
    stoch_k, stoch_d = talib.STOCH(h, l, c, 14, 3)
    aroon_up, aroon_down = talib.AROON(h, l, 14)
    atr = talib.ATR(h, l, c, 14)
    sma20 = talib.SMA(c, 20)
    sma60 = talib.SMA(c, 60)
    ema12 = talib.EMA(c, 12)
    ema26 = talib.EMA(c, 26)

    close = float(c[-1])
    sma20v = _safe(sma20, 4)
    sma60v = _safe(sma60, 4)
    bias20 = (close - sma20v) / sma20v * 100 if sma20v is not None else None
    price_vs_sma60 = (close - sma60v) / sma60v * 100 if sma60v is not None else None
    boll_mid_v = _safe(boll_mid, 4)
    boll_up_v = _safe(boll_up, 4)
    boll_low_v = _safe(boll_low, 4)
    boll_width = ((boll_up_v - boll_low_v) / boll_mid_v * 100
                  if boll_mid_v is not None and boll_up_v is not None and boll_low_v is not None else None)

    # 量比 = 末量 / 前 5 日均量（分母 0 返回 None）
    vol_ratio = None
    if len(v) >= 6:
        base = float(v[-6:-1].mean())
        if base > 0:
            vol_ratio = round(float(v[-1]) / base, 4)
    # volume 全 0：量能因子无意义，置 None（talib 对全 0 volume 会返回 0/NaN 兜底，语义混乱）
    vol_zero = bool(v.sum() == 0)

    factors = {
        # 动量
        "rsi": _safe(talib.RSI(c, 14), 2),
        "roc": _safe(talib.ROC(c, 10), 4),
        "macd_dif": _safe(macd_dif),
        "macd_dea": _safe(macd_dea),
        "macd_hist": _safe(macd_hist),
        "cci": _safe(talib.CCI(h, l, c, 14), 2),
        "mom": _safe(talib.MOM(c, 10), 4),
        "adx": _safe(talib.ADX(h, l, c, 14), 2),
        "stoch_k": _safe(stoch_k, 2),
        "trix": _safe(talib.TRIX(c, 15), 4),
        # 趋势
        "sma20": sma20v,
        "sma60": sma60v,
        "ema12": _safe(ema12, 4),
        "ema26": _safe(ema26, 4),
        "bias20": round(bias20, 4) if bias20 is not None else None,
        "price_vs_sma60": round(price_vs_sma60, 4) if price_vs_sma60 is not None else None,
        "boll_upper": _safe(boll_up, 4),
        "boll_mid": boll_mid_v,
        "boll_lower": _safe(boll_low, 4),
        "boll_width": round(boll_width, 4) if boll_width is not None else None,
        "sar": _safe(talib.SAR(h, l, 0.02, 0.2), 4),
        # 量能
        "mfi": None if vol_zero else _safe(talib.MFI(h, l, c, v, 14), 2),
        "obv": None if vol_zero else _safe(talib.OBV(c, v), 2),
        "volume_ratio": vol_ratio,
        "aroon_up": _safe(aroon_up, 2),
        "aroon_down": _safe(aroon_down, 2),
        # 波动
        "atr": _safe(atr, 4),
        "atr_pct": _safe(talib.NATR(h, l, c, 14), 4),
        "natr": _safe(talib.NATR(h, l, c, 14), 4),
        "stddev20": _safe(talib.STDDEV(c, 20, 1), 4),
    }
    return factors


def _calc_percentiles(df: pd.DataFrame) -> dict[str, int]:
    """关键因子在历史窗口中的百分位（0~100 整数）"""
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)

    _, _, macd_hist = talib.MACD(c, 12, 26, 9)
    sma20 = talib.SMA(c, 20)
    vol_zero = bool(v.sum() == 0)
    series_map = {
        "rsi": talib.RSI(c, 14),
        "roc": talib.ROC(c, 10),
        "macd_hist": macd_hist,
        "cci": talib.CCI(h, l, c, 14),
        "mom": talib.MOM(c, 10),
        "adx": talib.ADX(h, l, c, 14),
        "stoch_k": talib.STOCH(h, l, c, 14, 3)[0],
        "mfi": talib.MFI(h, l, c, v, 14),
        "atr_pct": talib.NATR(h, l, c, 14),
        "natr": talib.NATR(h, l, c, 14),
        "stddev20": talib.STDDEV(c, 20, 1),
        "bias20": (c - sma20) / sma20 * 100,
        "volume": v,
    }
    pct = {}
    for key in _PERCENTILE_KEYS:
        if vol_zero and key in ("mfi", "volume"):
            continue
        series = series_map[key]
        series = series[np.isfinite(series)]
        if len(series) == 0:
            continue
        pct[key] = _percentile(series, series[-1])
    return pct


# ── 73-SPEC 年度特征组（abu AbuMLFeature 五族移植）──

_DEG_WINDOWS = (21, 42, 60, 252)      # 线性回归角度窗口
_RANK_WINDOWS = (60, 90, 120, 252)    # 价格位置分位窗口
_WAVE_SPAN = 42                       # 波动窗口（一年内 3 段）


def _regress_deg(close: np.ndarray, n: int) -> Optional[float]:
    """近 n 日收盘线性回归角度（79-SPEC 起委托 indicators.poly_fit_deg 单一真源）"""
    from client.domain.strategies.indicators import poly_fit_deg
    return poly_fit_deg(close, n)


def _price_rank(close: np.ndarray, n: int) -> Optional[float]:
    """当前收盘在近 n 日高低区间中的位置 [0,1]（0=贴一年低、1=贴一年高）"""
    c = close[-n:]
    if len(c) < n:
        return None
    c = c[np.isfinite(c)]
    if len(c) < n:
        return None
    hi, lo = float(c.max()), float(c.min())
    if hi <= lo:
        return None  # 全程同价（长期停牌等）不产假值
    return round((float(c[-1]) - lo) / (hi - lo), 4)


def _wave_cv(close: np.ndarray, end: int, span: int = _WAVE_SPAN) -> Optional[float]:
    """窗口 [end-span, end) 收盘的变异系数 std/mean（波动结构）"""
    if end < span or len(close) < end:
        return None
    w = close[-end:end - span if end > span else None]
    w = w[np.isfinite(w)]
    if len(w) < span:
        return None
    mean = float(w.mean())
    if mean <= 0:
        return None
    return round(float(w.std()) / mean, 4)


def _jump_features(df: pd.DataFrame, threshold_pct: float = 1.0) -> dict[str, Optional[float]]:
    """最近上/下跳空（缺口超阈值）：距今天数 + 缺口幅度%（无则 None）

    gap = 今开 / 昨收 - 1；从最新 bar 往回找第一处。abu AbuFeatureJump 同构。
    """
    o = df["open"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    out: dict[str, Optional[float]] = {
        "jump_up_days": None, "jump_up_energy": None,
        "jump_down_days": None, "jump_down_energy": None,
    }
    n = len(df)
    for i in range(n - 1, 0, -1):
        prev_c, cur_o = c[i - 1], o[i]
        if not (np.isfinite(prev_c) and np.isfinite(cur_o)) or prev_c <= 0:
            continue
        gap = (cur_o / prev_c - 1) * 100.0
        days_ago = n - 1 - i
        if gap >= threshold_pct and out["jump_up_days"] is None:
            out["jump_up_days"] = days_ago
            out["jump_up_energy"] = round(gap, 2)
        elif gap <= -threshold_pct and out["jump_down_days"] is None:
            out["jump_down_days"] = days_ago
            out["jump_down_energy"] = round(gap, 2)
        if out["jump_up_days"] is not None and out["jump_down_days"] is not None:
            break
    return out


def _calc_annual(df: pd.DataFrame) -> dict[str, Any]:
    """年度特征组（73-SPEC）：角度/价格分位/波动结构/跳空

    盘点结论（不重复造轮子）：原计划的 atr_std 与现有 factors.atr_pct
    （NATR=ATR/收盘）语义相同，**沿用现键不新增**；其余四族为真新增。
    数据不足的键输出 None（不产假值）。
    """
    c = df["close"].to_numpy(dtype=float)
    out: dict[str, Any] = {}
    for n in _DEG_WINDOWS:
        out[f"deg_{n}"] = _regress_deg(c, n)
    for n in _RANK_WINDOWS:
        out[f"price_rank_{n}"] = _price_rank(c, n)
    out["wave_w1"] = _wave_cv(c, len(c))            # 最近 42 日
    out["wave_w2"] = _wave_cv(c, max(len(c) - _WAVE_SPAN, 0))   # 前 42~84 日
    out["wave_w3"] = _wave_cv(c, max(len(c) - 2 * _WAVE_SPAN, 0))  # 前 84~126 日
    out.update(_jump_features(df))
    return out


def _trend(close: float, sma20: float, sma60: float) -> str:
    """趋势判定：收盘相对均线排列 up/down/sideways"""
    if sma20 is None or sma60 is None:
        return "sideways"
    if close > sma20 > sma60:
        return "up"
    if close < sma20 < sma60:
        return "down"
    return "sideways"


def _market_env(date: str | None) -> Optional[dict[str, Any]]:
    """大盘趋势/震荡环境摘要（全市场 ADX 分布，复用 scan_cached；无数据返回 None）"""
    env: dict[str, Any] = _get_market_env(date)
    if not env or not env.get("stock_count"):
        return None
    return {
        "label": env.get("label"),
        "trending_ratio": env.get("trending_ratio"),
        "avg_adx": env.get("avg_adx"),
    }


def build_snapshot(
    stock_code: str,
    date: str | None = None,
    lookback: int = FACTOR_LOOKBACK,
    percentile_window: int = PERCENTILE_WINDOW,
) -> dict[str, Any]:
    """构建单股因子快照（截至指定交易日）

    Args:
        stock_code: 股票代码
        date: 截止交易日（YYYY-MM-DD），None 取最新
        lookback: 因子计算用最近根数
        percentile_window: 分位数历史窗口

    Returns:
        {"stock_code", "date", "close", "change_pct", "trend",
         "factors": {因子名: 末值}, "percentiles": {因子名: 百分位},
         "annual": {年度特征: 值}, "patterns": {形态中文名: 强度}}

    Raises:
        ValueError: K 线数据不足或该股无数据
    """
    bars = max(lookback, percentile_window, ANNUAL_WINDOW)
    df = _load_kline(stock_code, date, bars)
    if len(df) < MIN_BARS:
        raise ValueError(f"K 线数据不足（需要 ≥{MIN_BARS} 根）: {stock_code}")

    fact_df = df.tail(min(lookback, len(df)))
    pct_df = df.tail(min(percentile_window, len(df)))

    factors = _calc_factors(fact_df)
    percentiles = _calc_percentiles(pct_df)
    annual = _calc_annual(df)  # 年度特征用全量已载窗口（最长 252 根）

    close = float(fact_df["close"].iloc[-1])
    prev = float(fact_df["close"].iloc[-2]) if len(fact_df) >= 2 else close
    change_pct = round((close / prev - 1) * 100, 2) if prev else 0.0

    # 形态：最后一根 K 线 CDL 信号（复用 pattern_scanner，中文名作键）
    patterns = {}
    sig = _scan_stock(
        fact_df["open"].to_numpy(), fact_df["high"].to_numpy(),
        fact_df["low"].to_numpy(), fact_df["close"].to_numpy())
    for func, strength in sig.items():
        patterns[get_pattern_name(func)] = int(strength)

    return {
        "stock_code": stock_code,
        "date": df["trade_date"].iloc[-1].strftime("%Y-%m-%d"),
        "close": round(close, 2),
        "change_pct": change_pct,
        "trend": _trend(close, factors["sma20"], factors["sma60"]),
        "market_env": _market_env(date),   # 大盘趋势/震荡环境（复用全市场 ADX 缓存）
        "factors": factors,
        "percentiles": percentiles,
        "annual": annual,
        "patterns": patterns,
    }
