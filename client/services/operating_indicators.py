"""分部经营指标 Action，负责锁定经营报告版本和按组合读取。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any

from pydantic import ValidationError

from client.infra import execution_evidence
from client.services.market_read_budget import MarketReadError
from client.services.operating_indicator_contract import NAMES, OperatingGroup, validate_comparisons
from client.services.operating_indicator_math import aggregate_status, build_result, compare_results
from client.services.operating_indicator_sources import OperatingSources, select_filings
from client.services.report_dates import BEIJING

_PERIOD_TYPES = {"12-31": "annual", "06-30": "semiannual", "03-31": "quarterly", "09-30": "quarterly"}
_PRIOR_METRICS = {"revenue_yoy_pct", "revenue_change_amount", "gross_margin_yoy_pp"}
_ADMITTED = {
    ("600519.SH", "2025-12-31"): {"product", "region", "channel"},
    ("000858.SZ", "2025-12-31"): {"product"},
    ("000858.SZ", "2025-06-30"): {"product"},
    ("300750.SZ", "2025-12-31"): {"product", "industry"},
    ("300750.SZ", "2026-06-30"): {"product"},
    ("300014.SZ", "2025-12-31"): {"product"},
    ("920088.BJ", "2025-12-31"): {"product"},
}
_SYMBOLS = {symbol for symbol, _ in _ADMITTED}


def now_beijing() -> datetime:
    """以请求开始时刻冻结全组的北京时间。"""
    return datetime.now(BEIJING)


@dataclass
class _Query:
    index: int
    group: OperatingGroup
    cutoff: datetime
    local: bool
    historical_local: bool
    filings: dict[str, dict[str, Any]] = field(default_factory=dict)
    index_attempts: list[dict[str, Any]] = field(default_factory=list)
    period: str | None = None

    def result(self, status: str, reason_code: str, reason: str, *, filing: dict[str, Any] | None = None,
               attempts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        result = _gap(self.index, self.group.model_dump(), status, reason_code, reason, self.period)
        result.update(known_at=self.cutoff.isoformat(), known_at_requested=self.group.known_at, local_only=self.local,
                      attempts=[*self.index_attempts, *(attempts or [])])
        if filing:
            result.update(report_version=filing.get("version") or filing.get("report_id"), published_at=filing.get("published_at"),
                          disclosure_date=filing.get("date"), published_at_precision=filing.get("publication_precision"),
                          original_url=filing.get("url"), conflicting_versions=filing.get("conflict_versions"))
        return result


def _gap(index: int, group: dict[str, Any], status: str, code: str, reason: str,
         period: str | None = None) -> dict[str, Any]:
    period = period or group.get("report_period")
    return {"request_index": index, "symbol": group.get("symbol"), "report_period": period,
            "report_type": _PERIOD_TYPES.get(period[-5:]) if isinstance(period, str) else group.get("report_type"),
            "dimension": group.get("dimension"), "revenue_scope": group.get("revenue_scope"), "filters": group.get("filters") or {},
            "requested_items": group.get("items") or [], "requested_metrics": group.get("metrics") or [],
            "rows": [], "attempts": [], "status": status, "reason_code": code, "reason": reason}


def _cutoff(value: str | None, now: datetime) -> datetime:
    """把已校验的截止转换到北京时间并限制在当前请求时刻内。"""
    if value is None:
        return now
    if len(value) == 10:
        day = date.fromisoformat(value)
        if day > now.date():
            raise ValueError("可见截止日期超出本次查询时间。")
        return now if day == now.date() else datetime.combine(day, time(23, 59, 59), tzinfo=now.tzinfo)
    stamp = datetime.fromisoformat(value)
    if stamp > now:
        raise ValueError("可见截止时点超出本次查询时间。")
    return stamp.astimezone(now.tzinfo)

def _choose_periods(queries: dict[int, _Query], pairs: list[list[int]], independent: bool) -> None:
    """普通比较从正式目录选最近共同期，同一请求组在所有比较中保持一期。"""
    if not independent:
        components: list[set[int]] = []
        for left, right in pairs:
            if not all(i in queries and not queries[i].group.report_period for i in (left, right)):
                continue
            members = {left, right}
            rest = []
            for component in components:
                if members & component:
                    members.update(component)
                else:
                    rest.append(component)
            components = [*rest, members]
        for members in components:
            common = set.intersection(*(set(queries[i].filings) for i in members))
            if common:
                latest = max(common)
                for i in members:
                    queries[i].period = latest
    for query in queries.values():
        if query.period is None:
            query.period = query.group.report_period or max(query.filings, default=None)


def _read_catalogue(queries: dict[int, _Query], results: dict[int, dict[str, Any]], sources: OperatingSources) -> None:
    cached: dict[tuple[str, datetime, bool, bool], Any] = {}
    for index, query in list(queries.items()):
        group = query.group
        key = (group.symbol, query.cutoff, query.local, query.historical_local)
        if key not in cached:
            try:
                filings = sources.list_filings(group.symbol, query.cutoff, local_only=query.local, historical=query.historical_local)
                source_attempts = getattr(sources, "index_attempts", {}).get(group.symbol, [])
                cached[key] = select_filings(filings, query.cutoff), source_attempts
            except MarketReadError as error:
                cached[key] = error
        entry = cached[key]
        if isinstance(entry, MarketReadError):
            results[index] = query.result("unavailable", entry.reason, "暂未取得可核对的正式报告目录。",
                                          attempts=getattr(entry, "attempts", []))
            queries.pop(index)
            continue
        filings, query.index_attempts = entry
        query.filings = {period: filing for period, filing in filings.items()
                         if (not group.report_type or _PERIOD_TYPES.get(period[-5:]) == group.report_type)
                         and _PERIOD_TYPES.get(period[-5:]) in {"annual", "semiannual"}}


def _read_reports(queries: dict[int, _Query], results: dict[int, dict[str, Any]], sources: OperatingSources) -> None:
    batches: dict[tuple[Any, ...], list[_Query]] = {}
    for index, query in queries.items():
        group = query.group
        filing = query.filings.get(query.period or "")
        if query.period and group.dimension not in _ADMITTED.get((group.symbol, query.period), set()):
            results[index] = query.result("unsupported", "operating_coverage_unverified", "该公司、报告期及维度尚未纳入首版核验范围。", filing=filing)
        elif not filing:
            message = ("本地留存目录未确认截止时点可用的对应版本。" if query.local else
                       "正式目录尚未确认截止时点已披露所问报告。")
            results[index] = query.result("unavailable", "operating_report_not_visible", message)
        elif filing.get("conflict"):
            results[index] = query.result("unavailable", "operating_version_conflict", "同日存在不同披露版本，现有证据无法确认先后。", filing=filing)
        else:
            key = (group.symbol, query.period, filing.get("url"), filing.get("version"), query.local,
                   query.cutoff if query.historical_local else None)
            batches.setdefault(key, []).append(query)
    for batch in batches.values():
        first = batch[0]
        filing = first.filings[first.period or ""]
        dimensions: set[str] = {q.group.dimension for q in batch}
        prior_dimensions: set[str] = {
            q.group.dimension for q in batch if q.group.include_total or _PRIOR_METRICS.intersection(q.group.metrics)
        }
        try:
            report = sources.load_report(filing, first.cutoff, local_only=first.local,
                                         historical=first.historical_local, dimensions=dimensions,
                                         prior_dimensions=prior_dimensions or None)
        except MarketReadError as error:
            for query in batch:
                results[query.index] = query.result(
                    "unavailable", error.reason, "该披露版本的经营数据暂未核验到。", filing=filing,
                    attempts=getattr(error, "attempts", []),
                )
            continue
        for query in batch:
            result = build_result(query.group, query.index, filing, report)
            fetched_at = report.get("fetched_at")
            reconstructed_at = (fetched_at if query.group.known_at and fetched_at
                                and datetime.fromisoformat(fetched_at) > query.cutoff else None)
            result.update(known_at=query.cutoff.isoformat(), known_at_requested=query.group.known_at, local_only=query.local,
                          reconstructed_at=reconstructed_at, disclosure_date=filing.get("date"), fetched_at=fetched_at,
                          archived_at=report.get("archived_at"), original_url=report.get("original_url") or filing.get("url"),
                          document_hash=report.get("document_hash"), requested_items=query.group.items or [],
                          requested_metrics=query.group.metrics, attempts=[*query.index_attempts, *report.get("attempts", [])],
                          archived_attempts=report.get("archived_attempts", []))
            results[query.index] = result


def fin_base_oper_indicator_query(requests: list[dict[str, Any]], comparisons: list[list[int]] | None = None, *,
                                  local_only: bool = False, local_only_groups: list[int] | None = None,
                                  historical_local_groups: list[int] | None = None,
                                  latest_independently: bool = False) -> dict[str, Any]:
    """按产品、地区、公司行业或渠道查询正式财报的分项收入、成本、毛利、占比和同比。

    每组指定一家公司、报告期和披露口径。多公司或多期可放入同一次请求。返回分项原名、证据页码和比较口径。
    仅问公司整体营收、净利或估值时用个股基础指标。问研报怎么说时查研报知识库。
    """
    def invalid(reason: str) -> dict[str, Any]:
        return {"status": "invalid_request", "reason": reason, "results": [], "comparisons": []}

    if not isinstance(requests, list) or not requests:
        return invalid("请提供至少一组分部经营查询。")
    pairs = [] if comparisons is None else comparisons
    if not isinstance(pairs, list):
        return invalid("比较参数需为成对的请求序号数组。")
    now = now_beijing()
    groups: list[OperatingGroup | None] = []
    queries: dict[int, _Query] = {}
    results: dict[int, dict[str, Any]] = {}
    for index, raw in enumerate(requests):
        try:
            group = OperatingGroup.model_validate(raw)
        except ValidationError as error:
            groups.append(None)
            locations = "、".join(".".join(map(str, item["loc"])) for item in error.errors() if item["loc"])
            results[index] = _gap(index, raw if isinstance(raw, dict) else {}, "invalid_request", "operating_arguments_invalid",
                                  f"查询参数不符合要求（{locations or '请求组'}）。")
            continue
        groups.append(group)
        try:
            cutoff = _cutoff(group.known_at, now)
        except ValueError as error:
            results[index] = _gap(index, group.model_dump(), "invalid_request", "operating_dates_invalid", str(error))
            continue
        local = local_only or index in (local_only_groups or [])
        historical = local and index in (historical_local_groups or [])
        query = _Query(index, group, cutoff, local, historical)
        period_type = _PERIOD_TYPES.get(group.report_period[-5:]) if group.report_period else None
        if group.report_type == "quarterly" or period_type == "quarterly":
            results[index] = query.result("unsupported", "operating_report_type_unsupported", "首版支持年报和半年报。")
        elif group.symbol not in _SYMBOLS:
            results[index] = query.result("unsupported", "operating_symbol_unsupported", "该证券尚未纳入首版核验范围。")
        elif not any(metric in NAMES for metric in group.metrics):
            results[index] = query.result("unsupported", "operating_metric_unsupported", "所问指标超出首版分部经营指标目录。")
        else:
            queries[index] = query
    try:
        validate_comparisons(groups, pairs)
    except ValueError as error:
        return invalid(str(error))
    if queries:
        sources = OperatingSources()
        _read_catalogue(queries, results, sources)
        _choose_periods(queries, pairs, latest_independently)
        _read_reports(queries, results, sources)
    rows = [results[i] for i in range(len(requests))]
    compared = [compare_results(rows[pair[0]], rows[pair[1]], pair) for pair in pairs]
    for comparison, (left, right) in zip(compared, pairs):
        if rows[left].get("report_period") != rows[right].get("report_period"):
            comparison["report_period_note"] = ("按要求各取最新已披露期，报告期不同。" if latest_independently else
                                                 "两侧取得的报告期不同，按各自期次展示。")
    execution_evidence.record("operating_indicator.reports", [
        {key: row.get(key) for key in ("request_index", "symbol", "report_period", "report_version", "document_hash", "attempts", "status")}
        for row in rows
    ], label="分部经营报告版本与取数路径")
    return {"status": aggregate_status([row["status"] for row in rows]), "results": rows, "comparisons": compared}
