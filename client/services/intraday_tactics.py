"""持仓分时多因子顺势信号（spec 63 §18 方向 C 的落地）

经 demo 标定（spec 63 §0.5）：纯分时形态（高抛低吸）train/test 符号相反、不可交易；
**多因子一致性（≥3 因子同向 + 宽阈值）的"顺势"信号**在 100 只 × 125 天上 train/test
同号、超额 +0.169% > 做T成本 0.12%。

方向（顺势，非高抛低吸）：
  ≥MIN_AGREE 个因子看跌(-1，价格强势/超买) → bias="strong"（顺势持有/加仓）
  ≥MIN_AGREE 个因子看涨(+1，价格弱势/超卖) → bias="weak"（顺势减仓）

约束：所有输出为**参考**、非交易指令；A股 T+1，当日买不可当日卖。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

# ── 参数（demo 标定最优配置：门槛 ≥3 + 宽阈值）──
MIN_AGREE = 3        # 一致性门槛：≥3 个因子同向才出信号
Z_TH = 1.0           # VWAP 偏离 z 阈值
POS_LO = 0.20        # 日内位置下沿（贴近低点）
POS_HI = 0.80        # 日内位置上沿（贴近高点）
VOL_SHRINK = 0.8     # 缩量阈值：近 5min 均量 < 前 10min 均量 × 该系数
VOL_WIN = 5
VOL_LOOKBACK = 15
MIN_BARS = 60        # 少于此根不判
HI_EARLY = 0.5       # 风格：高点出现位置阈值
LO_EARLY = 0.5       # 风格：低点出现位置阈值
PULLBACK = 1.0       # 冲高回落：自高点回撤%
REBOUND = 1.0        # 探底回升：自低点回升%

_FACTOR_LABELS = {"vwap": "均价偏离", "pos": "日内位置", "vol": "量价", "style": "分时形态"}


def _style_dir(pr: list[float]) -> int:
    """分时形态因子：探底回升→+1，冲高回落→-1，其余 0（只用当日数据，无需前收）"""
    n = len(pr)
    hi, lo = max(pr), min(pr)
    if hi <= 0 or lo <= 0:
        return 0
    hi_frac = pr.index(hi) / n
    lo_frac = pr.index(lo) / n
    close = pr[-1]
    drawdown = (hi - close) / hi * 100
    rebound = (close - lo) / lo * 100
    if hi_frac <= HI_EARLY and drawdown >= PULLBACK:
        return -1
    if lo_frac <= LO_EARLY and rebound >= REBOUND:
        return 1
    return 0


def compute_factors(intra: Optional[dict]) -> dict[str, int]:
    """4 因子方向（每个 ∈ {-1, 0, +1}）。数据不足返回 {}。

    +1 = 看涨（弱势/超卖方向）；-1 = 看跌（强势/超买方向）；0 = 中性。
    纯函数：只吃传入的分钟序列，无外部依赖、无前视。
    """
    if not intra:
        return {}
    pr = [float(x) for x in (intra.get("prices") or []) if x is not None]
    n = len(pr)
    if n < MIN_BARS:
        return {}
    avg = [float(x) for x in (intra.get("avg_prices") or []) if x is not None]
    amt = [float(x) for x in (intra.get("amounts") or []) if x is not None]
    close = pr[-1]
    arr = np.asarray(pr, dtype=float)
    f: dict[str, int] = {}

    # F1 VWAP 偏离
    vwap = avg[-1] if avg and avg[-1] > 0 else None
    if vwap:
        sd = float(arr.std()) or 1e-9
        z = (close - vwap) / sd
        f["vwap"] = 1 if z <= -Z_TH else (-1 if z >= Z_TH else 0)
    else:
        f["vwap"] = 0

    # F2 日内位置
    hi, lo = float(arr.max()), float(arr.min())
    if hi > lo:
        pos = (close - lo) / (hi - lo)
        f["pos"] = 1 if pos <= POS_LO else (-1 if pos >= POS_HI else 0)
    else:
        f["pos"] = 0

    # F3 量价（近 5min 缩量 + 方向）
    f["vol"] = 0
    if len(amt) >= VOL_LOOKBACK:
        recent = float(np.mean(amt[-VOL_WIN:]))
        prev = float(np.mean(amt[-VOL_LOOKBACK:-VOL_WIN]))
        if prev > 0 and recent < prev * VOL_SHRINK:
            chg = close - pr[-VOL_WIN - 1]
            f["vol"] = -1 if chg > 0 else (1 if chg < 0 else 0)

    # F4 分时形态
    f["style"] = _style_dir(pr)
    return f


def tactical_signal(intra: Optional[dict]) -> dict[str, Any]:
    """聚合因子 → 顺势倾向。

    Returns:
        {"bias": "strong"|"weak"|"neutral", "agree": int, "factors": {...},
         "long": int, "short": int, "basis": str}
    """
    f = compute_factors(intra)
    if not f:
        return {"bias": "neutral", "agree": 0, "factors": {}, "long": 0, "short": 0,
                "basis": "数据不足或缺失"}
    longs = sum(1 for v in f.values() if v > 0)
    shorts = sum(1 for v in f.values() if v < 0)
    if shorts >= MIN_AGREE and longs == 0:
        bias, agree = "strong", shorts
    elif longs >= MIN_AGREE and shorts == 0:
        bias, agree = "weak", longs
    else:
        bias, agree = "neutral", max(longs, shorts)
    hits = [f"{_FACTOR_LABELS[k]}{'看跌' if v < 0 else '看涨'}"
            for k, v in f.items() if v != 0]
    basis = ("、".join(hits) + f"（{agree}/4 一致）") if hits else "无因子触发"
    return {"bias": bias, "agree": agree, "factors": f,
            "long": longs, "short": shorts, "basis": basis}


def _fetch_intraday(code: str, source=None) -> Optional[dict]:
    """薄取数包装：经数据源门面取单只完整分时，继承 TDX 兜底。"""
    if source is None:
        from client.services.data_source import DataSourceManager
        source = DataSourceManager().get_active()
    return source.get_intraday(code, use_db_cache=False)


def _position_for(source, code: str) -> Optional[dict]:
    try:
        summary = source.get_portfolio_summary()
        return next((p for p in ((summary or {}).get("positions") or [])
                     if p.get("stock_code") == code), None)
    except Exception:
        return None


def get_tactical_advice(code: str, *, verify_agent_inputs: bool = False) -> dict[str, Any]:
    """返回分时风格、画像、质地、联动、regime 与只读做T建议。"""
    code = (code or "").strip()
    if not code:
        return {"error": "code 必填"}
    from client.services.data_source import DataSourceManager
    from client.services.intraday_tactics_advanced import (
        assess_linkage, assess_texture, build_advice, classify_regime,
        load_profile, recognize_style, screen_target,
    )

    source = DataSourceManager().get_active()
    try:
        intra = _fetch_intraday(code, source)
    except Exception as e:  # noqa: BLE001 — 取数失败降级，不抛
        logger.info("取分时失败 [%s]: %s", code, e)
        return {"code": code, "bias": "neutral", "error": "取分时失败"}
    if not intra:
        return {"code": code, "bias": "neutral", "error": "无分时数据"}

    daily = None
    index_intra = None
    try:
        daily = source.get_kline(code, period="1d", count=80)
    except Exception as e:
        logger.info("取日K失败 [%s]: %s", code, e)
    try:
        index_intra = source.get_intraday("000300.SH", use_db_cache=True)
    except Exception as e:
        logger.debug("取指数分时失败: %s", e)

    if verify_agent_inputs:
        from client.tools import manager
        from client.tools.query_freshness import qualify
        for label, tool, data in (("个股分时", "get_intraday_data", intra), ("指数分时", "get_intraday_data", index_intra),
                                  ("日线", "daily_bars", daily)):
            state = qualify(tool, {}, {"data": data or {}})["freshness"]
            if state["status"] not in {"fresh", "session_snapshot"}:
                return {"error": f"{label}时效未通过。{state['next_action']}", "freshness": state,
                        "reason_code": f"tool_data_{state['status']}"}
        snapshot = manager.call_for_agent("get_portfolio", scope="positions")
        if snapshot.get("error"):
            return snapshot
        position = next((p for p in snapshot["data"]["positions"] if p.get("stock_code") == code), None)
    else:
        position = _position_for(source, code)
    sig = tactical_signal(intra)
    style = recognize_style(intra, daily)
    texture = assess_texture(intra)
    linkage = assess_linkage(intra, index_intra)
    target = screen_target(daily)
    regime = classify_regime(daily, state_key=code)
    profile = load_profile(code)
    advice = build_advice(
        sig, style, texture, linkage, regime, target,
        position=position, profile=profile,
    )
    prices = intra.get("prices") or []
    from client.services.market_quote_time import minute_as_of
    last = minute_as_of(intra)
    sig.update({
        "code": code,
        "as_of": last.isoformat() if last else None,
        "last_price": round(float(prices[-1]), 3) if prices else None,
        "style": style,
        "texture": texture,
        "linkage": linkage,
        "target": target,
        "regime": regime,
        "profile": profile or {"stock_code": code, "profile_text": "尚未生成历史画像"},
        "advice": advice,
        "disclaimer": "仅供盘中参考，不构成买卖指令（A股 T+1；预期优势仅约 0.17%，成本约 0.12%）",
    })
    return sig


def _fmt_time(times: list, idx: int) -> str:
    """HHMM（或字符串）→ HH:mm；越界返回空串"""
    if idx < 0 or idx >= len(times):
        return ""
    s = str(times[idx]).zfill(4)
    return f"{s[:2]}:{s[2:]}"


def compute_intraday_markers(intra: Optional[dict]) -> list[dict[str, Any]]:
    """逐分钟 walk-forward 重算 → 顺势方向每次翻转的信号点（无前视）。

    对第 k 分钟只用 prices[:k]（复用 tactical_signal 纯函数），故不引入未来信息。
    方向变化（中性↔偏强/偏弱、偏强↔偏弱）且新方向 ∈ {strong, weak} 时记点；
    返回 [{time:"HH:mm", price, signal:"buy"|"sell", bias, reason}]。
    数据不足返回 []。
    """
    if not intra:
        return []
    pr = [float(x) for x in (intra.get("prices") or []) if x is not None]
    n = len(pr)
    if n < MIN_BARS:
        return []
    times = intra.get("times") or []
    avg = intra.get("avg_prices") or []
    amt = intra.get("amounts") or []
    out: list[dict[str, Any]] = []
    prev = "neutral"
    for k in range(MIN_BARS, n + 1):
        sig = tactical_signal({"prices": pr[:k], "avg_prices": avg[:k], "amounts": amt[:k]})
        b = sig["bias"]
        if b != prev and b in ("strong", "weak"):
            out.append({
                "time": _fmt_time(times, k - 1),
                "price": round(pr[k - 1], 3),
                "signal": "buy" if b == "strong" else "sell",
                "bias": b,
                "reason": ("顺势偏强" if b == "strong" else "顺势偏弱") + f"：{sig['basis']}",
            })
        prev = b
    return out


def get_tactical_markers(code: str) -> dict[str, Any]:
    """对外入口：当日分时逐分钟顺势买卖点标记（参考，非交易指令）"""
    code = (code or "").strip()
    if not code:
        return {"error": "code 必填"}
    try:
        intra = _fetch_intraday(code)
    except Exception as e:  # noqa: BLE001 — 取数失败降级，不抛
        logger.info("取分时失败 [%s]: %s", code, e)
        return {"code": code, "markers": [], "error": "取分时失败"}
    if not intra:
        return {"code": code, "markers": [], "error": "无分时数据"}
    prices = intra.get("prices") or []
    return {
        "code": code,
        "markers": compute_intraday_markers(intra),
        "last_price": round(float(prices[-1]), 3) if prices else None,
        "disclaimer": "仅供盘中参考，不构成买卖指令（顺势口径；A股 T+1）",
    }


# ── 盘中实时循环 + 推送（spec 63 §11）──────────────────────

_fired_today: set[str] = set()
_fired_day: str = ""
_alert_table_ready = False

_ALERT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS intraday_tactics_alert (
    alert_id VARCHAR(64) PRIMARY KEY,
    trade_date DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    bias VARCHAR(10),
    agree INT,
    basis VARCHAR(255),
    last_price DECIMAL(12,3),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_tactics (trade_date, stock_code, bias)
) COMMENT='持仓分时多因子顺势信号告警'
"""


def _roll_day(now: datetime) -> None:
    """跨自然日重置当日去重集合"""
    global _fired_day, _fired_today
    today = now.strftime("%Y%m%d")
    if today != _fired_day:
        _fired_day = today
        _fired_today = set()


def _ensure_table() -> None:
    global _alert_table_ready
    if _alert_table_ready:
        return
    try:
        from client.services.db_pool import get_connection
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(_ALERT_TABLE_SQL)
            conn.commit()
        finally:
            conn.close()
        _alert_table_ready = True
    except Exception as e:
        logger.warning("确保 intraday_tactics_alert 表失败: %s", e)


def _persist(alert: dict) -> None:
    if not _alert_table_ready:
        _ensure_table()
    try:
        from client.services.db_pool import get_connection
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO intraday_tactics_alert "
                    "(alert_id, trade_date, stock_code, stock_name, bias, agree, basis, last_price) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                    "last_price=VALUES(last_price), basis=VALUES(basis), agree=VALUES(agree)",
                    (alert["alert_id"], datetime.now().date(), alert["stock_code"],
                     alert.get("stock_name", ""), alert["bias"], alert["agree"],
                     alert["basis"], alert["last_price"]))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning("分时战术落库失败: %s", e)


def _push(alert: dict) -> None:
    try:
        from client.services.market_ws import broadcast
        broadcast({"topic": "tactics_alert", "type": "alert", "data": alert})
    except Exception as e:
        logger.debug("战术 WS 广播失败: %s", e)
    try:
        from client.services.alert_router import AlertLevel, alert as _alert
        side = "顺势强势（持有/加仓）" if alert["bias"] == "strong" else "顺势弱势（减仓）"
        content = (
            f"**股票**：{alert.get('stock_name', '')}（{alert['stock_code']}）\n"
            f"**倾向**：{side}\n"
            f"**依据**：{alert['basis']}\n"
            f"**参考**：非交易指令（spec 63，样本期 edge 约 +0.17%）"
        )
        _alert(AlertLevel.WARN, "分时战术信号", content,
               source="intraday_tactics", key=f"tactics:{alert['alert_id']}")
    except Exception as e:
        logger.debug("战术告警失败: %s", e)


def check_holdings_tactics(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """盘中循环：扫持仓股 → 顺势信号 → 当日去重 → 落库 + 推送。返回本轮触发的告警。"""
    from client.services.plan_monitor import trading_segment
    from client.services.report_dates import BEIJING
    from client.services.trading_calendar import get_calendar

    now = datetime.now(BEIJING) if now is None else (
        now.astimezone(BEIJING) if now.tzinfo else now.replace(tzinfo=BEIJING)
    )
    if trading_segment(now) is None:
        return []
    calendar = get_calendar()
    if calendar.is_degraded(now.date()) or not calendar.is_trading_day(now.date()):
        return []
    _roll_day(now)
    try:
        from client.services.data_source import DataSourceManager
        source = DataSourceManager().get_active()
        summary = source.get_portfolio_summary()
        positions = (summary or {}).get("positions") or []
    except Exception as e:
        logger.info("取持仓失败: %s", e)
        return []
    names = {p.get("stock_code"): p.get("stock_name", "")
             for p in positions if p.get("stock_code")}
    pos_map = {p.get("stock_code"): p for p in positions if p.get("stock_code")}
    codes = [c for c in names if c]
    if not codes:
        return []
    try:
        data = source.get_intraday_batch(codes, use_db_cache=False) or {}
    except Exception as e:
        logger.info("取分时失败: %s", e)
        return []
    daily_map: dict[str, dict] = {}
    try:
        daily_map = source.get_batch_kline(codes, period="1d", count=80) or {}
    except Exception as e:
        logger.info("取日K失败: %s", e)
    index_intra = None
    try:
        index_intra = source.get_intraday("000300.SH", use_db_cache=True)
    except Exception as e:
        logger.debug("取指数分时失败: %s", e)

    from client.services.intraday_tactics_advanced import (
        assess_linkage, assess_texture, build_advice, classify_regime,
        load_profile, recognize_style, screen_target,
    )

    out: list[dict] = []
    for code in codes:
        intra = data.get(code)
        if not intra:
            continue
        sig = tactical_signal(intra)
        if sig["bias"] not in ("strong", "weak"):
            continue
        daily = daily_map.get(code)
        style = recognize_style(intra, daily)
        texture = assess_texture(intra)
        linkage = assess_linkage(intra, index_intra)
        target = screen_target(daily)
        regime = classify_regime(daily, state_key=code)
        profile = load_profile(code)
        advice = build_advice(
            sig, style, texture, linkage, regime, target,
            position=pos_map.get(code), profile=profile,
        )
        if advice.get("action") == "hold":
            continue
        key = f"{_fired_day}:{code}:{sig['bias']}"
        if key in _fired_today:
            continue
        _fired_today.add(key)
        prices = intra.get("prices") or []
        alert = {
            "alert_id": key,
            "stock_code": code,
            "stock_name": names.get(code, ""),
            "bias": sig["bias"],
            "agree": sig["agree"],
            "basis": f"{sig['basis']}；{advice['reason']}",
            "last_price": round(float(prices[-1]), 3) if prices else None,
            "style": style,
            "texture": texture,
            "linkage": linkage,
            "target": target,
            "regime": regime,
            "advice": advice,
        }
        _persist(alert)
        _push(alert)
        out.append(alert)
    return out
