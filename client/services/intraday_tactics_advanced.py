"""分时做T战术层高级能力（spec 63 Phase 1-3）

包含：
- recognize_style：8 种分时风格识别
- assess_texture：走势质地（脉冲/匀速/震荡）
- assess_linkage：个股与指数联动
- screen_target：振幅/流动性/换手筛选
- classify_regime：ADX regime 门控（带非对称确认）
- build_profile / save_profile / load_profile / refresh_profile：个股风格画像
- build_advice：结合持仓成本、底仓和成本覆盖的只读建议

所有函数只产出研究参考，不下单。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

STYLE_ORDER = (
    "单边下跌", "单边上扬", "冲高回落", "探底回升",
    "高开低走", "低开高走", "尾盘异动", "横盘震荡", "平开震荡",
)
HI_CHG, LO_CHG = 1.5, 1.5
HI_EARLY, LO_EARLY = 0.5, 0.5
PULLBACK, REBOUND, OPEN_GAP = 1.0, 1.0, 1.0
VWAP_STRONG, EARLY, TIGHT = 0.5, 0.3, 0.3
FLAT_AMP, TAIL_MOVE, TAIL_AMT = 1.0, 0.8, 0.15
EARLY_BARS = 30
TRADING_BARS = 240

MIN_AMOUNT = 100_000_000.0
MIN_AMPLITUDE = 2.0
MIN_TURNOVER = 1.0
TRADE_COST_PCT = 0.12
EXPECTED_EDGE_PCT = 0.169
MAX_T_POSITION_PCT = 30.0

_REGIME_STATE: dict[str, dict[str, Any]] = {}
_PROFILE_TABLE_READY = False
_PROFILE_LOCK = threading.RLock()


def _nums(values) -> np.ndarray:
    return np.asarray([float(x) for x in (values or []) if x is not None], dtype=float)


def intraday_metrics(intra: Optional[dict]) -> dict[str, Any]:
    """从标准分时 dict 计算风格识别所需派生量。"""
    if not intra:
        return {}
    prices = _nums(intra.get("prices"))
    if len(prices) == 0:
        return {}
    avg = _nums(intra.get("avg_prices"))
    amounts = _nums(intra.get("amounts"))
    n = len(prices)
    pre = float(intra.get("pre_close") or prices[0] or 0)
    open_px = float(intra.get("open") or prices[0] or 0)
    close = float(prices[-1])
    high = float(np.max(prices))
    low = float(np.min(prices))
    hi_idx = int(np.argmax(prices))
    lo_idx = int(np.argmin(prices))
    vwap = float(avg[-1]) if len(avg) and avg[-1] > 0 else float(np.mean(prices))
    tail_bars = min(30, n)
    tail_dir = ((close / prices[-tail_bars] - 1) * 100
                if tail_bars > 1 and prices[-tail_bars] > 0 else 0.0)
    total_amt = float(np.sum(amounts)) if len(amounts) else 0.0
    tail_amt = float(np.sum(amounts[-tail_bars:])) if len(amounts) else 0.0
    return {
        "bars": n,
        "pre_close": pre,
        "open": open_px,
        "close": close,
        "high": high,
        "low": low,
        "open_chg": round((open_px / pre - 1) * 100, 4) if pre > 0 else 0.0,
        "high_chg": round((high / pre - 1) * 100, 4) if pre > 0 else 0.0,
        "low_chg": round((low / pre - 1) * 100, 4) if pre > 0 else 0.0,
        "hi_frac": hi_idx / max(n - 1, 1),
        "lo_frac": lo_idx / max(n - 1, 1),
        "drawdown": round((high - close) / high * 100, 4) if high > 0 else 0.0,
        "rebound": round((close - low) / low * 100, 4) if low > 0 else 0.0,
        "amplitude": round((high - low) / pre * 100, 4) if pre > 0 else 0.0,
        "close_vs_vwap": round((close / vwap - 1) * 100, 4) if vwap > 0 else 0.0,
        "tail_dir": round(tail_dir, 4),
        "tail_amt_ratio": round(tail_amt / total_amt, 4) if total_amt > 0 else 0.0,
    }


def recognize_style(intra: Optional[dict], daily: Optional[dict] = None) -> dict[str, Any]:
    """识别 8 种分时风格；早盘数据不足时只给开盘方向。"""
    _ = daily
    m = intraday_metrics(intra)
    if not m:
        return {"style": "数据不足", "confidence": 0.0, "reason": "无分时数据", "metrics": {}}
    bars = int(m["bars"])
    confidence = min(1.0, bars / TRADING_BARS)
    if bars < EARLY_BARS:
        if m["open_chg"] >= OPEN_GAP:
            style = "高开"
        elif m["open_chg"] <= -OPEN_GAP:
            style = "低开"
        else:
            style = "平开"
        direction = "走强" if m["close"] >= m["open"] else "走弱"
        return {"style": style + direction, "confidence": round(confidence, 3),
                "reason": f"早盘仅 {bars} 根，方向为{direction}", "metrics": m}

    if (m["hi_frac"] <= EARLY and m["rebound"] <= TIGHT
            and m["close"] < m["pre_close"]):
        style, reason = "单边下跌", "日内高点靠前且反弹幅度很小"
    elif (m["lo_frac"] <= EARLY and m["drawdown"] <= TIGHT
          and m["close"] > m["pre_close"]):
        style, reason = "单边上扬", "日内低点靠前且自高点回撤很小"
    elif (m["high_chg"] >= HI_CHG and m["hi_frac"] <= HI_EARLY
          and m["drawdown"] >= PULLBACK):
        style, reason = "冲高回落", "早盘冲高后回撤超过阈值"
    elif (m["low_chg"] <= -LO_CHG and m["lo_frac"] <= LO_EARLY
          and m["rebound"] >= REBOUND):
        style, reason = "探底回升", "早盘探底后回升超过阈值"
    elif (m["open_chg"] >= OPEN_GAP and m["close"] < m["open"]
          and m["tail_dir"] < 0):
        style, reason = "高开低走", "高开后尾盘走弱"
    elif (m["open_chg"] <= -OPEN_GAP and m["close"] > m["open"]
          and m["close_vs_vwap"] > VWAP_STRONG):
        style, reason = "低开高走", "低开后站上均价线"
    elif abs(m["tail_dir"]) >= TAIL_MOVE and m["tail_amt_ratio"] >= TAIL_AMT:
        style, reason = "尾盘异动", "尾盘价格与成交额同时放大"
    elif m["amplitude"] <= FLAT_AMP:
        style, reason = "横盘震荡", "日内振幅较小"
    else:
        style, reason = "平开震荡", "未命中强形态，按震荡处理"
    return {"style": style, "confidence": round(confidence, 3),
            "reason": reason, "metrics": m}


def assess_texture(intra: Optional[dict]) -> dict[str, Any]:
    """根据路径效率与单段脉冲占比识别走势质地。"""
    if not intra:
        return {"texture": "数据不足", "path_efficiency": 0.0,
                "pulse_share": 0.0, "reason": "无分时数据"}
    prices = _nums(intra.get("prices"))
    if len(prices) < 5:
        return {"texture": "数据不足", "path_efficiency": 0.0,
                "pulse_share": 0.0, "reason": "分时数据不足"}
    diffs = np.diff(prices)
    path = float(np.sum(np.abs(diffs)))
    net = abs(float(prices[-1] - prices[0]))
    efficiency = net / path if path > 0 else 0.0
    window = min(15, max(2, len(prices) // 5))
    moves = [abs(float(prices[i] - prices[i - window])) for i in range(window, len(prices))]
    pulse_share = max(moves, default=0.0) / path if path > 0 else 0.0
    if pulse_share >= 0.35:
        texture = "脉冲型"
        reason = "单段波动占全天路径比例较高"
    elif efficiency >= 0.2 and pulse_share < 0.25:
        texture = "匀速型"
        reason = "价格路径较连续，脉冲占比低"
    else:
        texture = "震荡型"
        reason = "往返波动多，方向效率低"
    return {"texture": texture, "path_efficiency": round(efficiency, 4),
            "pulse_share": round(pulse_share, 4), "reason": reason}


def _returns(prices: np.ndarray) -> np.ndarray:
    if len(prices) < 2:
        return np.array([])
    base = prices[:-1]
    valid = base > 0
    return np.diff(prices)[valid] / base[valid]


def assess_linkage(stock_intra: Optional[dict], index_intra: Optional[dict]) -> dict[str, Any]:
    """计算个股与指数的日内收益相关性、beta 和相对强弱。"""
    if not stock_intra or not index_intra:
        return {"label": "无联动数据", "sync_corr": 0.0, "beta": 0.0,
                "rs_intraday": 0.0, "reason": "缺个股或指数分时"}
    s = _nums(stock_intra.get("prices"))
    i = _nums(index_intra.get("prices"))
    n = min(len(s), len(i))
    if n < 5:
        return {"label": "数据不足", "sync_corr": 0.0, "beta": 0.0,
                "rs_intraday": 0.0, "reason": "对齐后不足 5 根"}
    sr = _returns(s[-n:])
    ir = _returns(i[-n:])
    m = min(len(sr), len(ir))
    sr, ir = sr[-m:], ir[-m:]
    if m < 3 or np.std(sr) == 0 or np.std(ir) == 0:
        corr = beta = 0.0
    else:
        corr = float(np.corrcoef(sr, ir)[0, 1])
        beta = float(np.cov(sr, ir, ddof=0)[0, 1] / np.var(ir))
    stock_ret = (s[-1] / s[-n] - 1) * 100 if s[-n] > 0 else 0.0
    index_ret = (i[-1] / i[-n] - 1) * 100 if i[-n] > 0 else 0.0
    rs = stock_ret - index_ret
    label = "系统性联动" if corr >= 0.7 else ("弱联动" if corr >= 0.3 else "独立走势")
    return {"label": label, "sync_corr": round(corr, 4),
            "beta": round(beta, 4), "rs_intraday": round(rs, 4),
            "stock_return_pct": round(stock_ret, 4),
            "index_return_pct": round(index_ret, 4),
            "reason": f"日内相关性 {corr:.2f}，相对指数 {rs:+.2f}%"}


def screen_target(daily: Optional[dict]) -> dict[str, Any]:
    """振幅/成交额/换手率门槛；不满足则不适合做T。"""
    if not daily:
        return {"eligible": False, "reasons": ["无日K数据"],
                "amount": 0.0, "amplitude": 0.0, "turnover": 0.0}
    close = _nums(daily.get("close"))
    high = _nums(daily.get("high"))
    low = _nums(daily.get("low"))
    amount = _nums(daily.get("amount"))
    turnover = _nums(daily.get("turnover_rate"))
    if len(close) < 2:
        return {"eligible": False, "reasons": ["日K不足"],
                "amount": 0.0, "amplitude": 0.0, "turnover": 0.0}
    last_amp = ((high[-1] - low[-1]) / close[-2] * 100
                if close[-2] > 0 else 0.0)
    avg_amount = float(np.mean(amount[-20:])) if len(amount) else 0.0
    avg_turnover = float(np.mean(turnover[-20:])) if len(turnover) else 0.0
    reasons = []
    if avg_amount < MIN_AMOUNT:
        reasons.append("20日均成交额不足1亿元")
    if last_amp < MIN_AMPLITUDE:
        reasons.append("当日振幅不足2%")
    if avg_turnover and avg_turnover < MIN_TURNOVER:
        reasons.append("20日均换手率不足1%")
    return {"eligible": not reasons, "reasons": reasons,
            "amount": round(avg_amount, 2), "amplitude": round(last_amp, 3),
            "turnover": round(avg_turnover, 3)}


def classify_regime(daily: Optional[dict], state_key: str = "default") -> dict[str, Any]:
    """ADX regime 门控：趋势/震荡均需连续确认，其余为 transition。"""
    if not daily:
        return {"regime": "transition", "adx": None, "reason": "无日K数据"}
    high = _nums(daily.get("high"))
    low = _nums(daily.get("low"))
    close = _nums(daily.get("close"))
    if len(close) < 35:
        return {"regime": "transition", "adx": None, "reason": "日K不足 35 根"}
    from client.domain.strategies.indicators import adx
    _, _, adx_values = adx(high, low, close, 14)
    valid = adx_values[~np.isnan(adx_values)]
    if len(valid) == 0:
        return {"regime": "transition", "adx": None, "reason": "ADX 未就绪"}
    value = float(valid[-1])
    candidate = "trend" if value > 25 else ("range" if value < 20 else "transition")
    need = {"trend": 2, "range": 3}.get(candidate, 1)
    state = _REGIME_STATE.setdefault(state_key, {"candidate": "", "count": 0, "regime": "transition"})
    if candidate == state["candidate"]:
        state["count"] += 1
    else:
        state["candidate"], state["count"] = candidate, 1
    if candidate in ("trend", "range") and state["count"] >= need:
        state["regime"] = candidate
    elif candidate == "transition":
        state["regime"] = "transition"
    return {"regime": state["regime"], "candidate": candidate,
            "adx": round(value, 3), "confirm_count": state["count"],
            "reason": f"ADX={value:.1f}，候选 {candidate} 连续 {state['count']} 次"}


def build_profile(code: str, intraday_days: list[dict],
                  daily_returns: Optional[list[float]] = None) -> dict[str, Any]:
    """按历史分时风格统计个股画像。"""
    counts: dict[str, int] = {}
    next_stats: dict[str, list[float]] = {}
    valid_days = [x for x in intraday_days if x]
    for idx, intra in enumerate(valid_days):
        style = recognize_style(intra)["style"]
        if style == "数据不足":
            continue
        counts[style] = counts.get(style, 0) + 1
        if daily_returns is not None and idx < len(daily_returns):
            next_stats.setdefault(style, []).append(float(daily_returns[idx]))
    total = sum(counts.values())
    dominant = max(counts, key=counts.get) if counts else "数据不足"
    parts = [f"近{total}个有效交易日{dominant}{counts.get(dominant, 0)}次"]
    for style, values in sorted(next_stats.items(), key=lambda kv: -len(kv[1]))[:2]:
        if values:
            win = sum(1 for v in values if v > 0) / len(values)
            avg = sum(values) / len(values)
            parts.append(f"{style}后均值{avg:+.2f}%（上涨概率{win * 100:.0f}%）")
    return {"stock_code": code, "sample_days": total,
            "style_counts": counts, "dominant_style": dominant,
            "profile_text": "；".join(parts)}


_PROFILE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS intraday_style_profile (
  stock_code VARCHAR(20) NOT NULL,
  as_of_date DATE NOT NULL,
  sample_days INT NOT NULL,
  style_counts JSON NOT NULL,
  profile_text VARCHAR(500) NOT NULL,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (stock_code, as_of_date)
) COMMENT='个股分时风格画像'
"""


def _ensure_profile_table() -> None:
    global _PROFILE_TABLE_READY
    if _PROFILE_TABLE_READY:
        return
    from client.services.db_pool import get_connection
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(_PROFILE_TABLE_SQL)
        conn.commit()
    finally:
        conn.close()
    _PROFILE_TABLE_READY = True


def save_profile(profile: dict[str, Any], as_of: Optional[date] = None) -> None:
    _ensure_profile_table()
    from client.services.db_pool import get_connection
    day = as_of or date.today()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO intraday_style_profile "
                "(stock_code, as_of_date, sample_days, style_counts, profile_text) "
                "VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                "sample_days=VALUES(sample_days), style_counts=VALUES(style_counts), "
                "profile_text=VALUES(profile_text)",
                (profile["stock_code"], day, profile["sample_days"],
                 json.dumps(profile["style_counts"], ensure_ascii=False),
                 profile["profile_text"][:500]))
        conn.commit()
    finally:
        conn.close()


def load_profile(code: str) -> Optional[dict[str, Any]]:
    try:
        _ensure_profile_table()
        from client.services.db_pool import execute_query
        rows = execute_query(
            "SELECT stock_code, as_of_date, sample_days, style_counts, profile_text "
            "FROM intraday_style_profile WHERE stock_code=%s "
            "ORDER BY as_of_date DESC LIMIT 1", (code,))
        if not rows:
            return None
        row = dict(rows[0])
        sc = row.get("style_counts")
        row["style_counts"] = json.loads(sc) if isinstance(sc, str) else (sc or {})
        row["as_of_date"] = str(row.get("as_of_date"))
        return row
    except Exception as e:  # noqa: BLE001 — 画像不可用不阻断当前建议
        logger.warning("读取分时画像失败(%s): %s", code, e)
        return None


def refresh_profile(code: str, days: int = 60,
                    source=None, persist: bool = True) -> dict[str, Any]:
    """从 MySQL 日K日期回溯分时并重建个股画像。"""
    if source is None:
        from client.services.data_source import DataSourceManager
        source = DataSourceManager().get_active()
    from client.services.db_pool import execute_query
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "WHERE stock_code=%s ORDER BY trade_date DESC LIMIT %s",
        (code, max(5, min(int(days), 250))))
    dates = sorted([r["trade_date"] for r in rows]) if rows else []
    days_data: list[dict] = []
    for day in dates:
        try:
            intra = source.get_intraday_by_date(code, day)
        except Exception as e:  # noqa: BLE001 — 单日缺失跳过
            logger.debug("画像分时缺失 %s/%s: %s", code, day, e)
            continue
        if intra:
            days_data.append(intra)
    profile = build_profile(code, days_data)
    if persist and profile["sample_days"] > 0:
        save_profile(profile)
    return {**profile, "requested_days": days, "loaded_days": len(days_data)}


def build_advice(sig: dict[str, Any], style: dict[str, Any], texture: dict[str, Any],
                 linkage: dict[str, Any], regime: dict[str, Any],
                 target: dict[str, Any], position: Optional[dict] = None,
                 profile: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """生成只读做T建议；任何不合规条件都返回 hold。"""
    if not target.get("eligible"):
        return {"action": "hold", "direction": "不交易", "quantity": 0,
                "confidence": 0, "cost_pass": False,
                "reason": "标的筛选未通过：" + "、".join(target.get("reasons") or []),
                "profile_text": (profile or {}).get("profile_text", "")}
    if regime.get("regime") == "transition":
        return {"action": "hold", "direction": "等待 regime 确认", "quantity": 0,
                "confidence": 0, "cost_pass": EXPECTED_EDGE_PCT > TRADE_COST_PCT,
                "reason": regime.get("reason", "市场环境未确认"),
                "profile_text": (profile or {}).get("profile_text", "")}
    bias = sig.get("bias", "neutral")
    texture_name = texture.get("texture", "数据不足")
    corr = abs(float(linkage.get("sync_corr") or 0))
    if bias == "neutral":
        action, direction, confidence = "hold", "观望", 0
        reason = "多因子未形成一致方向"
    elif bias == "strong" and texture_name != "脉冲型" and corr < 0.8:
        action, direction, confidence = "buy_t", "回踩低吸", 55 + min(15, sig.get("agree", 0) * 3)
        reason = "顺势偏强且非脉冲、非强联动，等待回踩做正T"
    elif bias == "weak" and corr < 0.8:
        action, direction, confidence = "sell_t", "反弹减T", 52 + min(15, sig.get("agree", 0) * 3)
        reason = "顺势偏弱且个股独立，反弹减T降低底仓风险"
    else:
        action, direction, confidence = "hold", "观望", 40
        reason = "联动过强或质地不适合做T，避免把板块波动当成个股机会"
    can_use = int((position or {}).get("can_use_volume") or 0)
    quantity = int(np.floor(can_use * MAX_T_POSITION_PCT / 100 / 100) * 100)
    expected_cost_pass = EXPECTED_EDGE_PCT > TRADE_COST_PCT
    if quantity <= 0 and action != "hold":
        action, direction = "hold", "底仓不足100股"
    if not expected_cost_pass and action != "hold":
        action, direction = "hold", "预期优势不足以覆盖交易成本"
    return {"action": action, "direction": direction, "quantity": quantity,
            "confidence": int(confidence), "cost_pass": expected_cost_pass,
            "expected_edge_pct": EXPECTED_EDGE_PCT,
            "estimated_cost_pct": TRADE_COST_PCT,
            "reason": reason,
            "profile_text": (profile or {}).get("profile_text", "")}


def narrate_advice(advice: dict[str, Any], style: dict[str, Any],
                   texture: dict[str, Any], linkage: dict[str, Any]) -> str:
    """LLM 解释层；不得改写数字，失败返回空串。"""
    from client.services.llm_client import call_llm
    prompt = json.dumps({
        "advice": advice, "style": style, "texture": texture, "linkage": linkage,
    }, ensure_ascii=False)
    return call_llm(
        "你是交易复盘解释器。只能解释输入中的数字和结论，不得新增或改写任何数字，"
        "不得给出确定性收益承诺。输出 2 句以内中文。",
        prompt, max_tokens=256, temperature=0.2, fallback_to_reasoning=False)
