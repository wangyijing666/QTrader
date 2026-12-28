"""持仓个股「日K × 分时」结合复盘（spec 61 Phase 2）

第三层复盘：把**日K侧**（位置/均线/量价形态）与**分时侧**（开盘方式/日内高低点时间/
收盘 vs VWAP/尾盘方向/量能分布）拼起来，回答用户真正关心的问题：
    "这只票今天是走强还是走弱？是趋势延续还是要转？明天盯哪个价位？"

立场（与 55/61 一致）：
    - 全部 metrics **规则计算**（可复现、可测试、可回溯）；
    - 计划是否触及**复用 `plan_review.review_plan`**（单一真源，本模块不自己解析计划措辞）；
    - LLM 只做叙述（`narrate=True` 时才调，失败降级空串）。

新复盘使用通达信入库日线和本地一分钟文件。分时按证券和交易日校验，
覆盖不足时保留明确的缺数状态；历史归档读取生成时的结果。

用法:
    from client.services.stock_review import review_stock_day, get_stock_reviews
    review_stock_day()                 # 生成 + 入库（幂等）
    get_stock_reviews()                # 读取最新一日
"""
from __future__ import annotations

import json
import logging
from math import isfinite
from collections import defaultdict
from contextlib import nullcontext
from typing import Any, Callable, Optional

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

QueryFn = Callable[..., list[dict[str, Any]]]

# ── 常量（集中，便于调参与测试） ───────────────────────────────

BAR_LOOKBACK = 90              # 日K回看根数（≥60 才能算 MA60）
POS_WINDOW = 60                # 位置分位窗口
VOL_MA = 5                     # 量比基准
BIG_VOL_RATIO = 1.5            # 放量阈值
SHRINK_VOL_RATIO = 0.8         # 缩量阈值
FLAT_CHG = 0.5                 # "滞涨"允许的涨幅上限（%）
STRONG_CHG = 2.0               # "拉升"涨幅下限（%）
OPEN_FLAT = 0.5                # 开盘涨跌 < 该值视为平开（%）
VWAP_STRONG = 0.3              # 收盘高于 VWAP 该值 → 强（%）
VWAP_WEAK = -0.3               # 低于该值 → 弱（%）
TAIL_MINUTES = 30              # 尾盘窗口（1m 根数）
HEAD_MINUTES = 60              # 早盘窗口
DENSE_BUCKET_PCT = 0.5         # 成交密集区价格分桶宽度（%）

MA_WINDOWS = (5, 10, 20, 60)

SQL_DAY_BARS = (
    "SELECT d.stock_code, d.trade_date, d.open_price, d.high_price, d.low_price, "
    "d.close_price, d.volume, d.amount, s.stock_name, s.industry "
    "FROM trade_stock_daily d LEFT JOIN trade_stock s ON s.stock_code = d.stock_code "
    "WHERE d.stock_code IN ({ph}) AND d.trade_date BETWEEN %s AND %s AND d.data_source='tdx' "
    "ORDER BY d.stock_code, d.trade_date")
SQL_LATEST_DAY = "SELECT MAX(trade_date) AS d FROM trade_stock_daily WHERE data_source='tdx'"
SQL_STOCK_UPSERT = (
    "INSERT INTO review_stock_daily (trade_date, stock_code, stock_name, industry, daily_json, "
    "intraday_json, levels_json, pattern, pattern_reason, plan_verdict, narrative) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
    "ON DUPLICATE KEY UPDATE stock_name=VALUES(stock_name), industry=VALUES(industry), "
    "daily_json=VALUES(daily_json), intraday_json=VALUES(intraday_json), "
    "levels_json=VALUES(levels_json), pattern=VALUES(pattern), "
    "pattern_reason=VALUES(pattern_reason), plan_verdict=VALUES(plan_verdict), "
    "narrative=VALUES(narrative)")
SQL_STOCK_READ = (
    "SELECT trade_date, stock_code, stock_name, industry, daily_json, intraday_json, "
    "levels_json, pattern, pattern_reason, plan_verdict, narrative, created_at "
    "FROM review_stock_daily WHERE trade_date = %s ORDER BY stock_code")
SQL_STOCK_LATEST = "SELECT MAX(trade_date) AS d FROM review_stock_daily"


def _f(v: Any, default: Optional[float] = 0.0) -> Optional[float]:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _r(v: Optional[float], n: int = 3) -> Optional[float]:
    return None if v is None else round(v, n)


def _jload(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _default_query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    from client.services.db_pool import execute_query

    return execute_query(sql, params) or []


# ── 日K侧 ────────────────────────────────────────────


def _ma(closes: list[float], n: int) -> Optional[float]:
    if len(closes) < n or n <= 0:
        return None
    return sum(closes[-n:]) / n


def daily_metrics(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """日K侧指标（`bars` 升序，**最后一天 = 复盘日**）

    产出：均线（MA5/10/20/60）与排列、60 日位置分位、量比、振幅、实体/影线占比、
    缺口、收盘在当日区间的位置、量价形态（放量拉升/放量滞涨/缩量回调/缩量整理）、
    5/20 日趋势。数据不足只置 `None`，不抛。
    """
    if not bars:
        return {"ma_state": "数据不足", "note": "没有有效日线"}

    cur = bars[-1]
    closes = [(_f(b.get("close_price")) or 0.0) for b in bars]
    highs = [(_f(b.get("high_price")) or 0.0) for b in bars]
    lows = [(_f(b.get("low_price")) or 0.0) for b in bars]
    vols = [(_f(b.get("volume")) or 0.0) for b in bars]

    close = closes[-1]
    prev_close = closes[-2] if len(closes) > 1 and closes[-2] > 0 else None
    high, low, open_ = highs[-1], lows[-1], (_f(cur.get("open_price")) or 0.0)
    rng = high - low

    mas: dict[str, Optional[float]] = {f"ma{n}": _ma(closes, n) for n in MA_WINDOWS}
    m5, m10, m20, m60 = (mas["ma5"], mas["ma10"], mas["ma20"], mas["ma60"])
    if m5 is None or m10 is None or m20 is None:
        ma_state = "数据不足"
    elif m5 > m10 > m20 and (m60 is None or m20 > m60):
        ma_state = "多头排列"
    elif m5 < m10 < m20 and (m60 is None or m20 < m60):
        ma_state = "空头排列"
    else:
        ma_state = "缠绕"

    above = [k for k, v in mas.items() if v is not None and close > v]

    w_high = max(highs[-POS_WINDOW:]) if len(highs) >= POS_WINDOW else None
    w_low = min(lows[-POS_WINDOW:]) if len(lows) >= POS_WINDOW else None
    pos_60d = ((close - w_low) / (w_high - w_low) * 100
               if w_high is not None and w_low is not None and w_high > w_low else None)

    base_vol = sum(vols[-(VOL_MA + 1):-1]) / VOL_MA if len(vols) > VOL_MA else 0.0
    vol_ratio = (vols[-1] / base_vol) if base_vol > 0 else None

    chg_pct = ((close / prev_close - 1) * 100) if prev_close else None
    if vol_ratio is None or chg_pct is None:
        volume_pattern = "量能基准不足"
    elif vol_ratio >= BIG_VOL_RATIO and chg_pct > STRONG_CHG:
        volume_pattern = "放量拉升"
    elif vol_ratio >= BIG_VOL_RATIO and chg_pct <= FLAT_CHG:
        volume_pattern = "放量滞涨"
    elif vol_ratio <= SHRINK_VOL_RATIO and chg_pct < 0:
        volume_pattern = "缩量回调"
    elif vol_ratio <= SHRINK_VOL_RATIO and abs(chg_pct) < 1:
        volume_pattern = "缩量整理"
    else:
        volume_pattern = "常态"

    def _shadow(a: float, b: float) -> Optional[float]:
        return _r((a - b) / rng * 100, 1) if rng > 0 else None

    upper = max(high - max(open_, close), 0.0)
    lower = max(min(open_, close) - low, 0.0)

    return {
        "close": _r(close, 3), "prev_close": _r(prev_close, 3),
        "chg_pct": _r(chg_pct, 2),
        "ma5": _r(m5), "ma10": _r(m10), "ma20": _r(m20), "ma60": _r(m60),
        "ma_state": ma_state, "above_ma": above,
        "pos_60d": _r(pos_60d, 1),
        "win60_high": _r(w_high, 3), "win60_low": _r(w_low, 3),
        "vol_ratio": _r(vol_ratio, 2), "volume_pattern": volume_pattern,
        "amplitude": _r(rng / prev_close * 100, 2) if prev_close else None,
        # 实体幅度 = |收盘-开盘| / 振幅（原实现把 min(open,close) 当成被减数传给
        # _shadow，实测 open=10 / close=10.5 / high=10.8 / low=9.9 → -1055.6%，
        # 判据 100% 误触发）
        "body_pct": _r(abs(close - open_) / rng * 100, 1) if rng > 0 else None,
        "upper_shadow_pct": _shadow(high, max(open_, close)),
        "lower_shadow_pct": _shadow(min(open_, close), low),
        "gap_pct": _r((open_ / prev_close - 1) * 100, 2) if prev_close else None,
        "close_position": _r((close - low) / rng * 100, 1) if rng > 0 else None,
        "trend_5d": _r((close / closes[-6] - 1) * 100, 2) if len(closes) > 5 and closes[-6] > 0 else None,
        "trend_20d": _r((close / closes[-21] - 1) * 100, 2) if len(closes) > 20 and closes[-21] > 0 else None,
    }


# ── 分时侧 ───────────────────────────────────────────


def _minute_value(raw: Any, *, allow_zero: bool = False) -> float | None:
    """价格须为正，量额可为零，布尔或非有限数均无效。"""
    value = _f(raw, None)
    if isinstance(raw, bool) or value is None or not isfinite(value) or value < 0:
        return None
    return value if allow_zero or value > 0 else None


def _minute_column(raw: Any, size: int | None = None, *, allow_zero: bool = False) -> list[float]:
    """按原时间轴核验整列，拒绝把缺值改成零或移除后错位对齐。"""
    if not isinstance(raw, (list, tuple)) or (size is not None and len(raw) != size):
        return []
    values: list[float] = []
    for item in raw:
        value = _minute_value(item, allow_zero=allow_zero)
        if value is None:
            return []
        values.append(value)
    return values


def intraday_metrics(intra: Optional[dict[str, Any]], *, require_full_session: bool = False) -> dict[str, Any]:
    """按同日单只证券的分钟记录计算分时指标。

    产出：开盘方式、日内最高/最低**出现时间与幅度**、收盘 vs 均价线（VWAP）、
    尾盘方向、早盘/尾盘量能占比、日内路径、成交密集区。
    """
    if not intra:
        return {"path": "无分时数据", "note": "该日暂无通达信分时",
                "close_vs_vwap": None, "tail_dir": None, "open_chg": None,
                "dense_zone": [None, None]}

    prices = _minute_column(intra.get("prices"))
    times = [str(stamp).replace(":", "") for stamp in (intra.get("times") or [])]
    if not prices:
        return {"path": "无分时数据", "note": "分时价格为空或存在无效值",
                "close_vs_vwap": None, "tail_dir": None, "open_chg": None,
                "dense_zone": [None, None]}

    n = len(prices)
    if (len(times) != n or any(len(t) != 4 or not t.isascii() or not t.isdigit() or
                               t[:2] >= "24" or t[2:] >= "60" for t in times)
            or any(left >= right for left, right in zip(times, times[1:]))):
        return {"path": "分时覆盖不足", "bars": n, "note": "分时时间、顺序或价格列长度异常"}

    if require_full_session or intra.get("source") == "tdx_file":
        from client.services.plan_monitor import TRADING_SESSIONS

        expected = {f"{minute // 60:02d}{minute % 60:02d}"
                    for start, end in TRADING_SESSIONS
                    for minute in range(start.hour * 60 + start.minute + 1, end.hour * 60 + end.minute + 1)}
        if set(times) - expected - {"0925", "0930"}:
            return {"path": "分时覆盖不足", "bars": n, "note": "分时包含非交易时段记录"}
        if not expected.issubset(times):
            first, last = times[0], times[-1]
            note = (f"覆盖 {len(expected.intersection(times))}/{len(expected)} 分钟，"
                    f"{first[:2]}:{first[2:]} 至 {last[:2]}:{last[2:]}")
            return {"path": "分时覆盖不足", "bars": n, "note": note}

    pre_close = _minute_value(intra.get("pre_close"))
    amts = _minute_column(intra.get("amounts"), n, allow_zero=True)
    raw_opens = intra.get("opens")
    opens = ([_minute_value(value) for value in raw_opens]
             if isinstance(raw_opens, (list, tuple)) and len(raw_opens) == n else [None] * n)
    highs = _minute_column(intra.get("highs"), n)
    lows = _minute_column(intra.get("lows"), n)
    open_ = opens[0] if times[0] in {"0925", "0930", "0931"} else None
    close = prices[-1]
    hi = max(highs) if highs and all(h >= c and (o is None or h >= o)
                                      for h, c, o in zip(highs, prices, opens)) else None
    lo = min(lows) if lows and all(low <= c and (o is None or low <= o)
                                   for low, c, o in zip(lows, prices, opens)) else None
    extra: dict[str, Any] = {}
    notes = []
    if open_ is None or hi is None or lo is None:
        max_close, min_close = max(prices), min(prices)
        extra["minute_closes"] = {
            "first": _r(prices[0]), "first_time": times[0],
            "high": _r(max_close), "high_time": times[prices.index(max_close)],
            "low": _r(min_close), "low_time": times[prices.index(min_close)],
        }
        notes.append("分时开高低字段不完整或无效，分钟收盘观测不能替代开盘价和日内最高最低价")
    if pre_close is None:
        notes.append(intra.get("pre_close_reason") or "缺少同口径前收")
    if notes:
        extra["note"] = "，".join(notes)

    avg = intra.get("avg_prices")
    vwap = _minute_value(avg[-1]) if isinstance(avg, (list, tuple)) and len(avg) == n else None
    close_vs_vwap = ((close / vwap - 1) * 100) if vwap else None

    tail = min(TAIL_MINUTES, n)
    tail_dir = None
    if tail >= 2:
        a, b = prices[-tail], prices[-1]
        if a > 0:
            tail_dir = _r((b / a - 1) * 100, 2)
    total_amt = sum(amts)
    head_amt_ratio = _r(sum(amts[:HEAD_MINUTES]) / total_amt, 3) if total_amt > 0 else None
    tail_amt_ratio = _r(sum(amts[-TAIL_MINUTES:]) / total_amt, 3) if total_amt > 0 else None

    open_chg = ((open_ / pre_close - 1) * 100) if pre_close and open_ else None
    if open_ is None:
        path = "缺少可核验的开盘价"
    elif open_chg is None:
        path = "缺少同口径前收"
    elif open_chg > OPEN_FLAT and tail_dir is not None and tail_dir < 0 and close < open_:
        path = "高开低走"
    elif open_chg > OPEN_FLAT and close >= open_:
        path = "高开高走"
    elif open_chg < -OPEN_FLAT and close > open_:
        path = "低开高走"
    elif open_chg < -OPEN_FLAT and close <= open_:
        path = "低开低走"
    elif close_vs_vwap is not None and close_vs_vwap > 0.5 and lo is not None and lows.index(lo) < n * 0.5:
        path = "平开上行"
    else:
        path = "平开震荡"

    # 成交密集区：按价格分桶累计成交额，取最重的一桶
    dense: tuple[Optional[float], Optional[float]] = (None, None)
    if total_amt > 0 and close > 0:
        width = close * DENSE_BUCKET_PCT / 100
        buckets: dict[int, float] = defaultdict(float)
        for i, p in enumerate(prices):
            if p <= 0:
                continue
            k = int(p / width) if width > 0 else 0
            buckets[k] += amts[i] if i < len(amts) else 0.0
        if buckets:
            top = max(buckets.items(), key=lambda kv: kv[1])[0]
            dense = (_r(top * width, 3), _r((top + 1) * width, 3))

    return {
        **extra, "bars": n, "pre_close": _r(pre_close, 3),
        "open": _r(open_, 3), "close": _r(close, 3),
        "open_chg": _r(open_chg, 2),
        "high": _r(hi, 3), "high_time": times[highs.index(hi)] if hi is not None else None,
        "low": _r(lo, 3), "low_time": times[lows.index(lo)] if lo is not None else None,
        "high_chg": _r((hi / pre_close - 1) * 100, 2) if pre_close and hi else None,
        "low_chg": _r((lo / pre_close - 1) * 100, 2) if pre_close and lo else None,
        "vwap": _r(vwap, 3), "close_vs_vwap": _r(close_vs_vwap, 2),
        "tail_dir": tail_dir, "head_amt_ratio": head_amt_ratio,
        "tail_amt_ratio": tail_amt_ratio, "path": path,
        "dense_zone": [dense[0], dense[1]],
    }


# ── 结合矩阵 ─────────────────────────────────────────


def combo_pattern(daily: dict[str, Any], intra: dict[str, Any]) -> tuple[str, str]:
    """日K × 分时结合（spec 61 §2.6 矩阵）

    判定优先级（量价形态 → 趋势与分时背离 → 中性）：
      1. `放量滞涨` → 派发嫌疑（无论分时多强，量价背离最该警惕）
      2. `缩量回调` → 缩量回调（看支撑）
      3. 多头排列 + 分时弱（收 VWAP 下、尾盘走弱）→ 顶部预警
      4. 空头排列 + 分时强（收 VWAP 上）→ 超跌反弹
      5. 多头排列 + 分时强，或缠绕 + 分时强 → 趋势健康
      6. 其余 → 中性观望
    """
    d = daily or {}
    i = intra or {}
    state = str(d.get("ma_state") or "")
    vpat = str(d.get("volume_pattern") or "")
    cv = i.get("close_vs_vwap")
    tail = i.get("tail_dir")
    cv_f = _f(cv, None)
    tail_f = _f(tail, None)
    has_intra = cv_f is not None
    strong = has_intra and cv_f > VWAP_STRONG and (tail_f is None or tail_f >= 0)
    weak = has_intra and cv_f < VWAP_WEAK and (tail_f is None or tail_f < 0)

    if vpat == "放量滞涨":
        return "派发嫌疑", "放量滞涨（量比放大但涨幅有限）→ 有派发嫌疑，注意冲高回落"
    if vpat == "缩量回调":
        return "缩量回调", "缩量回调 → 多为洗盘，重点看下方支撑能否守住"
    if state == "多头排列" and weak:
        return "顶部预警", (f"日K多头排列但分时走弱（收盘 {cv}% 于均价线、尾盘 {tail}%）"
                            "→ 顶部预警，考虑抬高止损/减仓")
    if state == "空头排列" and strong:
        return "超跌反弹", (f"日K空头排列但分时转强（收盘 {cv}% 于均价线）"
                            "→ 超跌反弹，看次日能否站上 MA5/MA10")
    if state in ("多头排列", "缠绕") and strong:
        return "趋势健康", (f"{state}且分时强（收盘 {cv}% 于均价线、尾盘 {tail}%）"
                            "→ 趋势健康，可持有")
    if not has_intra:
        if state == "多头排列":
            return "趋势健康", "日K多头排列（无分时数据，按日K定性）"
        if state == "空头排列":
            return "中性观望", "日K空头排列且无分时数据 → 观望"
    return "中性观望", (f"{state or '均线不明'}、{vpat or '量价常态'}、"
                        f"分时 {i.get('path') or '无数据'} → 无明确方向")


def key_levels(daily: dict[str, Any], intra: dict[str, Any],
               bar: dict[str, Any]) -> dict[str, Any]:
    """次日关键价位：支撑（低于收盘）/ 压力（高于收盘），按**由近到远**排序，各取 3 个"""
    d = daily or {}
    i = intra or {}
    close = _f(d.get("close")) or _f(bar.get("close_price")) or 0.0

    sup: list[dict[str, Any]] = []
    res: list[dict[str, Any]] = []

    def add(price: Any, label: str) -> None:
        p = _f(price, None)
        if not p or p <= 0:
            return
        (sup if p < close else res).append({"price": _r(p, 3), "label": label})

    add(d.get("ma5"), "MA5")
    add(d.get("ma10"), "MA10")
    add(d.get("ma20"), "MA20")
    add(d.get("ma60"), "MA60")
    add(d.get("win60_low"), "60日低")
    add(d.get("win60_high"), "60日高")
    add(i.get("vwap"), "分时均价")
    dz = i.get("dense_zone") or [None, None]
    add(dz[0], "分时密集区下沿")
    add(dz[1], "分时密集区上沿")
    add(bar.get("low_price"), "当日最低")
    add(bar.get("high_price"), "当日最高")

    # 同一价位去重（保留先出现的标签）
    def dedup(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[float] = set()
        out = []
        for r in rows:
            if r["price"] in seen:
                continue
            seen.add(r["price"])
            out.append(r)
        return out

    sup = sorted(dedup(sup), key=lambda x: x["price"], reverse=True)[:3]
    res = sorted(dedup(res), key=lambda x: x["price"])[:3]
    return {"support": sup, "resistance": res, "basis": "日K均线/60日极值 + 分时均价/成交密集区"}


# ── 数据加载 ─────────────────────────────────────────


def _latest_trade_date(q: QueryFn) -> Optional[str]:
    rows = q(SQL_LATEST_DAY)
    return str(rows[0]["d"]) if rows and rows[0].get("d") else None


def _load_bars(q: QueryFn, codes: list[str], dates: list[str]) -> dict[str, list[dict[str, Any]]]:
    """{code: [bars 升序]}（每只只保留最近 `BAR_LOOKBACK` 根）"""
    if not codes:
        return {}
    ph = ",".join(["%s"] * len(codes))
    rows = q(SQL_DAY_BARS.format(ph=ph), tuple(codes) + (dates[-1], dates[0])) or []
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        out[str(r.get("stock_code"))].append(dict(r))
    return {c: v[-BAR_LOOKBACK:] for c, v in out.items()}


def _daily_review(bars: list[dict[str, Any]], dates: list[str]) -> dict[str, Any]:
    """按交易日历核对最近连续日线，分别披露缺档、明确无成交和异常记录。"""
    from client.services.market_review import _positive, _traded_close

    by_day = {str(bar["trade_date"]): bar for bar in bars}
    earliest = min(by_day, default=dates[0])
    valid: list[dict[str, Any]] = []
    missing: list[str] = []
    inactive: list[str] = []
    invalid: list[str] = []
    for i, d in enumerate(dates[:POS_WINDOW]):
        if d < earliest and i > 1:
            break
        bar = by_day.get(d)
        if bar is None:
            missing.append(d)
        elif _traded_close(bar) is not None:
            if len(valid) == i:
                valid.append(bar)
        elif (bar.get("volume") == bar.get("amount") == 0 and _positive(bar.get("close_price"))
              and bar.get("low_price") == bar.get("high_price") == bar.get("open_price") == bar.get("close_price")):
            inactive.append(d)
        else:
            invalid.append(d)
    notes = [f"{name} {len(days)} 日（最近 {days[0]}）"
             for name, days in (("缺少日线", missing), ("无成交", inactive), ("量价异常", invalid)) if days]
    return {**daily_metrics(valid[::-1]), "as_of": max(by_day, default=""), "prev_date": dates[1],
            "missing_dates": missing, "no_trade_dates": inactive, "invalid_dates": invalid,
            "note": "，".join(notes) if notes else None}


def _default_intraday_fetch(codes: list[str], day: str) -> dict[str, dict[str, Any]]:
    from client.services.tdx_import_service import read_tdx_intraday

    return {code: data for code in codes
            if (data := read_tdx_intraday(code, day)) is not None}


def _intraday_ok(intra: dict[str, Any], code: str, day: str) -> bool:
    """核对所选证券及成交日期。"""
    trade_date = str(intra.get("trade_date") or intra.get("date") or "").replace("-", "")
    return intra.get("code") == code and trade_date == day.replace("-", "") and bool(intra.get("prices"))


# ── 组装 / 落库 / 读取 ───────────────────────────────────────


def review_stock_day(day: Optional[str] = None, codes: Optional[list[str]] = None,
                     save: bool = True,
                     narrate: bool = False, query_fn: Optional[QueryFn] = None,
                     fetch_intraday: Optional[Callable[[list[str], str], dict]] = None,
                     narrate_fn: Optional[Callable[[dict], str]] = None,
                     plan_review: Optional[dict[str, Any]] = None,
                     require_full_session: bool = False) -> dict[str, Any]:
    """持仓个股日K×分时结合复盘（spec 61 §2.6）

    对象：复盘日曾生效的计划，可传 `codes` 显式指定。
    **子项独立降级**：日K缺失 / 分时抓取失败 / 计划缺失都只记 `warnings`，其余照常产出。

    日线读通达信入库记录，分时读本地通达信文件并按证券和交易日核验。
    """
    from client.services.plan_review import review_day
    from client.services.market_review import _review_dates

    q = query_fn or _default_query
    day = day or _latest_trade_date(q)
    if not day:
        return {"error": "找不到复盘交易日（trade_stock_daily 为空）", "items": [], "warnings": []}

    warnings: list[str] = []
    plans = review_day(day, query_fn=query_fn, save=False) if plan_review is None else plan_review
    plan_by_code = {str(p["stock_code"]): p for p in plans.get("items", [])}
    target = [str(c) for c in codes] if codes else list(plan_by_code)
    if not target:
        return {"date": day, "reviewed": 0, "saved": 0, "items": [], "warnings": warnings,
                "note": "无生效中的交易计划（或已被持仓过滤）→ 无需个股复盘"}

    try:
        dates = _review_dates(day, BAR_LOOKBACK)
    except ValueError as error:
        return {"date": day, "error": str(error), "items": [], "warnings": [str(error)]}
    try:
        bars_by_code = _load_bars(q, target, dates)
    except Exception as e:  # noqa: BLE001
        bars_by_code = {}
        warnings.append(f"日K加载失败：{e}")
        logger.warning("[SREVIEW] %s 日K加载失败: %s", day, e)

    fetch = fetch_intraday or _default_intraday_fetch
    try:
        intra_by_code = fetch(target, day) or {}
    except Exception as e:  # noqa: BLE001
        intra_by_code = {}
        warnings.append(f"分时批量抓取失败：{e}")
        logger.warning("[SREVIEW] %s 分时批量抓取失败: %s", day, e)
    items: list[dict[str, Any]] = []
    for code in target:
        bars = bars_by_code.get(code) or []
        last_bar = bars[-1] if bars else {}
        as_of = str(last_bar.get("trade_date") or "")
        bar = last_bar if as_of == day else {}
        intra = intra_by_code.get(code) or {}
        if intra and not _intraday_ok(intra, code, day):
            intra = {}
            warnings.append(f"{code} 分时证券或日期与 {day} 复盘请求不一致")
        daily = _daily_review(bars, dates)
        if daily.get("note"):
            warnings.append(f"{code} {daily['note']}")
        im = intraday_metrics(intra, require_full_session=require_full_session)
        if intra and im.get("note"):
            warnings.append(f"{code} {im['note']}")
        if daily.get("close") is not None:
            pattern, reason = combo_pattern(daily, im)
            levels = key_levels(daily, im, bar)
        else:
            pattern = "当日无成交" if day in daily["no_trade_dates"] else "无日K数据"
            reason = daily.get("note") or "当日无有效日线"
            levels = {}

        plan = plan_by_code.get(code) or {}

        item = {
            "trade_date": day, "stock_code": code,
            "stock_name": str(last_bar.get("stock_name") or plan.get("stock_name") or ""),
            "industry": str(last_bar.get("industry") or ""),
            "daily": daily, "intraday": im, "levels": levels,
            "pattern": pattern, "pattern_reason": reason,
            "plan_verdict": plan.get("verdict", ""),
            "plan_summary": plan.get("summary", ""),
            "narrative": "",
        }
        if narrate:
            try:
                item["narrative"] = (narrate_fn or narrate_stock)(item) or ""
            except observe.EvidenceError:
                raise
            except Exception as e:  # noqa: BLE001
                warnings.append(f"{code} 叙述失败：{e}")
        items.append(item)

    saved = save_stock_reviews(items, query_fn=q) if (save and items) else 0
    return {"date": day, "reviewed": len(items), "saved": saved, "items": items,
            "warnings": warnings,
            "note": ("日K侧=均线/位置/量价形态；分时侧=开盘/日内高低点时间/收盘vs均价/尾盘方向；"
                     "结合矩阵产出 pattern；计划是否触及复用 55-SPEC 的 review_plan（单一真源）")}


def save_stock_reviews(items: list[dict[str, Any]],
                       query_fn: Optional[QueryFn] = None,
                       write_fn: Optional[Callable[..., Any]] = None) -> int:
    """写 `review_stock_daily`（`trade_date + stock_code` 唯一，ON DUPLICATE KEY UPDATE → 幂等）"""
    if write_fn is None:
        from client.services.db_pool import execute_write as write_fn  # type: ignore[assignment]
    n = 0
    for it in items:
        try:
            values = (
                it.get("trade_date"), it.get("stock_code"), it.get("stock_name", ""),
                it.get("industry", ""),
                json.dumps(it.get("daily") or {}, ensure_ascii=False),
                json.dumps(it.get("intraday") or {}, ensure_ascii=False),
                json.dumps(it.get("levels") or {}, ensure_ascii=False),
                str(it.get("pattern") or "")[:30], str(it.get("pattern_reason") or "")[:500],
                str(it.get("plan_verdict") or "")[:20], str(it.get("narrative") or ""),
            )
            with observe.span("business_write", "review.stock.upsert", inputs=values,
                              label="stock_review_write_parameters") as write:
                identifiers = {"trade_date": str(it.get("trade_date")), "stock_code": str(it.get("stock_code"))}
                try:
                    affected = write_fn(SQL_STOCK_UPSERT, values)
                except observe.EvidenceError:
                    raise
                except Exception as error:
                    if write is not None:
                        write.note_effect(status="unknown", operation="review.stock.upsert", **identifiers)
                        write.finish(status="failed", error_code=type(error).__name__, data={"effect_status": "unknown"})
                    raise
                if write is not None:
                    if affected:
                        write.note_effect(status="committed", operation="review.stock.upsert", **identifiers)
                    write.finish(data={"effect_status": "committed" if affected else "unchanged",
                                       "sql_affected_rows": affected})
            n += 1
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 单条失败不影响其它
            logger.warning("[SREVIEW] 写入失败(%s): %s", it.get("stock_code"), e)
    return n


def get_stock_reviews(day: Optional[str] = None, query_fn: Optional[QueryFn] = None
                      ) -> dict[str, Any]:
    """读某日个股复盘；`day` 缺省取库内最新；无数据/异常 → 空结构（不抛）"""
    q = query_fn or _default_query
    try:
        if not day:
            rows = q(SQL_STOCK_LATEST)
            day = str(rows[0]["d"]) if rows and rows[0].get("d") else None
        if not day:
            return {"date": None, "items": [], "by_pattern": {}}
        rows = q(SQL_STOCK_READ, (str(day),)) or []
        items = []
        for r in rows:
            items.append({
                "trade_date": str(r.get("trade_date")),
                "stock_code": str(r.get("stock_code")),
                "stock_name": str(r.get("stock_name") or ""),
                "industry": str(r.get("industry") or ""),
                "daily": _jload(r.get("daily_json"), {}),
                "intraday": _jload(r.get("intraday_json"), {}),
                "levels": _jload(r.get("levels_json"), {}),
                "pattern": str(r.get("pattern") or ""),
                "pattern_reason": str(r.get("pattern_reason") or ""),
                "plan_verdict": str(r.get("plan_verdict") or ""),
                "narrative": str(r.get("narrative") or ""),
                "created_at": str(r.get("created_at")) if r.get("created_at") else None,
            })
        by_pattern: dict[str, int] = {}
        for it in items:
            k = it["pattern"]
            by_pattern[k] = by_pattern.get(k, 0) + 1
        return {"date": str(day), "items": items, "by_pattern": by_pattern}
    except Exception as e:  # noqa: BLE001
        logger.warning("[SREVIEW] 读取失败: %s", e)
        return {"date": str(day) if day else None, "items": [], "by_pattern": {}}


# ── 叙述层（可选） ───────────────────────────────────

STOCK_NARRATIVE_SYSTEM = (
    "你是 A 股个股复盘助手。用户给你一只股票的**已算好**的日K与分时指标（JSON）。"
    "请用 2-3 句中文讲清：今天这只票走强还是走弱、日K与分时是否一致、明天盯哪个价位。"
    "**硬约束**：不得编造或修改任何数字，不得引入数据中没有的信息；数据缺失就直说。"
    "不要 Markdown 标题，不要罗列 JSON。"
)


def narrate_stock(item: dict[str, Any], llm: Optional[Callable[[str], str]] = None) -> str:
    """记录个股叙述的实际指标来源和被复盘采用的文本。"""
    scope = observe.execution("review.stock.narrative") if observe.current_run() is None and llm is None else nullcontext()
    with scope as run, observe.span("report_narrative", "review.stock.narrative",
                                    inputs=item, label="stock_narrative_context") as narrative:
        try:
            payload = {
                "stock": f"{item.get('stock_code')} {item.get('stock_name')}",
                "pattern": item.get("pattern"), "pattern_reason": item.get("pattern_reason"),
                "daily": item.get("daily"), "intraday": item.get("intraday"),
                "levels": item.get("levels"), "plan_verdict": item.get("plan_verdict"),
            }
            prompt = ("以下是该股今日的已算好指标，请据此写复盘（不得改动任何数字）：\n"
                      + json.dumps(payload, ensure_ascii=False))
            fn = llm or _default_stock_llm
            text = str(fn(prompt) or "").strip()
        except observe.EvidenceError:
            raise
        except Exception as error:
            if narrative is not None:
                narrative.finish(status="failed", error_code=type(error).__name__)
            if run is not None:
                run.finish(status="failed", outcome="failed", error_code=type(error).__name__)
            logger.warning("[SREVIEW] 个股叙述失败，错误类型 %s", type(error).__name__)
            text = ""
        else:
            if narrative is not None:
                narrative.finish(text, label="stock_narrative_delivered")
            if run is not None and not text:
                run.finish(outcome="no_data")
    return text


def _default_stock_llm(prompt: str) -> str:
    from client.services.llm_client import call_llm

    return call_llm(STOCK_NARRATIVE_SYSTEM, prompt, max_tokens=400, temperature=0.3)
