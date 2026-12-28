"""策略条件清单实时展示服务（spec 68）

把指标类策略的判定逻辑**拆解成一条条可检查的条件**，用当前 K 线（日K 历史 +
实时最新价拼「当前 bar」）独立重算指标后求值，供模拟盘页展示"策略为什么现在
不触发 / 离触发差哪条"。

设计约束（探索确认）：
- 不动现有策略实现；`BacktraderEngine` 跑完丢弃 cerebro、`latest_signal` 不含
  子条件当前值 → 此处按 `indicators.py` 纯函数**独立重算**指标（口径对齐
  `bt.indicators.*`）。
- 条件为**人工声明的摘要**，用 `_CONDITIONS` 集中维护；`tests/test_strategy_conditions.py`
  校验声明完整性。
- 实时性：日K策略用历史日K + 实时最新价拼当前 bar；分时策略用 1m（含最新）。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Optional

import numpy as np

from client.domain.strategies import indicators
from client.services.market_quote_time import BEIJING, live_qmt_price, trading_segment
from client.services.plan_conditions import positive_decimal

logger = logging.getLogger(__name__)


def _arr(kl: dict, key: str) -> np.ndarray:
    return np.asarray(kl[key], dtype=float)


def _bias(kl: dict, p: dict) -> np.ndarray:
    """乖离率 =(收盘 − MA)/MA × 100"""
    close = _arr(kl, "close")
    ma = indicators.sma(close, int(p.get("bias_period", 20)))
    with np.errstate(invalid="ignore", divide="ignore"):
        return (close - ma) / ma * 100.0


def _rolling_max(arr: np.ndarray, period: int) -> np.ndarray:
    import pandas as pd
    return pd.Series(arr).rolling(period, min_periods=period).max().to_numpy()


def _rolling_min(arr: np.ndarray, period: int) -> np.ndarray:
    import pandas as pd
    return pd.Series(arr).rolling(period, min_periods=period).min().to_numpy()


def _macd(kl: dict, p: dict, which: int) -> np.ndarray:
    return indicators.macd(
        _arr(kl, "close"), int(p.get("macd_fast", 12)),
        int(p.get("macd_slow", 26)), int(p.get("macd_signal", 9)))[which]


def _boll(kl: dict, p: dict, which: int) -> np.ndarray:
    return indicators.bollinger(
        _arr(kl, "close"), int(p.get("boll_period", 20)),
        float(p.get("devfactor", 2.0)))[which]


def _kelt(kl: dict, p: dict, which: int) -> np.ndarray:
    return indicators.keltner(
        _arr(kl, "high"), _arr(kl, "low"), _arr(kl, "close"),
        int(p.get("kc_period", 20)), float(p.get("kc_multiplier", 1.5)))[which]


# ── 指标注册表：名 → (kline, params) -> np.ndarray ──
_INDICATORS: dict[str, Callable[[dict, dict], np.ndarray]] = {
    "close": lambda kl, p: _arr(kl, "close"),
    "high": lambda kl, p: _arr(kl, "high"),
    "low": lambda kl, p: _arr(kl, "low"),
    "ma_fast": lambda kl, p: indicators.sma(_arr(kl, "close"), int(p.get("fast", 10))),
    "ma_slow": lambda kl, p: indicators.sma(_arr(kl, "close"), int(p.get("slow", 30))),
    "macd_dif": lambda kl, p: _macd(kl, p, 0),
    "macd_dea": lambda kl, p: _macd(kl, p, 1),
    "rsi": lambda kl, p: indicators.rsi(_arr(kl, "close"), int(p.get("rsi_period", 14))),
    "boll_mid": lambda kl, p: _boll(kl, p, 0),
    "boll_upper": lambda kl, p: _boll(kl, p, 1),
    "boll_lower": lambda kl, p: _boll(kl, p, 2),
    "bias": _bias,
    "roc": lambda kl, p: indicators.roc(_arr(kl, "close"), int(p.get("momentum_period", 20))),
    "kdj_k": lambda kl, p: indicators.kdj(
        _arr(kl, "high"), _arr(kl, "low"), _arr(kl, "close"),
        int(p.get("kdj_period", 9)), int(p.get("kdj_d", 3)))[0],
    "kdj_d": lambda kl, p: indicators.kdj(
        _arr(kl, "high"), _arr(kl, "low"), _arr(kl, "close"),
        int(p.get("kdj_period", 9)), int(p.get("kdj_d", 3)))[1],
    "cci": lambda kl, p: indicators.cci(
        _arr(kl, "high"), _arr(kl, "low"), _arr(kl, "close"), int(p.get("cci_period", 14))),
    "wr": lambda kl, p: indicators.williams_r(
        _arr(kl, "high"), _arr(kl, "low"), _arr(kl, "close"), int(p.get("wr_period", 14))),
    "dc_upper": lambda kl, p: _rolling_max(_arr(kl, "high"), int(p.get("entry_period", 20))),
    "dc_lower": lambda kl, p: _rolling_min(_arr(kl, "low"), int(p.get("exit_period", 10))),
    "kc_upper": lambda kl, p: _kelt(kl, p, 1),
    "kc_lower": lambda kl, p: _kelt(kl, p, 2),
}


# ── 条件清单声明（11 个指标类策略）──
# 每条：{label, side(buy/sell), type(cross_above/cross_below/gt/lt), a(指标名),
#        b(指标名 | 常量) 或 b_param(引用策略参数)}
# 同 side 的全部条件都满足 → 该方向信号成立（AND）。
_CONDITIONS: dict[str, list[dict]] = {
    "macd-cross": [
        {"label": "DIF 上穿 DEA（金叉）", "side": "buy", "type": "cross_above",
         "a": "macd_dif", "b": "macd_dea"},
        {"label": "DIF 下穿 DEA（死叉）", "side": "sell", "type": "cross_below",
         "a": "macd_dif", "b": "macd_dea"},
    ],
    "ma-crossover": [
        {"label": "快线上穿慢线（金叉）", "side": "buy", "type": "cross_above",
         "a": "ma_fast", "b": "ma_slow"},
        {"label": "快线下穿慢线（死叉）", "side": "sell", "type": "cross_below",
         "a": "ma_fast", "b": "ma_slow"},
    ],
    "rsi-14": [
        {"label": "RSI 下穿超卖线", "side": "buy", "type": "cross_below",
         "a": "rsi", "b_param": "oversold"},
        {"label": "RSI 上穿超买线", "side": "sell", "type": "cross_above",
         "a": "rsi", "b_param": "overbought"},
    ],
    "boll-band": [
        {"label": "收盘下穿布林下轨", "side": "buy", "type": "cross_below",
         "a": "close", "b": "boll_lower"},
        {"label": "收盘上穿布林上轨", "side": "sell", "type": "cross_above",
         "a": "close", "b": "boll_upper"},
    ],
    "bias": [
        {"label": "乖离率下穿超跌阈值", "side": "buy", "type": "cross_below",
         "a": "bias", "b_param": "buy_threshold"},
        {"label": "乖离率上穿超涨阈值", "side": "sell", "type": "cross_above",
         "a": "bias", "b_param": "sell_threshold"},
    ],
    "momentum": [
        {"label": "ROC 上穿买入阈值", "side": "buy", "type": "cross_above",
         "a": "roc", "b_param": "buy_threshold"},
        {"label": "ROC 下穿卖出阈值", "side": "sell", "type": "cross_below",
         "a": "roc", "b_param": "neg_sell_threshold"},
    ],
    "kdj": [
        {"label": "K 上穿 D", "side": "buy", "type": "cross_above",
         "a": "kdj_k", "b": "kdj_d"},
        {"label": "D 处于超卖区", "side": "buy", "type": "lt",
         "a": "kdj_d", "b_param": "oversold"},
        {"label": "K 下穿 D", "side": "sell", "type": "cross_below",
         "a": "kdj_k", "b": "kdj_d"},
        {"label": "D 处于超买区", "side": "sell", "type": "gt",
         "a": "kdj_d", "b_param": "overbought"},
    ],
    "cci": [
        {"label": "CCI 上穿 +100", "side": "buy", "type": "cross_above",
         "a": "cci", "b_param": "overbought"},
        {"label": "CCI 下穿 −100", "side": "sell", "type": "cross_below",
         "a": "cci", "b_param": "oversold"},
    ],
    "williams-r": [
        {"label": "%R 上穿超卖线", "side": "buy", "type": "cross_above",
         "a": "wr", "b_param": "oversold"},
        {"label": "%R 下穿超买线", "side": "sell", "type": "cross_below",
         "a": "wr", "b_param": "overbought"},
    ],
    "donchian-channel": [
        {"label": "收盘上穿唐奇安上轨", "side": "buy", "type": "cross_above",
         "a": "close", "b": "dc_upper"},
        {"label": "收盘跌破唐奇安下轨", "side": "sell", "type": "cross_below",
         "a": "close", "b": "dc_lower"},
    ],
    "keltner-channel": [
        {"label": "收盘上穿肯特纳上轨", "side": "buy", "type": "cross_above",
         "a": "close", "b": "kc_upper"},
        {"label": "收盘下穿肯特纳下轨", "side": "sell", "type": "cross_below",
         "a": "close", "b": "kc_lower"},
    ],
}

# momentum 的卖出阈值由策略参数 sell_threshold 取负（roc 下穿 −sell_threshold）
_NEG_PARAM_KEYS = {"neg_sell_threshold": ("sell_threshold", -1.0)}

_TYPE_SYM = {"cross_above": "上穿", "cross_below": "下穿", "gt": ">", "lt": "<"}


def _fmt(v: float) -> str:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "—"
    return f"{v:.4g}"


def _resolve_b(cond: dict, values: dict, params: dict) -> np.ndarray | float:
    """取条件右值，缺失阈值不能变成零。"""
    if "b_param" in cond:
        name = cond["b_param"]
        key, mult = _NEG_PARAM_KEYS.get(name, (name, 1.0))
        if params.get(key) is None or isinstance(params[key], bool):
            raise ValueError(f"缺少有效的策略参数 {key}")
        return float(params[key]) * mult
    b = cond.get("b")
    if isinstance(b, str):
        return values[b]
    if b is None or isinstance(b, bool):
        raise ValueError("缺少有效的策略条件阈值")
    return float(b)


def _eval_condition(cond: dict, values: dict, params: dict) -> dict:
    """比较最近一根或最近两根，缺失、非有限值统一标记为数据不足。"""
    a = values[cond["a"]]
    b = _resolve_b(cond, values, params)
    sym = _TYPE_SYM.get(cond["type"], "?")
    base = {"label": cond["label"], "side": cond["side"]}
    missing = {**base, "satisfied": False, "detail": f"{cond['a']}（数据不足）"}
    cross = cond["type"] in ("cross_above", "cross_below")
    if len(a) < (2 if cross else 1) or (isinstance(b, np.ndarray) and len(b) != len(a)):
        return missing
    a1 = float(a[-1])
    b1 = float(b[-1]) if isinstance(b, np.ndarray) else b
    if not np.isfinite(a1) or not np.isfinite(b1):
        return missing
    if cross:
        a0 = float(a[-2])
        b0 = float(b[-2]) if isinstance(b, np.ndarray) else b
        if not np.isfinite(a0) or not np.isfinite(b0):
            return missing
        if cond["type"] == "cross_above":
            ok = a0 <= b0 and a1 > b1
        else:
            ok = a0 >= b0 and a1 < b1
    elif cond["type"] == "gt":
        ok = a1 > b1
    else:  # lt
        ok = a1 < b1
    return {**base, "satisfied": bool(ok), "detail": f"{cond['a']}={_fmt(a1)} {sym} {_fmt(b1)}"}


# ── 数据获取（可注入测试）──

def _load_kline(code: str, period: str, count: int) -> Optional[dict]:
    """取 K 线：优先行情源（复用 signal_runner 的进程级 TTL 缓存）；

    行情不可用或取空时，**日K 回落本地 MySQL `trade_stock_daily`**（QMT 兜底精神，
    spec 09-03）；分时(1m) 无本地兜底，仍依赖行情。
    """
    kl = None
    try:
        from client.services.signal_runner import _get_cached_kline
        from client.services.data_source import DataSourceManager
        market = DataSourceManager().get_active()
        kl = _get_cached_kline(market, code, period, count)
    except Exception as e:  # noqa: BLE001 — 行情异常 → 回落本地
        logger.warning("行情取 K 线失败 %s: %s", code, e)
    if kl and kl.get("close"):
        return kl
    if period == "1d":
        return _load_kline_from_db(code, count)
    return kl


def _load_kline_from_db(code: str, count: int) -> Optional[dict]:
    """从本地 MySQL `trade_stock_daily` 读日K（行情不可用时的回落）"""
    try:
        from client.services.feature_extractor import _load_kline as _fe_load
        df = _fe_load(code, None, count)
    except Exception as e:  # noqa: BLE001 — 本地也无数据 → None
        logger.warning("本地日K读取失败 %s: %s", code, e)
        return None
    if df is None or len(df) < 2:
        return None
    return {
        "dates": [str(d)[:10].replace("-", "") for d in df["trade_date"]],
        "open": [float(x) for x in df["open"]],
        "high": [float(x) for x in df["high"]],
        "low": [float(x) for x in df["low"]],
        "close": [float(x) for x in df["close"]],
        "volume": [float(x) for x in df["volume"]],
    }


def _daily_observation(code: str, quote: dict, now: datetime) -> Optional[dict]:
    """从同一笔时效合格的 QMT 日内快照提取真实开高低收和以手计的成交量。"""
    live = live_qmt_price(code, quote, now)
    if not live:
        return None
    stamp, close = live
    opening, high, low = (positive_decimal(quote.get(k)) for k in ("open", "high", "low"))
    hands = positive_decimal(quote.get("observed_volume_hands"))
    if hands is None:
        shares = positive_decimal(quote.get("observed_volume_shares"))
        if shares is None:
            return None
        hands = shares / 100
    if (opening is None or high is None or low is None or high < max(opening, close)
            or low > min(opening, close) or not np.isfinite(float(high)) or not np.isfinite(float(hands))):
        return None
    bar = {"as_of": stamp.strftime("%Y%m%d%H%M%S"), "open": float(opening), "high": float(high),
           "low": float(low), "close": float(close), "volume": float(hands)}
    amount = positive_decimal(quote.get("observed_amount"))
    if amount is not None:
        bar["amount"] = float(amount)
    return bar


def _daily_observations(codes: list[str]) -> dict[str, dict]:
    """仅在核验过的交易日盘中批量读一次报价，其他时点展示历史行情及其时间。"""
    from client.services.data_source import DataSourceManager
    from client.services.trading_calendar import get_calendar

    now = datetime.now(BEIJING)
    if not codes or trading_segment(now) is None:
        return {}
    try:
        get_calendar().verified_days().through(now.date())
        quotes = DataSourceManager().get_active().get_realtime_quotes(codes)
    except Exception:
        logger.exception("策略条件的日内行情无法核验")
        return {}
    checked_at = datetime.now(BEIJING)
    return {code: bar for code in codes if isinstance((quote := quotes.get(code)), dict)
            and (bar := _daily_observation(code, quote, checked_at)) is not None}


def _realtime_price(code: str) -> Optional[dict]:
    """单只策略查询也按批量列表相同口径读取。"""
    return _daily_observations([code]).get(code)


def _inject_realtime(kl: dict, observation: dict) -> dict:
    """在独立副本更新当日日线，不能修改 SignalRunner 共用的缓存或按最新价填充其他字段。"""
    trade_date = observation["as_of"][:8]
    dates = kl["dates"]
    if not dates or str(dates[-1]) > trade_date:
        raise ValueError("历史日线日期与实时行情不符")
    append = str(dates[-1]) != trade_date
    sample = dict(kl)
    for field in ("dates", "open", "high", "low", "close", "volume", "amount"):
        if field == "amount" and field not in kl:
            continue
        if len(kl.get(field) or []) != len(dates) or (field != "dates" and field not in observation):
            raise ValueError(f"预览日线缺少完整的 {field} 数据")
        value = trade_date if field == "dates" else observation[field]
        sample[field] = list(kl[field]) if append else list(kl[field][:-1])
        sample[field].append(value)
    return sample


def _oa(kl: dict, key: str) -> np.ndarray:
    """kline 字段 → float ndarray（缺失返回空数组）"""
    raw = kl.get(key)
    return np.asarray(raw if raw is not None else [], dtype=float)


def _c(label: str, side: str, satisfied: bool, detail: str) -> dict:
    """构造一条条件结果"""
    return {"label": label, "side": side, "satisfied": bool(satisfied),
            "detail": str(detail)}


def _summarize(out: list[dict]) -> tuple[bool, bool]:
    """同 side 全部满足 → 该方向 ready"""
    buy_ok = sell_ok = True
    has_buy = has_sell = False
    for c in out:
        if c["side"] == "buy":
            has_buy = True
            buy_ok = buy_ok and c["satisfied"]
        elif c["side"] == "sell":
            has_sell = True
            sell_ok = sell_ok and c["satisfied"]
    return bool(has_buy and buy_ok), bool(has_sell and sell_ok)


def _eval_declarative(key: str, kl: dict, merged: dict) -> list[dict]:
    """声明式策略（指标类）：算所需指标后逐条求值"""
    conds = _CONDITIONS[key]
    values: dict[str, np.ndarray] = {
        "close": _oa(kl, "close"), "high": _oa(kl, "high"), "low": _oa(kl, "low")}
    if key == "donchian-channel":
        # 与策略完全相同，两根收盘都与上一根的通道值比较，当前高低价不进通道。
        if len(values["close"]) < max(2, int(merged.get("min_bars", 25))):
            return [_c("数据不足", "other", False, "唐奇安通道预热行情不足")]
        return [_eval_condition({**c, "b": float(_INDICATORS[c["b"]](kl, merged)[-2])}, values, merged)
                for c in conds]
    needed: set[str] = set()
    for c in conds:
        needed.add(c["a"])
        if isinstance(c.get("b"), str):
            needed.add(c["b"])
    for name in needed:
        if name in ("close", "high", "low"):
            continue
        values[name] = _INDICATORS[name](kl, merged)
    return [_eval_condition(c, values, merged) for c in conds]


def evaluate(strategy_key: str, stock_code: str, params: Optional[dict] = None, *,
             observations: Optional[dict[str, dict]] = None) -> dict[str, Any]:
    """对 (股票 × 策略) 求值条件清单

    分发：`_CONDITIONS`（指标类，声明式）优先，否则 `_EVALUATORS`（形态/分时，函数式）。

    Returns:
        {strategy_key, stock_code, timeframe, conditions:[{label,side,satisfied,detail}],
         buy_ready, sell_ready}；失败时含 error 字段（不抛）
    """
    from client.services.strategy_loader import get_strategy_loader
    meta = get_strategy_loader().get_meta(strategy_key)
    if meta is None or (strategy_key not in _CONDITIONS
                        and strategy_key not in _EVALUATORS):
        return {"strategy_key": strategy_key, "stock_code": stock_code,
                "error": f"无该策略的条件清单: {strategy_key}"}
    period = meta.timeframe
    count = 480 if period == "1m" else 120
    kl = _load_kline(stock_code, period, count)
    if not kl or not kl.get("close"):
        return {"strategy_key": strategy_key, "stock_code": stock_code,
                "error": "K 线数据不可用"}

    merged = dict(meta.default_params or {})
    if params:
        merged.update(params)
    observed = None
    try:
        if period == "1d":
            observed = observations.get(stock_code) if observations is not None else _realtime_price(stock_code)
            if observed:
                kl = _inject_realtime(kl, observed)
        if strategy_key in _CONDITIONS:
            out = _eval_declarative(strategy_key, kl, merged)
        else:
            out = _EVALUATORS[strategy_key](kl, merged)
    except Exception as e:  # noqa: BLE001 — 单策略求值失败标错误而非抛出
        logger.warning("条件求值失败 %s: %s", strategy_key, e)
        return {"strategy_key": strategy_key, "stock_code": stock_code,
                "error": f"条件求值失败: {e}"}
    buy_ready, sell_ready = _summarize(out)
    dates = kl.get("dates") or []
    return {"strategy_key": strategy_key, "stock_code": stock_code, "timeframe": period,
            "as_of": observed["as_of"] if observed else (str(dates[-1]) if dates else None),
            "realtime_preview": observed is not None,
            "conditions": out, "buy_ready": buy_ready, "sell_ready": sell_ready}


def evaluate_items() -> list[dict]:
    """对当前模拟盘挂载项逐 (股票 × 策略) 求值（异常隔离，单条失败不拖垮）"""
    from client.services.sim_engine import get_engine
    routes = get_engine().list_routes()
    daily_codes = list(dict.fromkeys(route["stock_code"] for route in routes
                                    if any(s.get("timeframe") == "1d" for s in route["strategies"])))
    observations = _daily_observations(daily_codes)
    items = []
    for route in routes:
        strategies = []
        for s in route["strategies"]:
            try:
                r = evaluate(s["key"], route["stock_code"], observations=observations)
            except Exception as e:  # noqa: BLE001
                r = {"strategy_key": s["key"], "stock_code": route["stock_code"],
                     "error": str(e)}
            r["name"] = s.get("name", s["key"])
            strategies.append(r)
        items.append({"position_key": route["position_key"],
                      "stock_code": route["stock_code"],
                      "stock_name": route.get("stock_name", ""),
                      "strategies": strategies})
    return items


# ── 形态 / 分时策略求值器（函数式，复用策略模块级纯函数）──
# 粒度：关键阶段条件。签名 (kline, params) -> [{label, side, satisfied, detail}]

def _today_span(kl: dict) -> tuple[int, int]:
    """最近一个交易日的 [start, end] 下标区间（分时策略当日状态用）"""
    dates = [str(d) for d in kl.get("dates") or []]
    if not dates:
        return 0, -1
    last = dates[-1][:8]
    idxs = [i for i, d in enumerate(dates) if d[:8] == last]
    return idxs[0], idxs[-1]


def _ev_macd_divergence(kl: dict, p: dict) -> list[dict]:
    """以策略相同的 DIF、回看窗口和信号间隔核对当前一根日 K。"""
    from client.domain.strategies.macd_divergence import detect_divergence

    close = _arr(kl, "close")
    lookback = int(p["lookback"])
    strength = float(p["min_strength"])
    interval = int(p["debounce_bars"])
    warmup = max(int(p["macd_fast"]), int(p["macd_slow"])) + int(p["macd_signal"]) - 1
    required = max(int(p["min_bars"]), lookback + 1, warmup)
    if len(close) < required:
        return [_c("数据不足", "other", False, f"需至少 {required} 根日 K，当前 {len(close)} 根")]

    dif = _macd(kl, p, 0)
    end = len(close) - 1
    next_allowed = required - 1
    # 只有实际发出的背离信号才启动间隔，底背离和顶背离共用同一计数。
    for index in range(required - 1, end):
        if index >= next_allowed and detect_divergence(
                close, dif, index, lookback=lookback, min_strength=strength)["kind"]:
            next_allowed = index + interval
    current = detect_divergence(close, dif, end, lookback=lookback, min_strength=strength)
    ready = end >= next_allowed
    detail = current["detail"] or f"收盘 {close[end]:.2f}，DIF {dif[end]:.4f}"
    if not ready:
        detail += f"，距信号间隔结束还有 {next_allowed - end} 根"
    return [_c("MACD 底背离且达到信号间隔", "buy", ready and current["kind"] == "bottom", detail),
            _c("MACD 顶背离且达到信号间隔", "sell", ready and current["kind"] == "top", detail)]


def _ev_macd_box(kl: dict, p: dict) -> list[dict]:
    from client.domain.strategies import macd_box as mb
    from client.domain.strategies.indicators import macd
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    vol = _oa(kl, "volume")
    if len(close) < 5:
        return [_c("数据不足", "other", False, "K 线不足")]
    _dif, _dea, hist = macd(close, int(p.get("macd_fast", 12)),
                            int(p.get("macd_slow", 26)), int(p.get("macd_signal", 9)))
    exp = int(p.get("box_expiry", 12))
    ms = float(p.get("min_strength", 0.6))
    mvr = float(p.get("min_volume_ratio", 1.0))
    conds = []
    bot = mb._find_price_box(high, low, hist, check_red=False, expiry=exp,
                             min_strength=ms, vol=vol, min_volume_ratio=0.0)
    conds.append(_c("绿柱品字形箱体形成", "buy", bool(bot.get("found")),
                    f"箱体[{bot['box_low']:.2f}, {bot['box_high']:.2f}]" if bot.get("found") else "未形成"))
    if bot.get("found"):
        bo = mb._check_breakout(close, vol, bot["box_high"], bot["box_low"], lookback=20)
        conds.append(_c("收盘突破箱体上沿", "buy",
                        bool(bo["broken_above"] and bo["above_buffer"]),
                        f"收盘{close[-1]:.2f} / 上沿{bot['box_high']:.2f}"))
        conds.append(_c("放量确认", "buy", bool(bo["volume_confirmed"]),
                        "量能放大" if bo["volume_confirmed"] else "未放量"))
    else:
        conds.append(_c("收盘突破箱体上沿", "buy", False, "无底部箱体"))
        conds.append(_c("放量确认", "buy", False, "无底部箱体"))
    top = mb._find_price_box(high, low, hist, check_red=True, expiry=exp,
                             min_strength=ms, vol=vol, min_volume_ratio=mvr)
    conds.append(_c("红柱品字形箱体形成", "sell", bool(top.get("found")),
                    f"箱体[{top['box_low']:.2f}, {top['box_high']:.2f}]" if top.get("found") else "未形成"))
    if top.get("found"):
        bo2 = mb._check_breakout(close, vol, top["box_high"], top["box_low"], lookback=20)
        conds.append(_c("收盘跌破箱体下沿", "sell",
                        bool(bo2["broken_below"] and bo2["below_buffer"]),
                        f"收盘{close[-1]:.2f} / 下沿{top['box_low']:.2f}"))
    else:
        conds.append(_c("收盘跌破箱体下沿", "sell", False, "无顶部箱体"))
    return conds


def _ev_macd_box_v2(kl: dict, p: dict) -> list[dict]:
    from client.domain.strategies import macd_box_v2 as m2
    conds = _ev_macd_box(kl, p)
    close, vol = _oa(kl, "close"), _oa(kl, "volume")
    ok = False
    if len(close) >= 1:
        try:
            ok = m2._buy_filter_ok(close, vol, len(close) - 1,
                                   float(p.get("min_vol_trend", 1.2)),
                                   float(p.get("max_pos_60d", 30.0)))
        except Exception:  # noqa: BLE001 — 数据不足等按未达标处理
            ok = False
    conds.append(_c("量能趋势 + 位置分位过滤", "buy", bool(ok),
                    "通过" if ok else "未达标"))
    return conds


def _ev_golden_pit(kl: dict, p: dict) -> list[dict]:
    from client.domain.strategies import golden_pit as gp
    from client.domain.strategies.indicators import sma
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    open_, vol = _oa(kl, "open"), _oa(kl, "volume")
    n = len(close)
    mn = int(p.get("min_bars", 90))
    mp = int(p.get("ma_period", 20))
    d = int(p.get("confirm_days", 2))
    if n < mn or n < 2:
        return [_c("数据不足", "other", False, f"需 ≥{mn} 根")]
    i = n - 1
    ma = sma(close, mp)
    conds = []
    cross_idx = gp._last_cross_up(close, ma)
    crossed = cross_idx is not None and cross_idx + d - 1 == i
    conds.append(_c(f"收盘上穿 MA{mp}", "buy", bool(crossed),
                    f"收盘{close[i]:.2f} / MA{ma[i]:.2f}"))
    stand = bool(crossed and np.all(close[cross_idx:cross_idx + d] >= ma[cross_idx:cross_idx + d]))
    conds.append(_c(f"连续站稳 {d} 天", "buy", stand,
                    f"近 {d} 天收盘 ≥ MA{mp}" if crossed else "尚未上穿"))
    if bool(p.get("use_pattern_filter", True)):
        pat = gp.detect_pattern(
            open_, high, low, close, vol, i,
            pullback_lookback=int(p.get("pullback_lookback", 90)),
            pullback_gain=float(p.get("pullback_gain", 0.15)),
            platform_max_range=float(p.get("platform_max_range", 0.12)),
            platform_min_days=int(p.get("platform_min_days", 10)),
            shadow_ratio=float(p.get("shadow_ratio", 2.0)),
            vol_ratio=float(p.get("vol_ratio", 1.5)),
            shadow_lookback=int(p.get("shadow_lookback", 60)))
        conds.append(_c("黄金坑形态成立（拉升+横盘+放量长上影）", "buy",
                        bool(pat["matched"]), pat.get("reason", "")))
    else:
        conds.append(_c("黄金坑形态成立（已关闭过滤）", "buy", True, "形态过滤关闭"))
    broken = close[i] < ma[i] and close[i - 1] >= ma[i - 1]
    conds.append(_c(f"收盘跌破 MA{mp}", "sell", bool(broken),
                    f"收盘{close[i]:.2f} / MA{ma[i]:.2f}"))
    return conds


def _ev_shadow_lure(kl: dict, p: dict) -> list[dict]:
    from client.domain.strategies import shadow_lure as sl
    from client.domain.strategies.indicators import sma
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    open_, vol = _oa(kl, "open"), _oa(kl, "volume")
    n = len(close)
    mn = int(p.get("min_bars", 120))
    mp = int(p.get("ma_period", 20))
    if n < mn or n < 2:
        return [_c("数据不足", "other", False, f"需 ≥{mn} 根")]
    i = n - 1
    ma = sma(close, mp)
    conds = []
    pre = sl.passed_prefilter(close, vol, i, params=p)
    conds.append(_c("前提过滤（市值/价格/涨停/缩量调整）", "other",
                    bool(pre["passed"]), pre.get("reason") or "通过"))
    if pre["passed"]:
        pat = sl.detect_pattern(open_, high, low, close, vol, i, params=p)
        conds.append(_c("放量长上影 / 回踩·震仓触发", "buy",
                        bool(pat["matched"]), pat.get("reason", "")))
        conds.append(_c(f"站上 MA{mp}", "buy", bool(close[i] >= ma[i]),
                        f"收盘{close[i]:.2f} / MA{ma[i]:.2f}"))
    else:
        conds.append(_c("放量长上影 / 回踩·震仓触发", "buy", False, "前提未过"))
        conds.append(_c(f"站上 MA{mp}", "buy", False, "—"))
    broken = close[i] < ma[i] and close[i - 1] >= ma[i - 1]
    conds.append(_c(f"收盘跌破 MA{mp}", "sell", bool(broken),
                    f"收盘{close[i]:.2f} / MA{ma[i]:.2f}"))
    try:
        shrink = sl.is_shrink_small_yin(open_, close, vol, i, params=p)
    except TypeError:
        shrink = sl.is_shrink_small_yin(open_, close, vol, i)
    conds.append(_c("缩量小阴", "sell", bool(shrink), "缩量阴线为减仓信号"))
    return conds


def _ev_intraday_t(kl: dict, p: dict) -> list[dict]:
    from client.domain.strategies import intraday_t as it
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    vol = _oa(kl, "volume")
    dates = kl.get("dates") or []
    n = len(close)
    if n < 30:
        return [_c("数据不足", "other", False, "需 ≥30 根 1m K 线")]
    amt = close * vol
    result, _, _ = it._core_signal(
        list(close), list(high), list(low), list(vol), list(amt),
        np.asarray([str(d) for d in dates], dtype=str), n - 1, dict(p), None, None)
    sd = result.get("signals_detail") or {}
    dims = sd.get("dimensions") or {}
    conds = []
    for k, label in (("vol_price", "量价维度"), ("macd", "MACD 维度"), ("pattern", "形态维度")):
        dd = dims.get(k) or {}
        v = dd.get("verdict", "neutral")
        conds.append(_c(label, "other", v == "buy", f"{v}｜{dd.get('detail', '')}"))
    conds.append(_c("三重验证投票 ≥2", "buy", int(sd.get("buy_votes", 0)) >= 2,
                    f"买入票 {sd.get('buy_votes', 0)} / 卖出票 {sd.get('sell_votes', 0)}"))
    return conds


def _ev_nine_turn(kl: dict, p: dict) -> list[dict]:
    from client.domain.strategies.indicators import nine_setup
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    cp = int(p.get("compare_period", 4))
    tc = int(p.get("turn_count", 9))
    if len(close) < cp + 2:
        return [_c("数据不足", "other", False, "K 线不足")]
    up, down, _pu, _pd = nine_setup(close, cp, tc, high, low, False)
    u, dn = int(up[-1]), int(down[-1])
    return [
        _c("下跌 Setup 计数", "other", dn >= tc, f"{dn}/{tc}"),
        _c(f"低九（达 {tc}）", "buy", dn >= tc, f"当前 {dn}"),
        _c("上涨 Setup 计数", "other", u >= tc, f"{u}/{tc}"),
        _c(f"高九（达 {tc}）", "sell", u >= tc, f"当前 {u}"),
    ]


def _ev_opening_range(kl: dict, p: dict) -> list[dict]:
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    if len(close) == 0:
        return [_c("数据不足", "other", False, "无数据")]
    s, e = _today_span(kl)
    omn = int(p.get("or_minutes", 30))
    dhigh, dlow = high[s:e + 1], low[s:e + 1]
    bars = len(dhigh)
    formed = bars >= omn
    or_high = float(np.max(dhigh[:omn])) if formed else (float(np.max(dhigh)) if bars else 0.0)
    or_low = float(np.min(dlow[:omn])) if formed else (float(np.min(dlow)) if bars else 0.0)
    conds = [_c(f"开盘 {omn} 分钟区间形成", "other", formed,
                f"区间[{or_low:.2f}, {or_high:.2f}]" if formed else f"当日 {bars} 根")]
    if formed and bars >= 2:
        cur, prev = float(close[-1]), float(close[-2])
        up = prev <= or_high and cur > or_high
        dn = prev >= or_low and cur < or_low
    else:
        up = dn = False
    conds.append(_c("上破区间高点", "buy", up, f"收盘{close[-1]:.2f} / 高点{or_high:.2f}"))
    conds.append(_c("下破区间低点", "sell", dn, f"收盘{close[-1]:.2f} / 低点{or_low:.2f}"))
    return conds


def _ev_dual_thrust(kl: dict, p: dict) -> list[dict]:
    close, high, low = _oa(kl, "close"), _oa(kl, "high"), _oa(kl, "low")
    opens = _oa(kl, "open")
    dates = [str(d) for d in kl.get("dates") or []]
    if len(dates) < max(2, int(p.get("min_bars", 35))) or any(
        len(col) != len(dates) for col in (close, high, low, opens)
    ):
        return [_c("数据不足", "other", False, "缺少完整开高低收或预热行情")]
    last = dates[-1][:8]
    s, _e = _today_span(kl)
    prev_idx = [i for i in range(len(dates)) if dates[i][:8] != last]
    if not prev_idx or s == len(dates) - 1:
        return [_c("前日 Range 建立", "other", False, "需要前日区间及当日至少两根分钟线")]
    pd_ = dates[prev_idx[-1]][:8]
    pidx = [i for i in prev_idx if dates[i][:8] == pd_]
    prange = float(np.max(high[pidx])) - float(np.min(low[pidx]))
    day_open = float(opens[s])
    if not np.isfinite(day_open) or day_open <= 0 or not np.isfinite(prange) or prange <= 0:
        return [_c("前日 Range 建立", "other", False, "前日区间或当日开盘价无效")]
    up = day_open + float(p.get("k1", 0.5)) * prange
    dn = day_open - float(p.get("k2", 0.5)) * prange
    cur, prev = float(close[-1]), float(close[-2])
    return [
        _c("前日 Range 建立", "other", prange > 0, f"Range={prange:.2f}"),
        _c("上破上轨", "buy", prev <= up and cur > up, f"收盘{cur:.2f} / 上轨{up:.2f}"),
        _c("下破下轨", "sell", prev >= dn and cur < dn, f"收盘{cur:.2f} / 下轨{dn:.2f}"),
    ]


def _ev_vwap_breakout(kl: dict, p: dict) -> list[dict]:
    close, vol = _oa(kl, "close"), _oa(kl, "volume")
    if len(close) < 2:
        return [_c("数据不足", "other", False, "无数据")]
    s, e = _today_span(kl)
    c, v = close[s:e + 1], vol[s:e + 1]
    if len(c) < 2:
        return [_c("数据不足", "other", False, "当日 bar 不足")]
    cum_v = np.cumsum(v)
    with np.errstate(invalid="ignore", divide="ignore"):
        vwap = np.where(cum_v > 0, np.cumsum(c * v) / cum_v, c)
    up = bool(c[-2] <= vwap[-2] and c[-1] > vwap[-1])
    dn = bool(c[-2] >= vwap[-2] and c[-1] < vwap[-1])
    return [
        _c("上穿日内 VWAP", "buy", up, f"收盘{c[-1]:.2f} / VWAP{vwap[-1]:.2f}"),
        _c("下穿日内 VWAP", "sell", dn, f"收盘{c[-1]:.2f} / VWAP{vwap[-1]:.2f}"),
    ]


def _ev_vwap_reversion(kl: dict, p: dict) -> list[dict]:
    close, vol = _oa(kl, "close"), _oa(kl, "volume")
    if len(close) < 2:
        return [_c("数据不足", "other", False, "无数据")]
    s, e = _today_span(kl)
    c, v = close[s:e + 1], vol[s:e + 1]
    cum_v = np.cumsum(v)
    with np.errstate(invalid="ignore", divide="ignore"):
        vwap = np.where(cum_v > 0, np.cumsum(c * v) / cum_v, c)
    dev = (c[-1] - vwap[-1]) / vwap[-1] * 100 if vwap[-1] else 0.0
    dp = float(p.get("dev_pct", 1.5))
    return [
        _c(f"价格低于 VWAP 超 {dp}%（超跌）", "buy", bool(dev <= -dp), f"偏离 {dev:.2f}%"),
        _c(f"价格高于 VWAP 超 {dp}%（超涨）", "sell", bool(dev >= dp), f"偏离 {dev:.2f}%"),
    ]


def _ev_intraday_momentum(kl: dict, p: dict) -> list[dict]:
    close = _oa(kl, "close")
    if len(close) < 2:
        return [_c("数据不足", "other", False, "无数据")]
    s, e = _today_span(kl)
    c = close[s:e + 1]
    mp = int(p.get("mom_period", 15))
    th = float(p.get("threshold", 0.3))
    if len(c) <= mp:
        return [_c("数据不足", "other", False, f"当日 bar ≤{mp}")]
    b_now, b_prev = c[-1 - mp], c[-2 - mp]
    if b_now <= 0 or b_prev <= 0:
        return [_c("数据不足", "other", False, "基准价异常")]
    roc_now = (c[-1] - b_now) / b_now * 100
    roc_prev = (c[-2] - b_prev) / b_prev * 100
    return [
        _c(f"近 {mp} 分钟 ROC 上穿 {th}%", "buy", bool(roc_prev <= th and roc_now > th),
           f"ROC={roc_now:.2f}%"),
        _c(f"近 {mp} 分钟 ROC 下穿 -{th}%", "sell", bool(roc_prev >= -th and roc_now < -th),
           f"ROC={roc_now:.2f}%"),
    ]


def _ev_adaptive_ma(kl: dict, p: dict) -> list[dict]:
    """动态自适应双均线（spec 79）：慢线周期自适应重选，金叉买 / 死叉卖"""
    from client.domain.strategies.adaptive_ma_cross import pick_slow_period
    from client.domain.strategies.indicators import sma
    close = _oa(kl, "close")
    n = len(close)
    mn = int(p.get("min_bars", 110))
    if n < mn:
        return [_c("数据不足", "other", False, f"需 ≥{mn} 根")]
    fast = int(p.get("fast", 5))
    lo, hi = int(p.get("resample_min", 10)), int(p.get("resample_max", 100))
    slow_p = pick_slow_period(close, lo, hi, float(p.get("change_threshold", 0.12)),
                              window=min(int(p.get("resample_days", 20)), n))
    fast_ma, slow_ma = sma(close, fast), sma(close, slow_p)
    f_now, f_prev = float(fast_ma[-1]), float(fast_ma[-2])
    s_now, s_prev = float(slow_ma[-1]), float(slow_ma[-2])
    if any(np.isnan(v) for v in (f_now, f_prev, s_now, s_prev)):
        return [_c("数据不足", "other", False, f"MA{slow_p} 预热不足")]
    return [
        _c("自适应慢线周期", "other", slow_p > lo,
           f"当前选中 {slow_p} 日（候选 {lo}~{hi}）"),
        _c(f"快线{fast}上穿慢线{slow_p}（金叉）", "buy",
           bool(f_prev <= s_prev and f_now > s_now),
           f"快线 {f_now:.2f} / 慢线 {s_now:.2f}"),
        _c(f"快线{fast}下穿慢线{slow_p}（死叉）", "sell",
           bool(f_prev >= s_prev and f_now < s_now),
           f"快线 {f_now:.2f} / 慢线 {s_now:.2f}"),
    ]


def _ev_weekday_effect(kl: dict, p: dict) -> list[dict]:
    """周几效应（spec 79）：昨跌 + 今开低 + 明日高概率周几买入；跌破前N日最低卖出"""
    from client.domain.strategies.weekday_effect import _weekday, weekday_probs
    close, low, open_ = _oa(kl, "close"), _oa(kl, "low"), _oa(kl, "open")
    dates = [str(d) for d in (kl.get("dates") or [])]
    n = len(close)
    mn = int(p.get("min_bars", 60))
    hold_n = int(p.get("hold_n", 10))
    if n < mn or n < max(3, hold_n + 1) or len(dates) < n:
        return [_c("数据不足", "other", False, f"需 ≥{max(mn, hold_n + 1)} 根")]
    i = n - 1
    try:
        tmr_wd = (_weekday(dates[i]) + 1) % 7
    except (ValueError, TypeError):
        return [_c("数据不足", "other", False, "日期格式异常")]
    probs = weekday_probs(np.asarray(dates, dtype=str), close,
                          int(p.get("weeks", 8)) * 5)
    p_tmr = float(probs.get(tmr_wd, 0.0))
    is_best = bool(probs) and p_tmr == max(probs.values())
    hold_low = float(np.min(low[n - hold_n - 1:n - 1]))
    prev_close, cur_close = float(close[i - 1]), float(close[i])
    return [
        _c("昨日下跌（昨收低于前日收盘）", "buy",
           bool(prev_close < float(close[i - 2])),
           f"昨收 {prev_close:.2f} / 前日 {float(close[i - 2]):.2f}"),
        _c("今日开盘低于昨收", "buy", bool(float(open_[i]) < prev_close),
           f"今开 {float(open_[i]):.2f} / 昨收 {prev_close:.2f}"),
        _c(f"明日（周{tmr_wd + 1}）为高概率周几", "buy",
           bool(tmr_wd <= 4 and is_best and p_tmr >= float(p.get("min_prob", 0.5))),
           f"历史上涨概率 {p_tmr:.0%}"),
        _c(f"收盘跌破前{hold_n}日最低", "sell", bool(cur_close < hold_low),
           f"收盘 {cur_close:.2f} / 前{hold_n}日最低 {hold_low:.2f}"),
    ]


def _ev_trend_dip(kl: dict, p: dict) -> list[dict]:
    """长线趋势短线回调低吸（spec 79）：长线角度达门槛 + 收盘创短线新低"""
    from client.domain.strategies.indicators import poly_fit_deg
    close, low = _oa(kl, "close"), _oa(kl, "low")
    n = len(close)
    mn = int(p.get("min_bars", 70))
    trend_n, dip_n = int(p.get("trend_n", 60)), int(p.get("dip_n", 10))
    th = float(p.get("angle_threshold", 15.0))
    if n < mn or n < dip_n + 1:
        return [_c("数据不足", "other", False, f"需 ≥{max(mn, dip_n + 1)} 根")]
    deg = poly_fit_deg(close, trend_n)
    if deg is None:
        return [_c("数据不足", "other", False, f"需 ≥{trend_n} 根算长线角度")]
    dip_low = float(np.min(low[n - dip_n - 1:n - 1]))
    cur_close = float(close[n - 1])
    return [
        _c(f"长线（{trend_n}日）角度 ≥ {th}", "buy", bool(deg >= th),
           f"当前角度 {deg:.1f}"),
        _c(f"收盘为近{dip_n}日最低（回调到位）", "buy", bool(cur_close <= dip_low),
           f"收盘 {cur_close:.2f} / 前{dip_n}日最低 {dip_low:.2f}"),
        _c("长线趋势破坏（角度 < 0）", "sell", bool(deg < 0), f"当前角度 {deg:.1f}"),
    ]


def _ev_golden_split(kl: dict, p: dict) -> list[dict]:
    """黄金分割回调买入（spec 79）：回踩分割位确认买入；长线破坏卖出"""
    from client.domain.strategies.indicators import poly_fit_deg
    close = _oa(kl, "close")
    n = len(close)
    mn = int(p.get("min_bars", 70))
    trend_n = int(p.get("trend_n", 60))
    th = float(p.get("angle_threshold", 15.0))
    lvl_p = float(p.get("low_level", 0.382))
    if n < mn or n < 3:
        return [_c("数据不足", "other", False, f"需 ≥{mn} 根")]
    deg = poly_fit_deg(close, trend_n)
    if deg is None:
        return [_c("数据不足", "other", False, f"需 ≥{trend_n} 根算长线角度")]
    window = close[-trend_n:] if n >= trend_n else close
    swing_high, swing_low = float(np.max(window)), float(np.min(window))
    if swing_high <= swing_low:
        return [_c("数据不足", "other", False, "区间极值异常（无波动）")]
    level = swing_high - (swing_high - swing_low) * lvl_p
    prev_close, cur_close = float(close[-2]), float(close[-1])
    return [
        _c(f"长线（{trend_n}日）角度 ≥ {th}", "buy", bool(deg >= th),
           f"当前角度 {deg:.1f}"),
        _c(f"回踩 {lvl_p} 分割位确认（昨收<位≤今收）", "buy",
           bool(prev_close < level <= cur_close),
           f"昨收 {prev_close:.2f} / 分割位 {level:.2f} / 今收 {cur_close:.2f}"),
        _c("长线趋势破坏（角度 < 0）", "sell", bool(deg < 0), f"当前角度 {deg:.1f}"),
    ]


_EVALUATORS: dict[str, Callable[[dict, dict], list[dict]]] = {
    "macd-divergence": _ev_macd_divergence,
    "macd-box": _ev_macd_box,
    "macd-box-v2": _ev_macd_box_v2,
    "golden-pit": _ev_golden_pit,
    "shadow-lure": _ev_shadow_lure,
    "intraday-t": _ev_intraday_t,
    "nine-turn": _ev_nine_turn,
    "opening-range": _ev_opening_range,
    "dual-thrust": _ev_dual_thrust,
    "vwap-breakout": _ev_vwap_breakout,
    "vwap-reversion": _ev_vwap_reversion,
    "intraday-momentum": _ev_intraday_momentum,
    # spec 79 移植策略（2026-10-08 补登记：策略库 22→26 时漏了这 4 个）
    "adaptive-ma-cross": _ev_adaptive_ma,
    "weekday-effect": _ev_weekday_effect,
    "trend-dip": _ev_trend_dip,
    "golden-split": _ev_golden_split,
}
