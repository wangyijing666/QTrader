"""将分析计划的取证范围转换为指标组，并把有证据的字段交给图表与分析消费者。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Awaitable, Callable, Literal

from client.services.market_review import INDEX_CODES
from client.services.stock_indicators import BAR_KEYS, FINANCIAL, TOOL
from client.tools.deps import normalize_kline_period


def group_arguments(kind: str, code: str, *, period: str = "1d", count: int = 1, start: date | None = None,
                    end: date | None = None, known_at: datetime | None = None) -> dict[str, Any]:
    """保留分析指定的股票、周期、样本数及可见截止；公开调用只传统一契约。"""
    window: dict[str, Any] = {"mode": "latest"}
    if kind == "kline":
        metrics = list(BAR_KEYS)
        period = normalize_kline_period(period) or period
        if period == "1d" and start and end:
            window = {"mode": "range", "start": str(start), "end": str(end)}
        else:
            window = {"mode": "last_n_bars", "period": {"1d": "D", "1w": "W", "1M": "M", "1Q": "Q", "1Y": "Y"}[period], "n": count}
            if period != "1d":
                window["allow_missing_sessions"] = True
            if end:
                window["end"] = str(end)
    elif kind == "quote":
        metrics = ["last_price", "reference_close", "change_pct", "open", "high", "low", "volume", "amount"]
    elif kind == "financial":
        metrics = list(FINANCIAL)
    elif kind == "disclosure":
        metrics = ["announcements"]
        if start and end:
            window = {"mode": "range", "start": str(start), "end": str(end)}
    else:
        raise ValueError(f"未支持的指标组 {kind}")
    group = {"symbols": [code], "metrics": metrics, "time": window, "price_basis": "forward_adjusted" if kind == "kline" else "raw"}
    if known_at:
        group["known_at"] = known_at.isoformat()
    elif end and kind in {"financial", "disclosure"}:
        group["known_at"] = str(end)
    return {"requests": [group]}


def view(kind: str, code: str, raw: dict[str, Any], period: str = "1d") -> dict[str, Any]:
    """按指标标识、证券与日期组合数据，排除缺值，保留真实单位和来源。"""
    rows = [r for r in raw.get("results", []) if r.get("symbol") == code]
    valid = [r for r in rows if r["status"] in {"ok", "partial", "no_event"} and r.get("value") is not None]
    freshness = raw.get("freshness") or {}
    if kind == "financial" and freshness.get("status") == "partial":
        # 仅保留本次工具已经逐字段核准的财务值。无单项回执的字段不能从合并状态推断。
        parts = freshness.get("components") or {}
        approved = {key: part for key, part in parts.items() if part.get("status") in {"reference", "historical", "fresh"}}
        valid = [r for r in valid if f"{r['request_index']}/{code}/{r['metric']}" in approved]
        if valid:
            freshness = {"status": "reference", "components": approved,
                         "excluded_metrics": [r["metric"] for r in rows if r not in valid]}
    if not valid:
        freshness = raw.get("freshness") or {}
        reason = raw.get("error") or next((r["reason"] for r in rows if r.get("reason")), "没有可核实的指标")
        if freshness.get("as_of"):
            reason += f"（来源时点 {freshness['as_of']}）"
        gaps = {r["metric"]: r["coverage"] for r in rows if r.get("coverage")}
        return {"freshness": freshness, "error": reason, **({"coverage": gaps} if gaps else {}), "reason_code": raw.get("reason_code") or "indicator_unavailable"}
    base = {"source": valid[0].get("source")}
    if valid[0].get("adjustment_date"):
        base["adjustment_date"] = valid[0]["adjustment_date"]
    if freshness:
        base["freshness"] = freshness
    if kind == "quote":
        facts = {("last_close" if r["metric"] == "reference_close" else r["metric"]): r["value"] for r in valid}
        row = next((r for r in valid if r["metric"] == "last_price"), valid[0])
        freshness = row.get("freshness")
        if not freshness:
            freshness = (raw.get("freshness") or {}).get("components", {}).get(f"{row['request_index']}/{code}/{row['metric']}")
        quantity = next((r for r in valid if r["metric"] == "volume"), None)
        if quantity:
            facts["volume_unit"] = quantity["unit"]
        return {**base, "freshness": freshness or raw.get("freshness", {}),
                "data": {**facts, **base, "code": code, "status": row.get("quote_status"), "as_of": row.get("as_of"),
                         "trade_date": row.get("trade_date"), "close_verification": row.get("close_verification")}}
    if kind == "disclosure":
        return {**base, "data": {"items": valid[0]["value"], "data_source": base["source"],
                                 "disclosure_status": "available" if valid[0]["value"] else "empty"}}
    if kind == "financial":
        periods = {}
        for row in valid:
            for point in row["value"] if isinstance(row["value"], list) else [row]:
                if point.get("status") != "ok":
                    continue
                key = point["report_period"]
                entry = periods.setdefault(key, {"stock_code": code, "report_date": key,
                                                 "published_at": point["published_at"], "data_version": point.get("data_version"),
                                                 "url": point["evidence_ref"]})
                if point.get("report_type"):
                    entry["report_type"] = point["report_type"]
                entry[FINANCIAL[row["metric"]]] = point["value"]
        return {**base, "data": [periods[p] for p in sorted(periods, reverse=True)]}
    by_day = {}
    missing = set()
    coverage = {}
    for row in rows:
        missing.update((row.get("coverage") or {}).get("missing", []))
        for point in row["value"] if isinstance(row.get("value"), list) else []:
            if row["metric"] == "close" and point.get("end") and point.get("coverage"):
                coverage[point["end"]] = point["coverage"]
            if row["metric"] == "close" and point.get("status") == "unavailable" and point.get("trade_date"):
                missing.add(point["trade_date"])
            if point.get("period_complete") is False:
                missing.add(point["end"])
    for row in valid:
        for point in row["value"] if isinstance(row["value"], list) else [row]:
            if point.get("status") in {"ok", "partial"} and point.get("value") is not None:
                by_day.setdefault(point["trade_date"], {})[row["metric"]] = point["value"]
    days = sorted(d for d in by_day if "close" in by_day[d])
    data = {key: [by_day[d].get(key) for d in days] for key in BAR_KEYS if any(key in by_day[d] for d in days)}
    close = next((r for r in valid if r["metric"] == "close"), None)
    if close:
        if close.get("basis") == "forward_adjusted" and close.get("data_source") == "tdx":
            points = close["value"] if isinstance(close["value"], list) else [close]
            if any("adjustment_date" in p for p in points):
                base["adjustment_dates"] = {p["trade_date"]: p.get("adjustment_date") for p in points if p.get("trade_date")}
            if close.get("close_series_evidence_ref"):
                base["close_series_evidence_ref"] = close["close_series_evidence_ref"]
        components = (raw.get("freshness") or {}).get("components") or {}
        checked = close.get("freshness") or components.get(f"{close['request_index']}/{code}/close")
        if checked:
            base["freshness"] = checked
    if days and base.get("freshness") and not base["freshness"].get("as_of"):
        base["freshness"] = {**base["freshness"], "as_of": days[-1]}
    return {**base, "data": {**base, **data, "code": code, "period": normalize_kline_period(period), "dates": days,
                             "partial_dates": sorted(missing), "period_coverage": coverage, "data_source": valid[0].get("data_source") or base["source"],
                             "volume_unit": next((r["unit"] for r in valid if r["metric"] == "volume"), "股"), "dividend_type": "前复权" if valid[0].get("basis") == "forward_adjusted" else "不复权", "as_of": days[-1] if days else None}}


async def read_facts(kind: str, code: str, read: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
                     *, period: str = "1d", count: int = 1, start: date | None = None,
                     end: date | None = None, known_at: datetime | None = None, local_only: bool = False,
                     snapshot_only: bool = False, report_period: str | None = None,
                     price_basis: Literal["raw"] | None = None) -> dict[str, Any]:
    """股票通过唯一公开入口取证；基准指数通过只接受指数的宿主读取。"""
    if code in dict(INDEX_CODES):
        return await read("read_benchmark_market", {"code": code, "kind": kind, "period": period, "count": count})
    args = group_arguments(kind, code, period=period, count=count, start=start, end=end, known_at=known_at)
    if kind == "kline" and price_basis == "raw":
        args["requests"][0]["price_basis"] = "raw"
    if kind == "financial" and report_period:
        args["requests"][0]["time"] = {"mode": "report_period", "end_date": report_period}
    if local_only:
        args["local_only"] = True
    if snapshot_only:
        args["snapshot_only"] = True
    return view(kind, code, await read(TOOL, args), period)


def read_benchmark_market(code: str, kind: str, period: str = "1d", count: int = 1, local_only: bool = False) -> dict[str, Any]:
    """宿主对照用的指数读数；拒绝传入个股及其他非基准证券。"""
    from client.tools.deps import _get_source
    from client.tools.query_freshness import qualify

    if code not in dict(INDEX_CODES):
        return {"error": "该读取仅接受已登记的基准指数"}
    if kind == "quote":
        from client.services.readonly_quotes import local_quote_reader, quote_reader

        reader = local_quote_reader if local_only else quote_reader
        row = reader.read(_get_source(), [code])["data"].get(code)
        return qualify("quote_snapshot", {}, {"data": row}) if row else {"error": "未取得指数报价"}
    if kind != "kline":
        return {"error": "该读取只支持指数报价与历史行情"}
    normalized = normalize_kline_period(period)
    if local_only:
        from client.services.qmt_fallback import kline_from_mysql, aggregate_mysql_kline

        bars = (kline_from_mysql(code, "1d", count) if normalized == "1d" else aggregate_mysql_kline(code, normalized, count))
    else:
        bars = _get_source().get_kline(code, period=normalized, count=count)
    if not bars or bars.get("code") != code or bars.get("period") != normalized:
        return {"error": "未取得对应基准指数和周期的行情"}
    return qualify("daily_bars", {}, {"data": bars})
