"""
上下引捉妖法（shadow-lure）

来源：B站《上下引捉妖法》BV1KFMQ6CE8B（UP：澜庭观盘），契约见
`spec/planned (待实现)/02-21-上下引捉妖法策略SPEC.md`。

一句话：在「小市值 + 低价 + 前期有涨停 + 涨停后缩量调整」的票上，抓主力用
影线暴露意图的两个时点——**放量长上影（上引）回踩其底部**买入，或**带量长下影
（下引）震仓**买入；持有期以 **MA20** 为生命线，缩量小阴就走、带量大阴带长下影
反而不走（那是主力在低位吸筹）。

与 golden-pit 同源（同一 UP 主、同一"放量长上影洗盘"逻辑），但**介入更早**：
golden-pit 等收盘上穿 MA20 确认，本策略在回踩长上影/长下影时就进，信号更早、
假信号风险更高，两者可互为对照。

前提过滤（`passed_prefilter`）：
  1. 流通市值 < `max_market_cap` 亿 —— 由成交额/换手率反推（`float_cap_yi`）。
     **回测路径拿不到换手率时跳过该条**并在 reason 注明；选股路径按"不可判定
     即剔除"处理
  2. 股价 < `max_price`（视频"最好小于 13"记入 reason，不作硬门槛）
  3. 前期有涨停（距今 `limit_up_recent_days` ~ `limit_up_lookback_days` 交易日）
  4. 涨停后一直缩量调整（`is_quiet_adjustment`）
  「与当前热门题材相关」无法从数据判定，不实现（spec §7）。

实现遵循 02-04-策略系统Backtrader化SPEC 三步规范：
- STRATEGY_META 元数据
- class Strategy(ABaseStrategy)：next() 由 Backtrader 驱动，累积数组后调用
  detect_pattern / evaluate_bar / sma 纯函数，signal_only 双用途
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import numpy as np
import backtrader as bt

from .base import ABaseStrategy
from .indicators import sma

logger = logging.getLogger(__name__)

_VOL_AVG_BARS = 5
"""基准量窗口（与 golden-pit 保持一致）"""

_CAP_MIN_YI = 0.5
_CAP_MAX_YI = 1e5
"""流通市值的合理区间（亿元）——超出视为脏数据，不做判定"""


# ── 参数 ──

_DEFAULTS: dict[str, Any] = {
    # 生命线
    "ma_period": 20,
    "min_bars": 120,
    # 前提过滤
    "max_market_cap": 80.0,
    "max_price": 15.0,
    "prefer_price": 13.0,
    "limit_up_lookback_days": 110,
    "limit_up_recent_days": 20,
    "limit_up_pct_main": 0.10,
    "limit_up_pct_creat": 0.20,
    "limit_up_pct_bse": 0.30,
    "limit_up_tol": 0.015,
    # 放量长上影（"上引"）
    "vol_mult": 2.0,
    "base_min_days": 5,
    "shadow_body_ratio": 2.0,
    "shadow_range_pct": 0.35,
    "shadow_lookback": 60,
    # 长下影（"下引"）
    "lower_body_ratio": 2.0,
    "lower_range_pct": 0.35,
    "wash_vol_mult": 1.5,
    # 缩量调整
    "quiet_ratio": 0.70,
    "min_adjust_days": 10,
    # 买点一：回踩长上影底部
    "revisit_tol": 0.02,
    "revisit_deep_tol": 0.05,
    "revisit_window": 15,
    # 卖出纪律
    "shrink_vol_ratio": 0.70,
    "small_body_pct": 0.02,
    "big_yin_pct": 0.03,
    "heavy_bear_vol_ratio": 1.0,
    "ma20_overrides_wash": True,
    # v1 不实现（保留开关以便后续扩展）
    "use_bonus_pit": False,
    "add_on_wash": False,
}

STRATEGY_META: dict[str, Any] = {
    "name": "上下引捉妖",
    "category": "pattern",
    "timeframe": "1d",
    "params": dict(_DEFAULTS),
    "params_desc": {
        "ma_period": "生命线均线周期（视频明确为 20 日线）",
        "max_market_cap": "流通市值上限（亿元），0 表示不校验",
        "max_price": "股价上限（元）",
        "prefer_price": "更优股价上限（仅记入理由，不作硬门槛）",
        "limit_up_lookback_days": "涨停距今上限（交易日）",
        "limit_up_recent_days": "涨停距今下限（交易日）",
        "vol_mult": "放量长上影的量能倍数（相对缩量调整期均量）",
        "shadow_body_ratio": "长上影 / 实体的最小比值",
        "shadow_range_pct": "长上影 / 当日振幅的最小占比",
        "quiet_ratio": "缩量调整的均量上限（相对涨停前均量）",
        "min_adjust_days": "缩量调整的最少天数",
        "revisit_tol": "回踩长上影低点的容差",
        "wash_vol_mult": "带量长下影的量能倍数（相对前 5 日均量）",
    },
    "logic": ("小市值+低价+涨停后缩量调整：放量长上影回踩底部买入（买点一）/ "
              "带量长下影震仓买入（买点二）；缩量小阴或跌破 MA20 卖出，"
              "带量大阴带长下影不卖"),
}


# ── 纯函数：前提过滤 ──

def float_cap_yi(amount: Any, turnover_rate: Any) -> Optional[float]:
    """流通市值（亿元）= 成交额(元) × 100 / 换手率(%)

    推导：换手率% = 成交量/流通股本×100 → 流通股本 = 成交量×100/换手率；
    成交均价 = 成交额/成交量；流通市值 = 流通股本 × 均价
            = **成交额 × 100 / 换手率**（成交量被约掉）。

    因此该式**与成交量单位（手/股）无关**，也**与复权口径无关**（不含任何价格
    字段），结果即当日真实流通市值——不需要额度外的股本/市值字段。

    Args:
        amount: 当日成交额（元）
        turnover_rate: 当日换手率（%，如 5.0 表示 5%）

    Returns:
        亿元；换手率为 0/None/负或成交额非正、或结果越界 → None（不可判定）
    """
    try:
        amt = float(amount)
        tr = float(turnover_rate)
    except (TypeError, ValueError):
        return None
    if amt <= 0 or tr <= 0:
        return None
    yi = amt * 100.0 / tr / 1e8
    if not (_CAP_MIN_YI <= yi <= _CAP_MAX_YI):
        return None
    return yi


def limit_up_pct_for(code: str, params: dict[str, Any]) -> float:
    """按代码前缀取涨停幅度：创业板/科创板 20%、北交所 30%、其余（主板）10%"""
    num = str(code or "").split(".")[0]
    if num.startswith(("30", "688", "689")):
        return float(params.get("limit_up_pct_creat", 0.20))
    if num.startswith(("4", "8", "920")):
        return float(params.get("limit_up_pct_bse", 0.30))
    return float(params.get("limit_up_pct_main", 0.10))


def find_last_limit_up(close: np.ndarray, i: int, *, params: dict[str, Any],
                       code: str = "") -> Optional[int]:
    """在 `[i-lookback_days, i-recent_days]` 内找最近一次涨停的下标

    两端约束都来自视频："前期有涨停"——太近（短于 `recent_days`）说明调整不充分，
    太远（超过 `lookback_days`）说明形态已过期。
    """
    lookback = int(params.get("limit_up_lookback_days", 110))
    recent = int(params.get("limit_up_recent_days", 20))
    pct = limit_up_pct_for(code, params) - float(params.get("limit_up_tol", 0.015))
    lo = max(1, i - lookback)
    hi = i - recent
    if hi < lo:
        return None
    for k in range(hi, lo - 1, -1):
        prev = float(close[k - 1])
        if prev <= 0:
            continue
        if float(close[k]) / prev - 1.0 >= pct:
            return k
    return None


def is_quiet_adjustment(vol: np.ndarray, t0: int, k: int, *,
                        quiet_ratio: float, min_days: int) -> bool:
    """涨停日 `t0` 之后、影线日 `k` 之前是否为「缩量调整」

    调整期取开区间 `(t0, k)`（不含涨停日与影线日）：天数 ≥ `min_days`，且区间
    均量 ≤ 涨停前均量 × `quiet_ratio`。
    """
    days = k - t0 - 1
    if days < int(min_days):
        return False
    base_slice = np.asarray(vol[max(0, t0 - _VOL_AVG_BARS):t0], dtype=float)
    if base_slice.size == 0:
        return False
    base = float(np.mean(base_slice))
    if base <= 0:
        return False
    adj = np.asarray(vol[t0 + 1:k], dtype=float)
    if adj.size == 0:
        return False
    return float(np.mean(adj)) <= base * float(quiet_ratio)


# ── 纯函数：影线几何 ──

def _shadow_metrics(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                    close: np.ndarray, k: int) -> tuple[float, float, float, float]:
    """(上影, 下影, 实体, 振幅)"""
    o, h, l, c = (float(open_[k]), float(high[k]),
                  float(low[k]), float(close[k]))
    rng = h - l
    return (h - max(o, c), min(o, c) - l, abs(c - o), rng)


def is_long_upper_shadow(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                         close: np.ndarray, k: int, *,
                         body_ratio: float, range_pct: float) -> bool:
    """长上影：上影 ≥ 实体 × `body_ratio`（实体过小时按振幅 5% 兜底），
    且上影占当日振幅 ≥ `range_pct`"""
    upper, _lower, body, rng = _shadow_metrics(open_, high, low, close, k)
    if rng <= 0 or upper <= 0:
        return False
    if upper < body_ratio * max(body, rng * 0.05):
        return False
    return upper / rng >= range_pct


def is_long_lower_shadow(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                         close: np.ndarray, k: int, *,
                         body_ratio: float, range_pct: float) -> bool:
    """长下影（与长上影对称）"""
    _upper, lower, body, rng = _shadow_metrics(open_, high, low, close, k)
    if rng <= 0 or lower <= 0:
        return False
    if lower < body_ratio * max(body, rng * 0.05):
        return False
    return lower / rng >= range_pct


# ── 纯函数：放量影线 ──

def find_volume_upper_shadow(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                             close: np.ndarray, vol: np.ndarray, end_idx: int, *,
                             t0: int, params: dict[str, Any]) -> Optional[int]:
    """在 `(t0, end_idx]` 内从近到远找「放量长上影」（"上引"事件）

    放量口径：当日量 ≥ 该日之前调整期均量 × `vol_mult`。**无量的上影一律不认**
    （UP 主明确排除缩量上影）。
    """
    lookback = int(params.get("shadow_lookback", 60))
    vol_mult = float(params.get("vol_mult", 2.0))
    body_ratio = float(params.get("shadow_body_ratio", 2.0))
    range_pct = float(params.get("shadow_range_pct", 0.35))
    base_min = int(params.get("base_min_days", 5))
    lo = max(int(t0) + 1, int(end_idx) - lookback + 1)
    for k in range(int(end_idx), lo - 1, -1):
        if not is_long_upper_shadow(open_, high, low, close, k,
                                    body_ratio=body_ratio, range_pct=range_pct):
            continue
        adj = np.asarray(vol[int(t0) + 1:k], dtype=float)
        if adj.size < base_min:
            continue
        base = float(np.mean(adj))
        if base > 0 and float(vol[k]) >= base * vol_mult:
            return k
    return None


def find_volume_lower_shadow(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                             close: np.ndarray, vol: np.ndarray,
                             start: int, end: int, *,
                             params: dict[str, Any]) -> Optional[int]:
    """在 `[start, end]` 内从近到远找「带量长下影」（"下引"震仓事件）"""
    body_ratio = float(params.get("lower_body_ratio", 2.0))
    range_pct = float(params.get("lower_range_pct", 0.35))
    wash_mult = float(params.get("wash_vol_mult", 1.5))
    for k in range(int(end), int(start) - 1, -1):
        if not is_long_lower_shadow(open_, high, low, close, k,
                                    body_ratio=body_ratio, range_pct=range_pct):
            continue
        base_slice = np.asarray(vol[max(0, k - _VOL_AVG_BARS):k], dtype=float)
        base = float(np.mean(base_slice)) if base_slice.size else 0.0
        if base > 0 and float(vol[k]) >= base * wash_mult:
            return k
    return None


# ── 纯函数：卖出形态 ──

def is_shrink_small_yin(open_: np.ndarray, close: np.ndarray, vol: np.ndarray,
                        i: int, *, params: dict[str, Any]) -> bool:
    """缩量小阴：阴线 + 实体小 + 量较前日萎缩（视频里的卖出信号）"""
    if i < 1:
        return False
    o, c = float(open_[i]), float(close[i])
    if c >= o or o <= 0:
        return False
    if abs(c - o) / o > float(params.get("small_body_pct", 0.02)):
        return False
    prev = float(vol[i - 1])
    if prev <= 0:
        return False
    return float(vol[i]) <= prev * float(params.get("shrink_vol_ratio", 0.70))


def is_big_yin_long_lower(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                          close: np.ndarray, vol: np.ndarray, i: int, *,
                          params: dict[str, Any]) -> bool:
    """带量大阴 + 长下影——主力震仓吸筹的形态（视频："这种不要卖"）

    注意：这是**抑制卖出**的条件，不是卖出条件；空仓时它也可以是买点二。
    """
    if i < 1:
        return False
    o, c = float(open_[i]), float(close[i])
    if o <= 0 or c >= o:
        return False
    if (c - o) / o > -float(params.get("big_yin_pct", 0.03)):
        return False
    if not is_long_lower_shadow(open_, high, low, close, i,
                                body_ratio=float(params.get("lower_body_ratio", 2.0)),
                                range_pct=float(params.get("lower_range_pct", 0.35))):
        return False
    prev = float(vol[i - 1])
    if prev <= 0:
        return False
    return float(vol[i]) >= prev * float(params.get("heavy_bear_vol_ratio", 1.0))


# ── 前提过滤与形态判定 ──

def _hold(reason: str = "") -> dict[str, Any]:
    return {"signal": "hold", "reason": reason, "pattern": None}


def passed_prefilter(close: np.ndarray, vol: np.ndarray, i: int, *,
                     params: dict[str, Any], code: str = "",
                     market_cap: Optional[float] = None) -> dict[str, Any]:
    """选股前提过滤（股价 / 流通市值 / 前期涨停）

    「缩量调整」需与影线日配对，在 `detect_pattern` 里校验（那里才知道 `k`）。

    Args:
        market_cap: 买点当根的流通市值（亿元）。None 表示数据不可得（回测路径），
            此时**跳过市值条件**并在返回里标 `market_cap_checked=False`

    Returns:
        {"passed", "reason", "limit_up_idx", "market_cap_checked"}
    """
    cap_checked = market_cap is not None
    max_cap = float(params.get("max_market_cap", 0) or 0)
    if cap_checked and max_cap > 0 and float(market_cap) > max_cap:
        return {"passed": False, "market_cap_checked": True, "limit_up_idx": None,
                "reason": f"流通市值 {float(market_cap):.1f} 亿超上限 {max_cap:.0f} 亿"}

    px = float(close[i])
    max_price = float(params.get("max_price", 0) or 0)
    if max_price > 0 and px > max_price:
        return {"passed": False, "market_cap_checked": cap_checked, "limit_up_idx": None,
                "reason": f"股价 {px:.2f} 超上限 {max_price:.0f} 元"}

    t0 = find_last_limit_up(close, i, params=params, code=code)
    if t0 is None:
        return {"passed": False, "market_cap_checked": cap_checked, "limit_up_idx": None,
                "reason": "前期无涨停（或已超出回看窗）"}

    return {"passed": True, "reason": "", "limit_up_idx": t0,
            "market_cap_checked": cap_checked}


def detect_pattern(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                   close: np.ndarray, vol: np.ndarray, i: int, *,
                   params: dict[str, Any], code: str = "",
                   market_cap: Optional[float] = None) -> dict[str, Any]:
    """检测第 i 根是否构成买点（前提过滤 + 上引/下引两买点）

    买点二优先于买点一：下影震仓比回踩更晚、也是主力已动手的确认。

    Returns:
        {"matched", "reason", "shadow_idx", "limit_up_idx", "buy_kind", "detail",
         "market_cap_checked"}
        buy_kind: "up"=上引回踩 / "down"=下引震仓
    """
    miss = {"matched": False, "shadow_idx": None, "limit_up_idx": None,
            "buy_kind": None, "detail": None,
            "market_cap_checked": market_cap is not None}

    pre = passed_prefilter(close, vol, i, params=params, code=code,
                           market_cap=market_cap)
    if not pre["passed"]:
        return {**miss, "reason": pre["reason"],
                "market_cap_checked": pre["market_cap_checked"]}
    t0 = pre["limit_up_idx"]
    miss["market_cap_checked"] = pre["market_cap_checked"]

    def _cap_note() -> str:
        return "" if pre["market_cap_checked"] else "（市值未校验）"

    # 买点二：当日为带量长下影（震仓），且此前有放量长上影
    if find_volume_lower_shadow(open_, high, low, close, vol, i, i, params=params) is not None:
        k2 = find_volume_upper_shadow(open_, high, low, close, vol, i - 1,
                                      t0=t0, params=params)
        if k2 is not None and is_quiet_adjustment(
                vol, t0, k2, quiet_ratio=float(params.get("quiet_ratio", 0.70)),
                min_days=int(params.get("min_adjust_days", 10))):
            return {"matched": True, "buy_kind": "down", "shadow_idx": k2,
                    "limit_up_idx": t0,
                    "market_cap_checked": pre["market_cap_checked"],
                    "reason": f"带量长下影震仓（前有放量长上影）{_cap_note()}",
                    "detail": f"上影日 {k2} → 震仓长下影日 {i}{_cap_note()}"}

    # 买点一：回踩到放量长上影的低点附近
    k = find_volume_upper_shadow(open_, high, low, close, vol, i - 1,
                                 t0=t0, params=params)
    if k is not None and (i - k) <= int(params.get("revisit_window", 15)):
        if is_quiet_adjustment(vol, t0, k,
                               quiet_ratio=float(params.get("quiet_ratio", 0.70)),
                               min_days=int(params.get("min_adjust_days", 10))):
            shadow_low = float(low[k])
            tol = float(params.get("revisit_tol", 0.02))
            deep = float(params.get("revisit_deep_tol", 0.05))
            touched = float(low[i]) <= shadow_low * (1 + tol)
            survived = float(close[i]) >= shadow_low * (1 - deep)
            if touched and survived:
                return {"matched": True, "buy_kind": "up", "shadow_idx": k,
                        "limit_up_idx": t0,
                        "market_cap_checked": pre["market_cap_checked"],
                        "reason": (f"回踩放量长上影低点 {shadow_low:.2f}"
                                   f"（{i - k} 根内）{_cap_note()}"),
                        "detail": (f"涨停日 {t0} → 放量长上影 {k} → "
                                   f"回踩日 {i}{_cap_note()}")}

    return {**miss, "reason": "未见回踩/震仓触发"}


def evaluate_bar(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                 close: np.ndarray, vol: np.ndarray, ma: np.ndarray, i: int, *,
                 params: dict[str, Any], code: str = "",
                 market_cap: Optional[float] = None) -> dict[str, Any]:
    """判断第 i 根 K 线是否产生买卖信号（纯函数）

    **回测与选股扫描共用的单一判定源**——`Strategy._next_logic` 与
    `scan_recent_buy` 都调它，避免两处口径漂移。只回答"这一根是否触发"，
    不管持仓状态（持仓约束由调用方处理）。

    优先级：震仓形态抑制卖出 → 缩量小阴/跌破 MA20 卖出 → 买点二 → 买点一。

    Args:
        market_cap: 买点当根的流通市值（亿元）；None 时跳过市值条件

    Returns:
        {"signal": "buy"|"sell"|"hold", "reason": str, "pattern": dict|None}
    """
    ma_period = int(params["ma_period"])
    if i < 1 or np.isnan(ma[i]) or np.isnan(ma[i - 1]):
        return _hold()

    wash_hold = is_big_yin_long_lower(open_, high, low, close, vol, i, params=params)
    broken = float(close[i]) < float(ma[i])

    # 卖出①：缩量小阴（震仓形态下不卖）
    if not wash_hold and is_shrink_small_yin(open_, close, vol, i, params=params):
        return {"signal": "sell", "reason": "缩量小阴（无资金承接）", "pattern": None}

    # 卖出②：收盘跌破 MA20（交叉语义）；震仓形态且未开覆盖时不出
    if (float(close[i]) < float(ma[i]) and float(close[i - 1]) >= float(ma[i - 1])
            and not (wash_hold and not bool(params.get("ma20_overrides_wash", True)))):
        return {"signal": "sell",
                "reason": f"收盘 {float(close[i]):.2f} 跌破 MA{ma_period}",
                "pattern": None}

    # 买点需站上 MA20（视频：只操作股价在 20 日线上方的票）
    if broken:
        return _hold()

    pat = detect_pattern(open_, high, low, close, vol, i, params=params,
                         code=code, market_cap=market_cap)
    if not pat["matched"]:
        return _hold()
    return {"signal": "buy", "reason": pat["reason"], "pattern": pat}


def scan_recent_buy(open_: np.ndarray, high: np.ndarray, low: np.ndarray,
                    close: np.ndarray, vol: np.ndarray, date_strs: list[str], *,
                    params: dict[str, Any], code: str = "",
                    market_caps: Optional[np.ndarray] = None,
                    lookback_days: int = 5) -> list[dict[str, Any]]:
    """扫描序列末尾 `lookback_days` 根内的买入信号（供全市场选股用）

    Args:
        market_caps: 与 K 线等长的流通市值数组（亿元）；整数组为 None 表示数据
            不可得（跳过市值条件——回测与选股共用同一判定源，不做第二套实现）；
            **单个元素为 None** 表示该股换手率缺失、市值不可判定，选股时保守剔除

    Returns:
        [{"date", "signal", "reason", "price"}, ...]，无命中返回 []
    """
    n = len(close)
    if n < int(params.get("min_bars", 120)):
        return []
    ma = sma(np.asarray(close, dtype=float), int(params["ma_period"]))
    hits: list[dict[str, Any]] = []
    for i in range(max(1, n - lookback_days), n):
        cap: Optional[float] = None
        if market_caps is not None:
            raw = market_caps[i] if i < len(market_caps) else None
            if raw is None:
                continue          # 换手率缺失 → 市值不可判定，保守剔除该股
            cap = float(raw)
        r = evaluate_bar(open_, high, low, close, vol, ma, i, params=params,
                         code=code, market_cap=cap)
        if r["signal"] == "buy":
            hits.append({"date": date_strs[i], "signal": "buy",
                         "reason": r["reason"], "price": float(close[i])})
    return hits


# ── 图表形态标注（回测可插拔：引擎按策略 key 调用） ──

def calc_pattern_marks(kline: dict[str, Any], merged: dict[str, Any],
                       signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为每个买入信号标出「放量长上影 → 触发」两段（供 K 线图高亮核对）

    Returns:
        [{"buy_date", "limit_up_date", "shadow_date", "trigger_date", "buy_kind",
          "detail"}, ...]；`limit_up_date` 是前提条件里的前期涨停日，供图上标注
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
        code = str(kline.get("code", ""))

        marks: list[dict[str, Any]] = []
        for sig in signals:
            if sig.get("signal") != "buy":
                continue
            i = idx_of.get(str(sig.get("date")))
            if i is None or i < 1:
                continue
            pat = detect_pattern(open_, high, low, close, vol, i,
                                 params=merged, code=code, market_cap=None)
            if not pat["matched"] or pat["shadow_idx"] is None:
                continue
            marks.append({
                "buy_date": dates[i],
                # 前提条件的关键事件：前期涨停日（图上要能标出来才能核对
                # 「涨停 → 缩量调整 → 放量长上影 → 触发」整条链）
                "limit_up_date": (dates[pat["limit_up_idx"]]
                                  if pat.get("limit_up_idx") is not None else None),
                "shadow_date": dates[pat["shadow_idx"]],
                "trigger_date": dates[i],
                "buy_kind": pat["buy_kind"],
                "detail": pat["detail"],
            })
        return marks
    except Exception:
        logger.exception("上下引形态标注计算失败，置空")
        return []


# ── 策略类（三步规范第三步） ──

class Strategy(ABaseStrategy):
    """上下引捉妖法（Backtrader 原生形态）

    signal_only 双用途：
      - signal_only=False（回测）：信号记录到 bt_signals，由回测引擎统一撮合
      - signal_only=True（信号评估/选股）：最新信号存 latest_signal，不下单
    """

    params = tuple(_DEFAULTS.items())

    def __init__(self):
        self._open: list[float] = []
        self._high: list[float] = []
        self._low: list[float] = []
        self._close: list[float] = []
        self._vol: list[float] = []
        self._dates: list[str] = []

    def _eval_params(self) -> dict[str, Any]:
        """当前参数转成 evaluate_bar 所需形式（回测与选股共用同一份）"""
        return {k: getattr(self.p, k) for k in _DEFAULTS}

    def _next_logic(self):
        self._dates.append(self.data.datetime.date(0).strftime("%Y%m%d"))
        self._open.append(float(self.data.open[0]))
        self._high.append(float(self.data.high[0]))
        self._low.append(float(self.data.low[0]))
        self._close.append(float(self.data.close[0]))
        self._vol.append(float(self.data.volume[0]))

        n = len(self._close)
        if n < int(self.p.min_bars):
            return

        close = np.asarray(self._close, dtype=float)
        ma = sma(close, int(self.p.ma_period))
        i = n - 1
        r = evaluate_bar(
            np.asarray(self._open, dtype=float),
            np.asarray(self._high, dtype=float),
            np.asarray(self._low, dtype=float),
            close, np.asarray(self._vol, dtype=float), ma, i,
            params=self._eval_params(),
            code=str(getattr(self.data, "_name", "") or ""),
        )
        if r["signal"] == "hold":
            return
        # 持仓约束：空仓不卖、持仓不买（判定本身与持仓无关，见 evaluate_bar）
        if r["signal"] == "sell" and not self.position.size:
            return
        if r["signal"] == "buy" and self.position.size:
            return
        self._signal(r["signal"], r["reason"], pattern=r.get("pattern"))
