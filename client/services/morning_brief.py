"""盘前晨报（spec 54）— 开盘前一页纸

内容：
  1. `market_overview`  昨日全市场涨跌家数 / 中位涨幅 / 成交额
  2. `sector_strength`  东财二级行业当日等权涨幅排名（Top/Bottom）
  3. `neutral_multifactor`  **行业中性化**多因子关注池（动量/低波动/换手/ROE，
     行业内 z-score 合成，避免永远推最热行业）
  4. `build_brief`      汇总 + 数据缺口（复用 spec 47 看板）+ 持仓计划触发位（复用 spec 29 解析）

设计要点：
  - 所有查询函数可注入（`query_fn`），核心逻辑纯函数化便于对账；
  - **我方无 PE/PB**（`trade_stock` 只有 code/name/exchange/industry）→ 用可得 4 因子，
    缺失因子按已得权重重新归一化并在 `coverage` 中如实暴露；
  - 只称"**关注池**"，输出固定 `disclaimer`，不作投资建议。

用法:
    from client.services.morning_brief import build_brief
    b = build_brief()          # {"date", "overview", "sectors", "picks", ...}
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MIN_INDUSTRY_STOCKS = 5          # 行业样本下限（低于则退化全市场 z / 从行业排名剔除）
DEFAULT_TOP_N = 10               # 行业 Top/Bottom 数
DEFAULT_PICKS = 20               # 关注池只数
MOMENTUM_LOOKBACK = 20           # 动量/波动窗口（交易日）
# 因子权重（可调；合计 1.0）
FACTOR_WEIGHTS = {"momentum": 0.3, "low_vol": 0.2, "turnover": 0.2, "roe": 0.3}
DISCLAIMER = ("本晨报由本地数据自动生成，多因子结果仅为**关注池**（不是买入建议），"
              "不含估值因子（本地无 PE/PB 数据），ROE 可能滞后于最新报告期。")
NOTE = ("行业中性化：各因子先在**行业内**做 z-score，再按权重合成——"
        "因此关注池不集中于当日最强行业；样本不足的行业退化为全市场 z。")


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _median(xs: list[float]) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2


def _zscore(xs: dict[str, float], value: float) -> Optional[float]:
    """对 value 在 xs（同组样本）内做 z-score；样本 <2 或 std=0 → None"""
    vals = [v for v in xs.values() if v is not None]
    if len(vals) < 2 or value is None:
        return None
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    std = var ** 0.5
    if std <= 1e-12:
        return None
    return round((value - mean) / std, 4)


# ── 数据访问 ───────────────────────────────────────────────────────


def _latest_dates(query_fn: Callable[..., list[dict[str, Any]]],
                  date: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """返回 (当日, 上一交易日)；`date` 缺省取库内最新"""
    if date:
        rows = query_fn("SELECT MAX(trade_date) AS d FROM trade_stock_daily "
                        "WHERE trade_date = %s AND data_source='tdx'", (date,))
    else:
        rows = query_fn("SELECT MAX(trade_date) AS d FROM trade_stock_daily WHERE data_source='tdx'")
    cur = str(rows[0]["d"]) if rows and rows[0].get("d") else None
    if not cur:
        return None, None
    prev_rows = query_fn("SELECT MAX(trade_date) AS d FROM trade_stock_daily "
                         "WHERE trade_date < %s AND data_source='tdx'", (cur,))
    prev = str(prev_rows[0]["d"]) if prev_rows and prev_rows[0].get("d") else None
    return cur, prev


def recent_trade_dates(limit: int = 30,
                       query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                       ) -> list[str]:
    """库内最近 N 个交易日（倒序）—— 晨报独立页面的日期切换用（spec 54 §2.5）"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    try:
        rows = query_fn("SELECT DISTINCT trade_date FROM trade_stock_daily "
                        "WHERE data_source='tdx' "
                        "ORDER BY trade_date DESC LIMIT %s", (max(int(limit), 1),))
        return [str(r["trade_date"]) for r in (rows or []) if r.get("trade_date")]
    except Exception as e:  # noqa: BLE001 — 读失败只影响日期选择器
        logger.warning("[BRIEF] 读取交易日列表失败: %s", e)
        return []


def _load_industry(query_fn: Callable[..., list[dict[str, Any]]]) -> dict[str, str]:
    rows = query_fn("SELECT stock_code, industry FROM trade_stock "
                    "WHERE industry IS NOT NULL AND industry <> ''")
    return {str(r["stock_code"]): str(r["industry"]) for r in (rows or [])}


def _load_names(query_fn: Callable[..., list[dict[str, Any]]],
                codes: list[str]) -> dict[str, str]:
    if not codes:
        return {}
    placeholders = ",".join(["%s"] * len(codes))
    rows = query_fn(f"SELECT stock_code, stock_name FROM trade_stock "
                    f"WHERE stock_code IN ({placeholders})", tuple(codes))
    return {str(r["stock_code"]): str(r.get("stock_name") or "") for r in (rows or [])}


def _load_closes(query_fn: Callable[..., list[dict[str, Any]]], day: str
                 ) -> dict[str, float]:
    rows = query_fn("SELECT stock_code, close_price FROM trade_stock_daily "
                    "WHERE trade_date = %s AND data_source='tdx'", (day,))
    return {str(r["stock_code"]): _f(r["close_price"]) for r in (rows or [])}


def _load_amounts(query_fn: Callable[..., list[dict[str, Any]]], day: str
                  ) -> dict[str, float]:
    rows = query_fn("SELECT stock_code, amount FROM trade_stock_daily "
                    "WHERE trade_date = %s AND data_source='tdx'", (day,))
    return {str(r["stock_code"]): _f(r["amount"]) for r in (rows or [])}


def _load_turnover(query_fn: Callable[..., list[dict[str, Any]]], day: str
                   ) -> dict[str, float]:
    rows = query_fn("SELECT stock_code, turnover_rate FROM trade_stock_daily "
                    "WHERE trade_date = %s AND data_source='tdx'", (day,))
    return {str(r["stock_code"]): _f(r["turnover_rate"]) for r in (rows or [])}


def _load_roe(query_fn: Callable[..., list[dict[str, Any]]]) -> dict[str, float]:
    """每只股票最新 report_date 的 ROE"""
    rows = query_fn(
        "SELECT f.stock_code, f.roe FROM trade_stock_financial f "
        "JOIN (SELECT stock_code, MAX(report_date) AS d FROM trade_stock_financial "
        "      WHERE roe IS NOT NULL GROUP BY stock_code) m "
        "  ON f.stock_code = m.stock_code AND f.report_date = m.d", ())
    return {str(r["stock_code"]): _f(r["roe"]) for r in (rows or [])}


# ── 1. 市场概览 ────────────────────────────────────────────────────


def market_overview(date: Optional[str] = None,
                    query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                    ) -> dict[str, Any]:
    """昨日全市场涨跌家数 / 中位涨幅 / 成交额（spec 54 §2.1）"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    cur, prev = _latest_dates(query_fn, date)
    if not cur or not prev:
        return {"error": f"找不到交易日或上一交易日（当前={cur} 上一日={prev}）"}
    today, yday = _load_closes(query_fn, cur), _load_closes(query_fn, prev)
    amounts = _load_amounts(query_fn, cur)

    changes: list[float] = []
    adv = dec = flat = 0
    for code, c1 in today.items():
        c0 = yday.get(code)
        if not c0 or c0 <= 0 or c1 <= 0:
            continue
        pct = (c1 / c0 - 1) * 100
        changes.append(pct)
        if pct > 0:
            adv += 1
        elif pct < 0:
            dec += 1
        else:
            flat += 1
    total = len(changes)
    flat_ratio = (flat / total) if total else 0.0
    # 数据质量告警（实测踩到）：若绝大多数股票两日收盘完全相同，几乎不可能是真实行情，
    # 更可能是日K采集把同一收盘价写进了两个交易日 → 必须显式提示而不是静默输出
    data_warning = None
    if total and flat_ratio > 0.5:
        data_warning = (f"{flat}/{total} 只（{flat_ratio * 100:.1f}%）股票当日收盘与前一交易日"
                        f"**完全相同**——疑似 trade_stock_daily 两日写入了重复收盘价，"
                        f"涨跌家数/中位涨幅不可信，请核对日K采集")
    return {
        "date": cur, "prev_date": prev,
        "advancers": adv, "decliners": dec, "flat": flat, "total": total,
        "median_change_pct": round(_median(changes) or 0.0, 3),
        "mean_change_pct": round(sum(changes) / total, 3) if total else 0.0,
        "up_ratio": round(adv / total, 4) if total else 0.0,
        "total_amount_yi": round(sum(amounts.values()) / 1e8, 2),
        "covered": total, "uncovered": max(len(today) - total, 0),
        "flat_ratio": round(flat_ratio, 4),
        "suspicious": bool(data_warning),
        "data_warning": data_warning,
        "note": "涨跌以当日收盘 vs 上一交易日收盘计；无前收（新股/停牌）不计入",
    }


# ── 2. 板块强度 ────────────────────────────────────────────────────


def sector_strength(date: Optional[str] = None, top_n: int = DEFAULT_TOP_N,
                    query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                    ) -> dict[str, Any]:
    """东财二级行业当日等权涨幅排名（spec 54 §2.1）"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    cur, prev = _latest_dates(query_fn, date)
    if not cur or not prev:
        return {"error": "找不到交易日或上一交易日"}
    ind_map = _load_industry(query_fn)
    today, yday = _load_closes(query_fn, cur), _load_closes(query_fn, prev)

    buckets: dict[str, list[float]] = {}
    for code, c1 in today.items():
        c0 = yday.get(code)
        ind = ind_map.get(code)
        if not ind or not c0 or c0 <= 0 or c1 <= 0:
            continue
        buckets.setdefault(ind, []).append((c1 / c0 - 1) * 100)

    kept, dropped = {}, []
    for ind, chs in buckets.items():
        if len(chs) >= MIN_INDUSTRY_STOCKS:
            kept[ind] = chs
        else:
            dropped.append(ind)

    rows = [{"industry": ind,
             "change_pct": round(sum(chs) / len(chs), 3),
             "stocks": len(chs),
             "up_ratio": round(sum(1 for c in chs if c > 0) / len(chs), 4)}
            for ind, chs in kept.items()]
    rows.sort(key=lambda r: -r["change_pct"])
    n = max(int(top_n), 1)
    return {
        "date": cur, "prev_date": prev,
        "industries": rows, "count": len(rows),
        "top": rows[:n], "bottom": rows[-n:][::-1],
        "dropped": sorted(dropped), "min_stocks": MIN_INDUSTRY_STOCKS,
        "note": f"行业=东财二级；涨幅=行业内等权平均；样本<{MIN_INDUSTRY_STOCKS} 的行业已剔除",
    }


# ── 3. 行业中性化多因子 ────────────────────────────────────────────


def neutral_multifactor(date: Optional[str] = None, top_n: int = DEFAULT_PICKS,
                        industry_of: Optional[dict[str, str]] = None,
                        query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                        ) -> dict[str, Any]:
    """行业中性化多因子关注池（spec 54 §2.1）

    因子：动量（20 日收益，正向）/ 低波动（-20 日收益波动，正向）/ 换手（turnover_rate，正向）/
    ROE（正向）。各因子**先在行业内** z-score，再加权合成；缺失因子按可得权重归一化。
    """
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    cur, _ = _latest_dates(query_fn, date)
    if not cur:
        return {"error": "找不到交易日"}
    if industry_of is None:
        industry_of = _load_industry(query_fn)

    # 只取最近 MOMENTUM_LOOKBACK+1 个交易日（实测：不加窗口会全表扫描，50s+）
    date_rows = query_fn("SELECT DISTINCT trade_date FROM trade_stock_daily "
                         "WHERE trade_date <= %s AND data_source='tdx' ORDER BY trade_date DESC LIMIT %s",
                         (cur, MOMENTUM_LOOKBACK + 1))
    days = sorted(str(r["trade_date"]) for r in (date_rows or []))
    if not days:
        return {"error": "取不到近 20 个交易日"}
    hist = query_fn("SELECT stock_code, trade_date, close_price FROM trade_stock_daily "
                    "WHERE trade_date >= %s AND trade_date <= %s AND data_source='tdx'",
                    (days[0], days[-1]))

    # 每只股票取最近 MOMENTUM_LOOKBACK+1 个收盘价
    series: dict[str, list[tuple[str, float]]] = {}
    for r in hist or []:
        code = str(r["stock_code"])
        bucket = series.setdefault(code, [])
        if len(bucket) <= MOMENTUM_LOOKBACK:
            bucket.append((str(r["trade_date"]), _f(r["close_price"])))
    series = {c: v for c, v in series.items() if len(v) >= MOMENTUM_LOOKBACK + 1}

    turnover = _load_turnover(query_fn, cur)
    roe_map = _load_roe(query_fn)

    raw: dict[str, dict[str, Optional[float]]] = {}
    excluded_no_industry = 0
    for code, pts in series.items():
        # 无行业的标的多为 ETF/基金（15xxxx/51xxxx），不该进股票关注池（实测其换手率
        # 极高会靠 z-score 刷到榜首）→ 直接排除并计数
        if code not in industry_of:
            excluded_no_industry += 1
            continue
        pts = sorted(pts)                      # 按日期升序
        closes = [p[1] for p in pts if p[1] > 0]
        if len(closes) < MOMENTUM_LOOKBACK + 1:
            continue
        first, last = closes[0], closes[-1]
        rets = [(closes[i] / closes[i - 1] - 1) for i in range(1, len(closes)) if closes[i - 1] > 0]
        if not rets:
            continue
        mean = sum(rets) / len(rets)
        vol = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5
        raw[code] = {
            "momentum": (last / first - 1) * 100 if first > 0 else None,
            "low_vol": -vol,                    # 取负：波动越小分越高
            "turnover": turnover.get(code),
            "roe": roe_map.get(code),
        }
    if not raw:
        return {"error": "没有足够的近 20 日行情计算因子（检查 trade_stock_daily 是否含最新交易日）"}

    # 按行业分组（行业中性化的关键）
    by_ind: dict[str, list[str]] = {}
    for code in raw:
        by_ind.setdefault(industry_of.get(code, "未分类"), []).append(code)

    factors = list(FACTOR_WEIGHTS)
    z: dict[str, dict[str, float]] = {code: {} for code in raw}
    global_pool: dict[str, dict[str, float]] = {}
    for f in factors:
        global_pool[f] = {c: v[f] for c, v in raw.items() if v.get(f) is not None}

    for ind, codes in by_ind.items():
        use_global = len(codes) < MIN_INDUSTRY_STOCKS
        for f in factors:
            if use_global:
                pool = global_pool[f]
            else:
                pool = {c: raw[c][f] for c in codes if raw[c].get(f) is not None}
                if len(pool) < 2:              # 行业内该因子不可用 → 退化全市场
                    pool = global_pool[f]
            for c in codes:
                val = raw[c].get(f)
                if val is None:
                    continue
                zz = _zscore(pool, val)
                if zz is not None:
                    z[c][f] = zz

    picks: list[dict[str, Any]] = []
    for code, zs in z.items():
        if not zs:
            continue
        wsum = sum(FACTOR_WEIGHTS[f] for f in zs)
        score = sum(FACTOR_WEIGHTS[f] * v for f, v in zs.items()) / wsum if wsum else 0.0
        picks.append({"stock_code": code, "industry": industry_of.get(code, "未分类"),
                      "score": round(score, 4), "z": zs,
                      "momentum_pct": round(raw[code]["momentum"], 3)
                      if raw[code]["momentum"] is not None else None,
                      "volatility": round(-raw[code]["low_vol"], 5)
                      if raw[code]["low_vol"] is not None else None,
                      "turnover_rate": raw[code]["turnover"],
                      "roe": raw[code]["roe"]})
    picks.sort(key=lambda p: -p["score"])
    top = picks[:max(int(top_n), 1)]
    names = _load_names(query_fn, [p["stock_code"] for p in top])
    for p in top:
        p["stock_name"] = names.get(p["stock_code"], "")

    universe = len(raw)
    coverage = {f: round(len(global_pool[f]) / universe, 4) if universe else 0.0
                for f in factors}
    return {
        "date": cur, "factors": factors, "weights": dict(FACTOR_WEIGHTS),
        "picks": top, "picks_total": len(picks), "universe": universe,
        "industries": len(by_ind), "coverage": coverage,
        "excluded_no_industry": excluded_no_industry,
        "window": {"start": days[0], "end": days[-1], "bars": len(days)},
        "disclaimer": DISCLAIMER, "note": NOTE,
    }


# ── 4. 汇总 / 5. 推送 ──────────────────────────────────────────────


def _freshness() -> dict[str, Any]:
    """数据缺口（复用 spec 47 看板）"""
    try:
        from client.services.data_inventory import build_inventory

        inv = build_inventory()
        summary = inv.get("summary") or {}
        stale = [t["task_key"] for t in inv.get("tasks", []) if t.get("fresh") == "stale"]
        warn = [t["task_key"] for t in inv.get("tasks", []) if t.get("fresh") == "warn"]
        return {"expected_date": inv.get("expected_date"), "summary": summary,
                "stale": stale, "warn": warn}
    except Exception as e:  # noqa: BLE001
        logger.warning("[BRIEF] 读取数据看板失败: %s", e)
        return {"error": str(e)}


def build_brief(date: Optional[str] = None,
                query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
                include_context: bool = True) -> dict[str, Any]:
    """按行情截止日汇总旧接口的公开市场资料。"""
    overview = market_overview(date, query_fn=query_fn)
    if "error" in overview:
        return {"error": overview["error"], "date": date}
    day = overview["date"]
    return {
        "date": day,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "overview": overview,
        "sectors": sector_strength(day, query_fn=query_fn),
        "picks": neutral_multifactor(day, query_fn=query_fn),
        "freshness": _freshness() if include_context else {},
        "disclaimer": DISCLAIMER,
    }


def render_markdown(brief: dict[str, Any]) -> str:
    """将晨报渲染为 Markdown"""
    if "error" in brief:
        return f"**盘前晨报生成失败**：{brief['error']}"
    o = brief.get("overview") or {}
    s = brief.get("sectors") or {}
    p = brief.get("picks") or {}
    lines = [
        f"**{brief.get('date')} 盘前晨报**（{brief.get('generated_at')}）",
        "",
        f"**市场**：涨 {o.get('advancers')} / 跌 {o.get('decliners')} / 平 {o.get('flat')}"
        f"（共 {o.get('total')}）｜中位 {o.get('median_change_pct')}%｜"
        f"成交额 {o.get('total_amount_yi')} 亿",
    ]
    if o.get("data_warning"):
        lines.append(f"⚠️ **数据异常**：{o['data_warning']}")
    top = s.get("top") or []
    bot = s.get("bottom") or []
    if top:
        lines.append("**行业强度 Top**：" + "；".join(
            f"{r['industry']} {r['change_pct']:+.2f}%" for r in top[:5]))
    if bot:
        lines.append("**行业强度 Bottom**：" + "；".join(
            f"{r['industry']} {r['change_pct']:+.2f}%" for r in bot[:3]))
    picks = p.get("picks") or []
    if picks:
        lines.append("")
        lines.append("**多因子关注池（行业中性化，非买入建议）**")
        for x in picks[:8]:
            lines.append(f"- {x.get('stock_name') or x['stock_code']}"
                         f"（{x.get('industry')}）分数 {x.get('score')}"
                         f"｜动量 {x.get('momentum_pct')}%")
        cov = p.get("coverage") or {}
        lines.append("因子覆盖：" + "，".join(f"{k} {v * 100:.0f}%" for k, v in cov.items()))
    fr = brief.get("freshness") or {}
    if fr.get("stale") or fr.get("warn"):
        lines.append("")
        lines.append(f"**数据缺口**：停滞 {fr.get('stale') or '无'}｜滞后 {fr.get('warn') or '无'}")
    lines += ["", f"_{brief.get('disclaimer')}_"]
    return "\n".join(lines)


def push_brief(brief: Optional[dict[str, Any]] = None,
               date: Optional[str] = None) -> dict[str, Any]:
    """旧调用返回停用原因，避免触发晨报生成和外部投递。"""
    from client.feishu import RETIRED_REASON
    return {"pushed": 0, "date": (brief or {}).get("date", date), "reason": RETIRED_REASON}
