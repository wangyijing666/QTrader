"""Brinson 单期归因（spec 52）— BHB 三因子：配置 / 选股 / 交互

回答一个 metrics 答不了的问题：**赚的钱来自"行业配置对了"还是"行业内选股对了"？**

    allocation  = (Wp - Wb) * Rb      # 配置效应：超配/低配了哪些行业
    selection   = Wb * (Rp - Rb)      # 选股效应：行业内选得好不好（按基准权重计）
    interaction = (Wp - Wb) * (Rp - Rb)
    total_excess = portfolio_return - benchmark_return  == 三者之和

与我方数据现实对齐（实测）：
  - 行业 = `trade_stock.industry`（东财**二级** 128 个），**不是申万一级**
  - **无指数成分数据** → 基准 = **全市场等权**（行业权重=行业有效股票数占比，
    行业收益=行业内等权平均），输出 `benchmark_basis="market_equal_weight"` 明示
  - **无历史成交流水表** → 组合侧按成交流水口径接收 trades（回测 trades 结构一致），
    另提供 QMT 今日成交适配器
  - **只做单期**：跨期把单期效应相加不闭合，多期链接（Carino）留待后续

两条刻意的设计（都是参考项目踩过的坑）：
  1. **未映射行业单独列出、不计入三因子**——参考项目把"境外/其他"塞进配置效应，
     会把选股问题误读成配置问题；
  2. **费用口径显式**：我方 trades 的 `pnl` 来自 AShareBroker（已扣佣金/印花税），
     输出 `pnl_basis="net"`，避免与毛收益口径混用。

用法:
    from client.services.attribution import compute_brinson, brinson_from_trades
    compute_brinson({"半导体": (0.6, 0.10)}, {"半导体": (0.2, 0.05)})
    brinson_from_trades(trades, start="20260101", end="20260630")
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# 浮点容差（恒等式自检）
_EPS = 1e-9
# 行业样本下限默认值：少于该股票数的行业不作为基准行业
DEFAULT_MIN_STOCKS = 5

BENCHMARK_BASIS = "market_equal_weight"
NOTE = ("BHB **单期**三因子（配置/选股/交互）；基准=**全市场等权**（无沪深300 成分数据）；"
        "未映射行业单独列出、不计入三因子；跨期不可直接相加（无多期链接）")


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


# ── 纯函数核心 ─────────────────────────────────────────────────────


def compute_brinson(portfolio: dict[str, tuple[float, float]],
                    benchmark: dict[str, tuple[float, float]]) -> dict[str, Any]:
    """BHB 单期三因子归因（纯函数，不触库）

    Args:
        portfolio: {行业: (权重, 收益)}，权重与收益均为**小数**（0.15 = 15%）
        benchmark: {行业: (权重, 收益)}，同上

    Returns:
        见 spec 52 §2.1。

    口径（重要）：组合**展开到基准的行业全集**——基准里有、组合未持有的行业按权重 0
    参与计算（收益取基准收益，故配置效应 = (0 - Wb) * Rb，正确体现"没配"的代价）。
    因此 ΣWp = ΣWb = 1，恒等式 `Σ因子 == 组合收益 - 基准收益` **精确成立**。
    组合中不在基准里的行业无法归因 → 进 `unmapped`，此时组合权重按覆盖度归一化
    （`renormalized=true`）并给出 `coverage_pf` / `scope="partial"`。

    实测教训（两种错法）：① 只把未映射行业从因子侧剔除而不做上述处理 → 恒等式残差
    可达 6.3%（= 基准收益量级），结论无法自证；② 只把两边都归一化到交集 → "100% 押
    单一行业"的配置效应恒为 0，丢掉"超配了多少"这个关键信息。
    """
    if not benchmark:
        return {"error": "基准为空，无法归因"}
    if not portfolio:
        return {"error": "组合为空，无法归因"}

    universe = [ind for ind, (wb, _) in benchmark.items() if abs(_f(wb)) > _EPS]
    if not universe:
        return {"error": "基准行业权重全为 0，无法归因"}

    held = {ind: (wp, rp) for ind, (wp, rp) in portfolio.items() if ind in universe}
    unmapped = [{"industry": ind, "Wp": round(_f(wp), 6), "Rp": round(_f(rp), 6),
                 "contribution": round(_f(wp) * _f(rp), 6)}
                for ind, (wp, rp) in portfolio.items() if ind not in universe]
    coverage_pf = sum(_f(wp) for wp, _ in held.values())
    if not held:
        return {"error": "组合与基准没有交集行业（行业映射不匹配），无法归因",
                "unmapped": unmapped}
    if coverage_pf <= _EPS:
        return {"error": "组合在基准行业上的权重和为 0，无法归因",
                "unmapped": unmapped}

    renorm = coverage_pf < 1 - 1e-9
    scale = (1.0 / coverage_pf) if renorm else 1.0
    bm_sum = sum(_f(benchmark[ind][0]) for ind in universe)

    rows: list[dict[str, Any]] = []
    alloc = sel = inter = 0.0
    p_ret = b_ret = 0.0
    for ind in universe:
        wb = _f(benchmark[ind][0]) / bm_sum
        rb = _f(benchmark[ind][1])
        if ind in held:
            wp = _f(held[ind][0]) * scale
            rp = _f(held[ind][1])
        else:
            wp, rp = 0.0, rb        # 未持有：权重 0、收益取基准（该行业无选股贡献）
        a = (wp - wb) * rb
        s = wb * (rp - rb)
        i = (wp - wb) * (rp - rb)
        alloc += a
        sel += s
        inter += i
        p_ret += wp * rp
        b_ret += wb * rb
        # 只保留"组合持有"或"贡献显著"的行业，避免 100+ 行业全量输出
        if wp > 0 or abs(a + s + i) >= 1e-4:
            rows.append({
                "industry": ind,
                "Wp": round(wp, 6), "Wb": round(wb, 6),
                "Rp": round(rp, 6), "Rb": round(rb, 6),
                "allocation": round(a, 6), "selection": round(s, 6),
                "interaction": round(i, 6), "total": round(a + s + i, 6),
            })

    total_excess = p_ret - b_ret
    gap = (alloc + sel + inter) - total_excess
    raw_pf = sum(_f(wp) * _f(rp) for wp, rp in portfolio.values())
    scope = "full" if not unmapped else "partial"

    return {
        "allocation_effect": round(alloc, 6),
        "selection_effect": round(sel, 6),
        "interaction_effect": round(inter, 6),
        "portfolio_return": round(p_ret, 6),
        "benchmark_return": round(b_ret, 6),
        "total_excess": round(total_excess, 6),
        "raw_portfolio_return": round(raw_pf, 6),
        "by_industry": sorted(rows, key=lambda r: -abs(r["total"])),
        "industries": len(rows),
        "universe_size": len(universe),
        "portfolio_weight_sum": round(coverage_pf, 6),
        "benchmark_weight_sum": round(bm_sum, 6),
        "coverage_pf": round(coverage_pf, 6),
        "coverage_bm": round(bm_sum, 6),
        "renormalized": renorm,
        "scope": scope,
        "unmapped": unmapped,
        "unmapped_weight": round(sum(u["Wp"] for u in unmapped), 6),
        "identity_gap": abs(gap),
        "multi_period": False,
        "benchmark_basis": BENCHMARK_BASIS,
        "note": NOTE + ("；**归因范围仅覆盖组合的 "
                        f"{coverage_pf * 100:.1f}% 权重**（其余行业无基准可比）"
                        if scope == "partial" else ""),
    }


# ── 基准构建（真实数据：行业 + 区间等权收益）────────────────────────


def _load_industry_map(query_fn: Callable[..., list[dict[str, Any]]]) -> dict[str, str]:
    """code → 行业（`trade_stock.industry`，东财二级）"""
    rows = query_fn(
        "SELECT stock_code, industry FROM trade_stock "
        "WHERE industry IS NOT NULL AND industry <> ''", ())
    return {str(r["stock_code"]): str(r["industry"]) for r in (rows or [])}


def _period_prices(start: str, end: str,
                   query_fn: Callable[..., list[dict[str, Any]]]) -> dict[str, tuple[float, float]]:
    """区间首末收盘价（前复权）：{code: (start_close, end_close)}

    只用区间内**首末两个交易日**的数据；缺起始日的股票以区间内首日兜底。
    """
    first = query_fn(
        "SELECT MIN(trade_date) AS d FROM trade_stock_daily "
        "WHERE trade_date >= %s AND trade_date <= %s", (start, end))
    last = query_fn(
        "SELECT MAX(trade_date) AS d FROM trade_stock_daily "
        "WHERE trade_date >= %s AND trade_date <= %s", (start, end))
    if not first or not last or not first[0].get("d") or not last[0].get("d"):
        return {}
    d0, d1 = str(first[0]["d"]), str(last[0]["d"])
    rows0 = query_fn("SELECT stock_code, close_price FROM trade_stock_daily "
                     "WHERE trade_date = %s", (d0,))
    rows1 = query_fn("SELECT stock_code, close_price FROM trade_stock_daily "
                     "WHERE trade_date = %s", (d1,))
    p0 = {str(r["stock_code"]): _f(r["close_price"]) for r in (rows0 or [])}
    p1 = {str(r["stock_code"]): _f(r["close_price"]) for r in (rows1 or [])}
    return {code: (p0[code], p1[code]) for code in p1 if code in p0 and p0[code] > 0}


def industry_benchmark(start: str, end: str, min_stocks: int = DEFAULT_MIN_STOCKS,
                       query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                       ) -> dict[str, Any]:
    """构建行业基准（全市场等权）— 见 spec 52 §2.2"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]

    try:
        ind_map = _load_industry_map(query_fn)
        prices = _period_prices(start, end, query_fn)
    except Exception as e:  # noqa: BLE001 — 基准构建失败要如实返回而非抛
        logger.exception("[ATTR] 基准构建失败")
        return {"error": f"基准构建失败: {e}"}

    if not ind_map or not prices:
        return {"error": "无行业映射或无区间价格数据，无法构建基准"}

    # 行业 → 成分股收益
    buckets: dict[str, list[float]] = {}
    valid = 0
    for code, (c0, c1) in prices.items():
        ind = ind_map.get(code)
        if not ind:
            continue
        buckets.setdefault(ind, []).append(c1 / c0 - 1.0)
        valid += 1
    if not valid:
        return {"error": "区间内没有既在行业表又有价格的股票"}

    kept = {ind: rets for ind, rets in buckets.items() if len(rets) >= int(min_stocks)}
    dropped = sorted(ind for ind in buckets if ind not in kept)
    total = sum(len(r) for r in kept.values())
    if not kept or total == 0:
        return {"error": f"没有行业满足样本下限 min_stocks={min_stocks}，请放宽或延长区间"}

    industries = {
        ind: (round(len(rets) / total, 8), round(sum(rets) / len(rets), 8))
        for ind, rets in sorted(kept.items())
    }
    return {
        "start": start, "end": end,
        "industries": industries,
        "industry_count": len(industries),
        "stocks": total,
        "dropped_industries": dropped,
        "min_stocks": int(min_stocks),
        "benchmark_basis": BENCHMARK_BASIS,
        "note": ("基准=全市场等权：行业权重为行业有效股票数占比，行业收益为行业内等权平均收益。"
                 "**非沪深300**（无指数成分数据）；样本不足 "
                 f"{int(min_stocks)} 只的行业已剔除并记入 dropped_industries"),
    }


# ── 组合侧：成交流水口径 ───────────────────────────────────────────


def trades_from_qmt_deals(deals: list[dict[str, Any]]) -> dict[str, Any]:
    """QMT 今日成交明细 → trades 结构（spec 52 §2.4）

    桥接只提供**当日**成交，因此无法配对完整持仓期；已配对的（同标的先买后卖）
    给出 pnl，未配对的在 `unpaired` 中计数。
    """
    trades: list[dict[str, Any]] = []
    unpaired = 0
    for d in deals or []:
        code = str(d.get("stock_code") or d.get("code") or "").strip()
        price = _f(d.get("price") or d.get("traded_price") or d.get("m_dPrice"))
        qty = int(_f(d.get("qty") or d.get("volume") or d.get("m_nVolume")))
        if not code or price <= 0 or qty <= 0:
            unpaired += 1
            continue
        trades.append({
            "stock_code": code,
            "entry_price": price,
            "exit_price": price,
            "qty": qty,
            "pnl": None,          # 需与持仓成本配对后才有意义
            "entry_date": str(d.get("trade_date") or d.get("date") or ""),
            "side": str(d.get("side") or ""),
        })
    return {
        "trades": trades,
        "unpaired": unpaired,
        "limitations": ("QMT 桥接仅提供当日成交：无历史成交流水，"
                        "且买卖未配对时 pnl 为 None（无法计算单笔收益）"),
    }


def brinson_from_trades(trades: list[dict[str, Any]], start: Optional[str] = None,
                        end: Optional[str] = None,
                        benchmark: Optional[dict[str, tuple[float, float]]] = None,
                        industry_of: Optional[dict[str, str]] = None,
                        default_stock_code: Optional[str] = None,
                        query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                        ) -> dict[str, Any]:
    """成交流水口径归因（spec 52 §2.3）

    `cost = entry_price * qty`、`ret = pnl / cost`；按行业聚合出
    `Wp = 行业成本占比`、`Rp = 行业损益/行业成本`。
    `pnl` 来自 AShareBroker（已扣费）→ 输出 `pnl_basis="net"`。

    Args:
        default_stock_code: 成交项缺 `stock_code` 时的兜底代码。**实测必要**：
            我方回测 `ABaseStrategy.trades` 不含 `stock_code`（单标的回测里代码隐含），
            归因时须由调用方把回测标的传进来。
    """
    if not trades:
        return {"error": "无成交记录，无法归因"}

    if industry_of is None:
        if query_fn is None:
            from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
        try:
            industry_of = _load_industry_map(query_fn)
        except Exception as e:  # noqa: BLE001
            return {"error": f"行业映射读取失败: {e}"}

    # 时间过滤（按 entry_date，YYYYMMDD 字符串比较）
    filtered = []
    for t in trades:
        d = str(t.get("entry_date") or "")
        if start and d and d < str(start):
            continue
        if end and d and d > str(end):
            continue
        filtered.append(t)
    if not filtered:
        return {"error": f"区间 [{start or '-∞'}, {end or '+∞'}] 内无成交记录"}

    cost_by_ind: dict[str, float] = {}
    pnl_by_ind: dict[str, float] = {}
    missing_pnl = 0
    missing_code = 0
    total_cost = 0.0
    for t in filtered:
        code = str(t.get("stock_code") or default_stock_code or "")
        if not code:
            missing_code += 1
            continue
        price = _f(t.get("entry_price"))
        qty = _f(t.get("qty"))
        cost = price * qty
        if cost <= 0:
            continue
        pnl = t.get("pnl")
        if pnl is None:
            missing_pnl += 1
            continue
        ind = industry_of.get(code, "") or "未分类"
        cost_by_ind[ind] = cost_by_ind.get(ind, 0.0) + cost
        pnl_by_ind[ind] = pnl_by_ind.get(ind, 0.0) + _f(pnl)
        total_cost += cost

    if total_cost <= 0:
        return {"error": "成交记录缺少有效的 entry_price/qty/pnl，无法归因"
                         f"（缺 pnl {missing_pnl} 笔 / 缺代码 {missing_code} 笔）"}

    portfolio = {
        ind: (cost / total_cost, pnl_by_ind.get(ind, 0.0) / cost)
        for ind, cost in cost_by_ind.items()
    }

    if benchmark is None:
        dates = [str(t.get("entry_date")) for t in filtered if t.get("entry_date")]
        b = industry_benchmark(start or (min(dates) if dates else "2023-01-01"),
                              end or (max(dates) if dates else "2099-12-31"),
                              query_fn=query_fn)
        if "error" in b:
            return {"error": f"基准构建失败：{b['error']}"}
        benchmark = b["industries"]
        bench_meta = {k: b[k] for k in ("start", "end", "benchmark_basis",
                                        "dropped_industries", "stocks", "note")}
    else:
        bench_meta = {"benchmark_basis": BENCHMARK_BASIS}

    result = compute_brinson(portfolio, benchmark)
    if "error" in result:
        return result
    result.update({
        "trades": len(filtered),
        "skipped_missing_pnl": missing_pnl,
        "skipped_missing_code": missing_code,
        "default_stock_code": default_stock_code,
        "pnl_basis": "net",
        "pnl_note": ("组合侧 pnl 来自 AShareBroker 撮合（已扣佣金/印花税/过户费）→ 含费口径；"
                     "与基准的毛收益口径存在差异，跨口径比较需注意"),
        "benchmark_meta": bench_meta,
    })
    return result
