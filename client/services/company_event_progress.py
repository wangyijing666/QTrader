"""按可见公告回答同一批次的回购和现金分红事项。"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime
import re
from typing import Any

from pydantic import ValidationError

from client.services.company_event_contract import (
    CompanyEventInput, EVENT_FIELD_NAMES, EventField, EventRead, EventSelector, EventType, STAGE_NAMES,
)
from client.services.company_event_facts import collect_events
from client.services.company_event_sources import read_event_documents
from client.services.market_quote_time import BEIJING


def _search_start(request: CompanyEventInput, day: date) -> date:
    """用批次首披日或所问期间限定目录，否则起查近十二个月。"""
    selector = request.selector
    if selector is not None:
        if selector.first_disclosed_on is not None:
            return selector.first_disclosed_on
        if selector.period and (year := re.match(r"20\d{2}", selector.period)):
            return date(int(year[0]), 1, 1)
    previous_year = day.year - 1
    return date(previous_year, day.month, min(day.day, monthrange(previous_year, day.month)[1]))


def _select_events(events: list[dict[str, Any]], selector: EventSelector | None) -> list[dict[str, Any]]:
    """保留所指批次；只有用户明确说最近时才按对应公告日期排序。"""
    if selector is None:
        return events
    if selector.event_ref:
        events = [event for event in events if event["event_ref"] == selector.event_ref]
    if selector.first_disclosed_on:
        anchor = selector.first_disclosed_on.isoformat()
        events = [event for event in events if event.get("first_disclosed_date") == anchor]
    if selector.announcement_id:
        ident = "".join(selector.announcement_id.split())
        events = [event for event in events
                  if any("".join(str(item).split()) == ident for item in event.get("announcement_ids", ()))]
    if selector.period:
        events = [event for event in events if event.get("period") == selector.period]
    if selector.recency == "active":
        return [event for event in events if event.get("stage") == "in_progress"]
    if selector.recency in {"latest_round", "latest_disclosure"}:
        field = "first_disclosed_date" if selector.recency == "latest_round" else "latest_disclosed_date"
        if events and all(event.get(field) for event in events):
            last_day = max(event[field] for event in events)
            return [event for event in events if event[field] == last_day]
    return events


def _fetch_events(request: CompanyEventInput, cutoff: datetime) -> tuple[EventRead, list[dict[str, Any]]]:
    """按目录覆盖取证，命中更早的同批首次公告时定向补查。"""
    since = _search_start(request, cutoff.date())
    if since > cutoff.date():
        return EventRead((), (), (), True), []
    options = {
        "local_only": request.local_only,
        "explicit_cutoff": request.known_at is not None,
        "include_periodic": request.event_type == "buyback" and "disposal_status" in (request.fields or ()),
    }
    read = read_event_documents(request.symbol, request.event_type, since, cutoff, **options)
    events = _select_events(collect_events(request.event_type, read.documents, cutoff), request.selector)
    if len(events) != 1 or not (first := events[0].get("first_disclosed_date")):
        return read, events
    anchor = date.fromisoformat(first)
    if anchor >= since:
        return read, events
    extended = read_event_documents(request.symbol, request.event_type, anchor, cutoff, **options)
    # 有些来源只能提供其中一段目录。保留两次已核实的原文，按公告身份合并。
    documents = {(doc.article.upstream_id, doc.document_hash): doc for doc in read.documents + extended.documents}
    combined = EventRead(tuple(documents.values()), extended.coverage or read.coverage,
                         read.attempts + extended.attempts, extended.complete)
    return combined, _select_events(collect_events(request.event_type, combined.documents, cutoff), request.selector)


def query_company_event_progress(symbol: str, event_type: EventType, selector: dict[str, Any] | None = None,
                                 known_at: str | None = None, fields: list[EventField] | None = None,
                                 *, activity_month: str | None = None, local_only: bool = False) -> dict[str, Any]:
    """查询沪深 A 股一轮回购或一次现金分红在指定截止的正式公告进展。"""
    try:
        request = CompanyEventInput.model_validate({
            "symbol": symbol, "event_type": event_type, "selector": selector,
            "known_at": known_at, "fields": fields, "activity_month": activity_month, "local_only": local_only,
        })
    except (ValidationError, ValueError):
        return {"status": "invalid_request", "error": "请核对证券、事项类型、所问字段及披露截止。",
                "reason_code": "company_event_invalid_request"}
    cutoff = request.cutoff(datetime.now(BEIJING))
    read, events = _fetch_events(request, cutoff)
    base = {"symbol": request.symbol, "event_type": request.event_type, "share_class": "A 股",
            "known_at": cutoff.isoformat(), "coverage": list(read.coverage), "attempts": list(read.attempts)}
    if request.activity_month:
        base["activity_month"] = request.activity_month
    if not read.complete:
        coverage_gaps = ["公告目录或原文有缺口，后续进展尚不能完整核验。"]
    else:
        coverage_gaps = []
    if not events:
        return {**base, "status": "unavailable", "period": request.selector.period if request.selector else None,
                "facts": {}, "gaps": ["截至所问时点未核到可确认该事项的正式公告。", *coverage_gaps]}
    if len(events) > 1:
        candidates = [{key: event.get(key) for key in
                       ("event_ref", "title", "period", "first_disclosed_date", "latest_disclosed_date", "stage")}
                      for event in events]
        return {**base, "status": "ambiguous", "facts": {}, "candidates": candidates,
                "gaps": ["有多批事项符合条件，请确认其中一批。", *coverage_gaps]}
    event = events[0]
    evidence_fields = (event.get("monthly_snapshots", {}).get(request.activity_month, {})
                       if request.activity_month else event.get("facts", {}))
    fields = request.fields if request.fields is not None else list(evidence_fields)
    facts = {key: evidence_fields[key] for key in fields if key in evidence_fields}
    missing = [EVENT_FIELD_NAMES[key] for key in fields if key in EVENT_FIELD_NAMES and key not in facts]
    gaps = [*(event.get("gaps") or []), *coverage_gaps]
    if request.activity_month and not evidence_fields:
        gaps.append(f"尚未核到 {request.activity_month} 单月回购数据。")
    if missing:
        gaps.append("截至所问时点尚未核到：" + "、".join(missing) + "。")
    stage = event.get("stage")
    if stage not in STAGE_NAMES:
        gaps.append("当前公告不足以确认所问阶段。")
    value = {key: event.get(key) for key in
             ("event_ref", "title", "period", "first_disclosed_date", "latest_disclosed_date",
              "stage", "stage_date", "stage_evidence")}
    versions = {
        name: {key: item for key, item in event.get(name, {}).items() if request.fields is None or key in request.fields}
        for name in ("conflicts", "upcoming_facts") if not request.activity_month and event.get(name)
    }
    return {**base, **value, "stage_label": STAGE_NAMES.get(stage, "阶段待核验"),
            "status": "partial" if gaps else "ok", "facts": facts, "gaps": list(dict.fromkeys(gaps)),
            **({"stage_conflicts": event["stage_conflicts"]} if event.get("stage_conflicts") else {}),
            **{key: items for key, items in versions.items() if items}}
