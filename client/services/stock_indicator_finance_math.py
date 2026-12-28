"""把同一股票的原始报表行、未复权价格和已发行股数交给通用计算器。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from client.services.calculator import calculate_expression
from client.services.report_dates import BEIJING
from client.services.stock_indicator_capital import capital_fields
from client.services.stock_indicator_filings import report_index, visible_reports
from client.services.stock_indicator_statements import original_facts
from client.services.stock_indicators import IndicatorGroup, gap, summarize, unit_for

VALUATIONS = {"pe_ttm", "pe_static", "pb"}
STRICT = {"revenue", "net_profit", "parent_net_profit", "total_equity", "roe", "roa", "net_margin"}


def _input(facts: dict[str, Any], key: str, column: str = "current") -> dict[str, Any]:
    """输入记录始终绑定实际报表、原文页及本期或比较列。"""
    row = facts.get(key, {})
    return {**row, "source_field": key, "column": column, "value": row.get(column)}


def _calculate(formula: str, inputs: dict[str, dict[str, Any]], unit: str) -> dict[str, Any]:
    receipt = calculate_expression(formula, {k: v["value"] for k, v in inputs.items()}, unit)
    if receipt["status"] != "ok":
        return gap(receipt["error"], unit=unit)
    return {"status": "ok", "value": float(receipt["result"]), "unit": unit,
            "calculation": {**receipt, "inputs": inputs}}


def financial_point(metric: str, period: str, facts: dict[str, Any], roa_basis: str | None) -> dict[str, Any]:
    """严格口径直接使用合并表或披露的加权指标，比率使用同一报表的明确行。"""
    numerator = _input(facts, "net_profit" if metric in {"net_margin", "roa"} else metric)
    meta = {"unit": unit_for(metric), "report_period": period, "as_of": numerator.get("published_at"),
            "published_at": numerator.get("published_at"), "source": "定期报告原文", "evidence_ref": numerator.get("evidence_ref"),
            "report_scope": "合并报表", "source_field": numerator.get("label"), "financial_basis": "verified"}
    if numerator["value"] is None:
        return gap(facts.get("error") or "原文未核实所问报告期、单位或指定口径的报表行", **meta)
    if metric not in {"roa", "net_margin"}:
        return {**meta, "status": "ok", "value": float(numerator["value"]), "document_hash": numerator["document_hash"]}
    key = "total_assets" if metric == "roa" else "revenue"
    inputs = {"net_profit": numerator, key: _input(facts, key)}
    formula = f"net_profit / {key} * 100"
    description = "合并净利润 ÷ 期末总资产" if metric == "roa" else "合并净利润 ÷ 营业收入"
    if metric == "roa" and roa_basis == "average_assets":
        inputs["opening_assets"] = _input(facts, key, "prior")
        formula = "net_profit / ((total_assets + opening_assets) / 2) * 100"
        description = "合并净利润 ÷ 期初期末平均总资产"
    if any(p["value"] is None for p in inputs.values()):
        return gap("指定分母缺少同一合并报表的原文数值", **meta)
    return {**meta, **_calculate(formula, inputs, "%"), "definition": description}


def _valuation(metric: str, cap: dict[str, Any], reports: dict[str, dict[str, Any]],
               facts_by_url: dict[str, dict[str, Any]], symbol: str, cutoff: datetime, local: bool) -> dict[str, Any]:
    day = cap.get("trade_date") or cap.get("requested_trade_date")
    meta = {"trade_date": day, "as_of": cap.get("as_of"), "basis": metric, "unit": "倍",
            "source": "同日未复权行情、已发行股本及已披露合并报表"}
    if cap.get("value") is None:
        return gap(cap.get("reason") or "缺少同日未复权价格或普通股股本", **meta)
    periods = [p for p in reports if metric != "pe_static" or p.endswith("12-31")]
    if not periods:
        return gap("估值时点没有可核实的已披露定期报告", **meta)
    period = max(periods)

    def facts_for(p: str) -> dict[str, Any]:
        filing = reports.get(p) or {}
        url = filing.get("url", "")
        if url not in facts_by_url:
            facts_by_url[url] = original_facts(symbol, p, filing, cutoff, local)
        return facts_by_url[url]

    facts = facts_for(period)
    meta.update(report_period=period, published_at=reports[period]["date"], evidence_ref=reports[period]["url"])
    if "error" in facts:
        return gap(facts["error"], **meta)
    key = "parent_equity" if metric == "pb" else "parent_net_profit"
    inputs = {"fundamental": _input(facts, key)}
    ordinary = [facts.get("other_equity", {})]
    if metric == "pe_ttm" and not period.endswith("12-31"):
        annual = f"{int(period[:4])-1}-12-31"
        if annual not in reports:
            return gap(f"缺少滚动十二个月所需的 {annual} 已披露年报", **meta)
        annual_facts = facts_for(annual)
        ordinary.append(annual_facts.get("other_equity", {}))
        inputs = {"current_ytd": _input(facts, key), "annual": _input(annual_facts, key),
                  "prior_ytd": _input(facts, key, "prior")}
    if any(p["value"] is None for p in inputs.values()):
        return gap("缺少对应报告期的归母权益、归母盈利或同口径累计比较列", **meta)
    if any(not item.get("blank_row") and (item.get("current") is None or Decimal(item["current"]) != 0)
           for item in ordinary):
        return gap("原文未能确认普通股单独享有的盈利或权益，需核实其他权益工具", **meta)
    denominator_formula = "current_ytd + annual - prior_ytd" if "annual" in inputs else "fundamental"
    denom = _calculate(denominator_formula, inputs, "元")
    if denom["status"] != "ok":
        return {**meta, **denom}
    amount = denom["calculation"]["result"]
    if Decimal(amount) <= 0:
        name = "归母净资产" if metric == "pb" else "归母盈利"
        return gap(f"{name}为 {amount} 元，非正分母下该估值倍数不适用", "not_applicable",
                   denominator_calculation=denom["calculation"], **meta)
    market_inputs = cap["calculation"]["inputs"]
    equation = _calculate("price * total_shares / denominator",
                          {**market_inputs, "denominator": {"value": amount, "unit": "元", "evidence_ref": inputs[next(iter(inputs))]["evidence_ref"],
                            "report_period": period, "source": "已披露归母权益" if metric == "pb" else "已披露归母盈利"}}, "倍")
    return {**meta, **equation, "denominator_calculation": denom["calculation"], "scope": "按估值日已发行普通股摊薄"}


def valuation_fields(group: IndicatorGroup, symbol: str, metrics: list[str], cutoff: datetime, local: bool,
                     batch: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """一次取得同日估值输入；多交易日分别限制可见的财报版本。"""
    market_group = group.model_copy(update={"metrics": ["market_cap"], "capital_scope": "company",
                                            "known_at": group.known_at if local else None})
    cap = capital_fields(market_group, symbol, ["market_cap"], cutoff, local, batch)["market_cap"]
    if cap.get("value") is None:
        return {m: gap(cap.get("reason") or "没有同日市值输入", unit="倍", basis=m,
                       requested_trade_date=group.time.date, coverage=cap.get("coverage")) for m in metrics}
    series = isinstance(cap["value"], list)
    points = cap["value"] if series else [cap]
    days = [date.fromisoformat(p["trade_date"]) for p in points if p.get("trade_date")]
    dates = {max(days)}
    cursor = min(days)
    while cursor < max(days):
        dates.add(cursor)
        cursor += timedelta(days=240)
    files = report_index(symbol, dates, cutoff, local)
    cache: dict[str, dict[str, Any]] = {}
    result: dict[str, list[dict[str, Any]]] = {m: [] for m in metrics}
    for point in points:
        stamp = str(point.get("as_of") or point.get("trade_date"))
        at = datetime.fromisoformat(stamp) if len(stamp) > 10 else datetime.combine(date.fromisoformat(point["trade_date"]), time(15), BEIJING)
        at = min(cutoff, at if at.tzinfo else at.replace(tzinfo=BEIJING))
        reports = visible_reports(files, at)
        for m in metrics:
            result[m].append(_valuation(m, point, reports, cache, symbol, cutoff, local))
    if not series:
        return {m: rows[0] for m, rows in result.items()}
    return {m: {"status": summarize(rows), "value": rows, "unit": "倍", "basis": m,
                "coverage": {"expected": len(rows), "available": sum(x["status"] == "ok" for x in rows)}}
            for m, rows in result.items()}
