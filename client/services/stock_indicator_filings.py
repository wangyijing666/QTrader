"""按证券、披露日和报告期核验公司公告与财务读数。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from math import isfinite
import re
from typing import Any

from pymysql import MySQLError

from client.services.db_pool import execute_query
from client.services.financial_storage import query_stock_financial
from client.services.market_disclosure_sources import fetch_disclosures
from client.services.market_read_budget import MarketReadError
from client.services.plan_disclosures import _REPORT_END, _REPORT_TITLE, lookup_disclosure_index
from client.services.report_dates import BEIJING
from client.services.stock_indicators import FINANCIAL, IndicatorGroup, gap, summarize, unit_for


def archive_index(symbol: str, first: date, end: date, cutoff: datetime) -> list[dict[str, Any]]:
    """按证券关联读取本地公告，保留实际原文地址和披露精度。"""
    rows = execute_query("""SELECT d.title,d.disclosure_date,d.published_at,d.url
        FROM trade_disclosure_document d JOIN trade_disclosure_reference r ON d.document_hash=r.document_hash
        WHERE r.stock_code=%s AND d.disclosure_date BETWEEN %s AND %s AND d.received_at<=%s
        ORDER BY d.disclosure_date DESC""", (symbol, first, end, cutoff.replace(tzinfo=None)))
    return [{"title": r["title"], "date": str(r["disclosure_date"]), "published_at": r["published_at"],
             "url": r["url"]} for r in rows]


def visible(item: dict[str, Any], cutoff: datetime) -> bool:
    """只有日期精度的同日公告，到当地日终才可用于历史回看。"""
    day = date.fromisoformat(item["date"])
    if day != cutoff.date():
        return day < cutoff.date()
    stamp = item.get("published_at")
    if isinstance(stamp, str) and len(stamp) > 10:
        stamp = datetime.fromisoformat(stamp)
    if not isinstance(stamp, datetime):
        return cutoff.time() >= time(23, 59, 59)
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=BEIJING)) <= cutoff


def announcement_list(group: IndicatorGroup, symbol: str, cutoff: datetime, local: bool) -> dict[str, Any]:
    """明确区分完整分页的空列表、本地索引缺口和来源故障。"""
    q = group.time
    source = "本地公告索引" if local else "巨潮资讯"
    if q.axis not in (None, "published_date") or q.mode not in {"latest", "on_date", "range"}:
        return gap("公告索引只按披露日期查询，其他日期需要对应公告正文", "unsupported", source=source)
    end = min(date.fromisoformat(q.date or q.end) if q.date or q.end else cutoff.date(), cutoff.date())
    start = date.fromisoformat(q.start or q.date) if q.start or q.date else end - timedelta(days=29)
    coverage = {"start": str(start), "end": str(end), "complete": False}
    meta = {"source": source, "as_of": str(end), "evidence_ref": f"{source}/{symbol}/{start}/{end}", "coverage": coverage}
    if start > end:
        return gap("所问公告日期晚于可见时点", **meta)
    try:
        if local:
            items, complete = archive_index(symbol, start, end, cutoff), False
        else:
            documents, complete = fetch_disclosures("cninfo", symbol, start, end)
            if any(d.code != symbol for d in documents):
                return gap("公告索引返回了其他证券的记录，无法证明所问证券的覆盖", reason_code="disclosure_payload_invalid", **meta)
            items = [{"title": d.title, "url": d.url, "date": str(d.disclosure_date), "published_at": d.published_at}
                     for d in documents if d.code == symbol]
    except (MarketReadError, MySQLError, ValueError, OSError) as error:
        return gap("公告源未完成查询，无法证实已覆盖所问区间", reason_code=getattr(error, "reason", "disclosure_source_unavailable"), **meta)
    types = {"dividend": r"分红|权益分派|利润分配", "unlock": r"解除限售|限售股.*流通", "meeting_notice": r"股东(?:大)?会.*通知",
             "meeting_resolution": r"股东(?:大)?会.*决议"}
    hits = {}
    for item in items:
        if not visible(item, cutoff):
            complete = False
            continue
        title = item["title"]
        report = _REPORT_TITLE.search(title)
        if group.event_type == "regular_report" and not report:
            continue
        if group.event_type in types and not re.search(types[group.event_type], title):
            continue
        if group.event_ref and group.event_ref != item["url"]:
            continue
        if group.stage:
            complete = False
            continue
        stamp = item.get("published_at")
        hits[item["url"]] = {"title": title, "url": item["url"], "date": item["date"], "event_date": item["date"],
                             "event_ref": item["url"], "evidence_ref": item["url"], "date_axis": "published_date",
                             "source": source, "published_at": stamp.isoformat() if stamp else item["date"],
                             "time_precision": "datetime" if stamp else "date",
                             **({"report_period": f"{report[1]}-{_REPORT_END[report[2]]}"} if report else {})}
    coverage["complete"] = complete and not (group.stage or group.event_type in types)
    values = sorted(hits.values(), key=lambda r: (r["date"], r["url"]), reverse=True)
    if not values and not coverage["complete"]:
        return gap("未证实全区间及所问事件类型的完整覆盖", **meta)
    return {"status": ("ok" if values else "no_event") if coverage["complete"] else "partial",
            "value": values, **meta, **({} if coverage["complete"] else {"reason": "只能核实列出的公告，覆盖不完整"})}


def report_result(group: IndicatorGroup, metric: str, points: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """单期取一个值，多期逐项保留各期的来源、状态和缺口。"""
    if group.time.mode != "last_n_reports":
        return points[0]
    wanted = group.time.n
    state = summarize(points)
    if state == "ok" and len(points) < wanted:
        state = "partial"
    return {"status": state, "value": points if state != "unavailable" else None,
            "unit": unit_for(metric), "source": source, "evidence_ref": points[0].get("evidence_ref"),
            "as_of": points[0].get("as_of"), "coverage": {"expected": wanted, "available": sum(p["status"] == "ok" for p in points)},
            **({"reason": "所问报告期的原值、口径或披露证据不完整"} if state != "ok" else {})}


def source_records(group: IndicatorGroup, symbol: str, metrics: list[str], records: list[dict[str, Any]],
                   cutoff: datetime) -> dict[str, dict[str, Any]]:
    """只证明财务库在何时保存了哪一列，保留来源精度和版本。"""
    records = [r for r in records if r["report_date"] <= cutoff.date().isoformat()
               and (not group.time.end_date or r["report_date"] == group.time.end_date)]
    result = {}
    for metric in metrics:
        column = FINANCIAL[metric]
        points = []
        for row in records[:group.time.n or 1]:
            period = row["report_date"]
            version = row.get("fetched_at")
            ref = f"trade_stock_financial/{symbol}/{period}/{column}"
            meta = {"financial_basis": "source_record", "report_scope": None, "report_period": period,
                    "report_type": row.get("report_type"), "published_at": None, "as_of": version, "data_version": version,
                    "source": "MySQL 财务库", "data_source": row.get("data_source"), "evidence_ref": ref,
                    "source_field": column, "unit": unit_for(metric)}
            if version:
                stamp = datetime.fromisoformat(version)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=BEIJING)
            if (group.known_at and not version) or (version and stamp > cutoff):
                points.append(gap("所问时点未取得可见的财务库版本", **meta))
            elif type(value := row.get(column)) not in (int, float) or not isfinite(value):
                points.append(gap("财务库该字段缺少有效原值", **meta))
            else:
                points.append({"status": "ok", "value": value, **meta})
        result[metric] = (report_result(group, metric, points, "MySQL 财务库") if points
                          else gap("所问时点和报告期没有可见的财务库记录", source="MySQL 财务库", source_field=column))
        result[metric]["financial_basis"] = "source_record"
    return result


def report_index(symbol: str, dates: set[date], cutoff: datetime, local: bool) -> list[dict[str, Any]]:
    """按证券取得报告版本。仅有日期的披露在当日收盘估值中不可见。"""
    from client.services.stock_indicator_statements import stored_filings

    versions = {}
    for day in sorted(dates):
        if local:
            start = day - timedelta(days=450)
            items = archive_index(symbol, start, day, cutoff) + stored_filings(symbol, start, day, cutoff)
        else:
            response = lookup_disclosure_index(symbol, day, regular_reports=True)
            items = (response.get("data") or {}).get("items", [])
        for item in items:
            match = _REPORT_TITLE.search(item["title"])
            if not match:
                continue
            period = str(item.get("report_period") or f"{match[1]}-{_REPORT_END[match[2]]}")
            item = {**item, "report_period": period, "date": str(item["date"])}
            if period <= item["date"] and visible(item, cutoff):
                versions[item["url"]] = item
    return list(versions.values())


def visible_reports(items: list[dict[str, Any]], cutoff: datetime) -> dict[str, dict[str, Any]]:
    """选择各报告期在指定时点的最后版本；同日不明顺序的不同文件保留歧义。"""
    filings: dict[str, dict[str, Any]] = {}
    for item in items:
        period = item["report_period"]
        if not visible(item, cutoff):
            continue
        previous = filings.get(period)
        if not previous or item["date"] > previous["date"]:
            filings[period] = item
        elif item["date"] == previous["date"] and item["url"] != previous["url"]:
            filings[period] = {**item, "conflict": True}
    return filings


def financial_fields(group: IndicatorGroup, symbol: str, metrics: list[str], cutoff: datetime, local: bool) -> dict[str, dict[str, Any]]:
    """先核对公开报告，再按期读取同股同期间的财务原值和采集版本。"""
    from client.services.stock_indicator_finance_math import STRICT, financial_point
    from client.services.stock_indicator_statements import original_facts

    query = group.time
    source = "MySQL 财务库及公告索引"
    def missing(reason: str) -> dict[str, dict[str, Any]]:
        return {m: gap(reason, source=source, report_period=query.end_date) for m in metrics}

    if query.mode not in {"latest", "report_period", "last_n_reports"}:
        return missing("财报需指定报告期、最近一期或最近若干期")
    if group.report_scope not in {None, "合并", "合并报表", "consolidated"}:
        return missing("财务库无法核实所问的报表范围")
    explicit = query.end_date
    wanted = query.n or 1
    try:
        query_options = {"recorded_by": cutoff} if group.financial_basis == "source_record" and group.known_at else {}
        need_storage = group.financial_basis == "source_record" or bool(set(metrics) - STRICT)
        records = (query_stock_financial(symbol, report_type=query.report_type or "", report_period=explicit or "",
                                         include_provenance=True, **query_options)["items"] if need_storage else [])
        records = [r for r in records if r.get("stock_code") == symbol]
        if group.financial_basis == "source_record":
            return source_records(group, symbol, metrics, records, cutoff)
        # 每个年度的定期报告索引至多五项。按不同年份分查才能核对按季筛选的多期序列。
        dates = {cutoff.date()}
        if not need_storage and query.mode == "last_n_reports":
            spacing = 365 if query.report_type else 92
            dates.update(cutoff.date() - timedelta(days=i * spacing) for i in range(1, wanted))
        for row in records[:wanted]:
            if row.get("report_date"):
                dates.add(min(cutoff.date(), date.fromisoformat(row["report_date"]) + timedelta(days=145)))
        if explicit:
            dates.add(min(cutoff.date(), date.fromisoformat(explicit) + timedelta(days=145)))
        filings = visible_reports(report_index(symbol, dates, cutoff, local), cutoff)
        suffix = {"Q1": "03-31", "Q2": "06-30", "Q3": "09-30", "Q4": "12-31"}.get(query.report_type)
        periods = [explicit] if explicit else sorted((p for p in filings if not suffix or p.endswith(suffix)), reverse=True)[:wanted]
        if not periods:
            return missing("没有取得截止时已公开、报告期可核实的定期报告")
        by_period = {r["report_date"]: r for r in records}
        numeric = {}
        for period in periods:
            filing = filings.get(period)
            if not filing:
                continue
            row = by_period.get(period)
            if need_storage and not row and not local and not group.known_at:
                from client.tools.deps import _get_source
                reader = getattr(_get_source(), "read_financial_period", None)
                if reader:
                    rows = reader(symbol, period)
                    row = next((r for r in rows if r.get("stock_code") == symbol and r.get("report_date") == period), None)
                    if row:
                        row = {**row, "data_source": "QMT 原始财务指标"}
            if row:
                numeric[period] = row
    except (MySQLError, MarketReadError, ConnectionError, OSError, ValueError, RuntimeError) as error:
        return missing(f"财务原值或报告索引读取失败（{error}）")
    result = {}
    originals = ({p: original_facts(symbol, p, filings.get(p, {}), cutoff, local) for p in periods}
                 if set(metrics) & STRICT else {})
    for metric in metrics:
        points = []
        for period in periods:
            if metric in STRICT:
                points.append(financial_point(metric, period, originals[period], group.roa_basis))
                continue
            filing = filings.get(period, {})
            row = numeric.get(period, {})
            observed = row.get("fetched_at")
            meta = {"unit": unit_for(metric), "report_period": period, "report_scope": "合并报表", "report_type": row.get("report_type"),
                    "published_at": filing.get("date"), "time_precision": "date", "as_of": filing.get("date"),
                    "source": row.get("data_source") or source, "evidence_ref": filing.get("url"),
                    "source_field": FINANCIAL[metric], "data_version": observed}
            value = row.get(FINANCIAL[metric])
            if not filing or not row or value is None or not isfinite(value):
                point = gap("该期缺可核实的披露索引或指定财务原值", **meta)
            elif group.known_at and (not observed or datetime.fromisoformat(observed).replace(tzinfo=BEIJING) > cutoff):
                point = gap("库内财务版本无法证明在所问历史时点已经可见", **meta)
            else:
                point = {"status": "ok", "value": value, **meta}
            points.append(point)
        result[metric] = report_result(group, metric, points, source)
    return result
