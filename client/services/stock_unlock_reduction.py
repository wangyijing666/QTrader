"""按正式公开截止核验解禁批次和股东减持计划的实际进展。"""
from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unicodedata import normalize

from pymysql import MySQLError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from client.services.company_event_contract import EventDocument
from client.services.market_quote_time import BEIJING
from client.services.stock_unlock_reduction_contract import (
    FIELD_GROUPS, FIELD_NAMES, REDUCTION_FIELDS, STAGE_NAMES, UNLOCK_FIELDS, ShareTopic, ShareWindow,
    StockUnlockReductionInput,
)
from client.services.stock_unlock_reduction_facts import parse_share_disclosure
from client.services.stock_unlock_reduction_sources import _topics as disclosure_topics
from client.services.stock_unlock_reduction_sources import read_share_documents

_ACTUAL = frozenset(("actual_start", "actual_through", "actual_shares", "actual_ratio", "actual_amount",
                     "actual_methods", "price_min", "price_max", "holding_after", "holding_after_ratio"))


@dataclass(frozen=True)
class Filing:
    """带原文身份的单个公告事项，解析不能推断当前阶段。"""

    document: EventDocument
    parsed: dict[str, Any]

    @property
    def facts(self) -> dict[str, Any]:
        return self.parsed["facts"]

    @property
    def kind(self) -> str:
        return self.parsed["kind"]

    @property
    def number(self) -> str:
        return str(self.parsed.get("announcement_no") or "")

    @property
    def holder(self) -> str:
        return str(self.parsed.get("holder") or "")

    @property
    def evidence(self) -> dict[str, Any]:
        return self.parsed.get("evidence") or _document_evidence(self.document)

    @property
    def disclosed(self) -> date:
        return self.document.article.disclosure_date


def _now() -> datetime:
    return datetime.now(BEIJING)


def _visible(document: EventDocument, cutoff: datetime, explicit: bool) -> bool:
    """源侧先过滤再取文档，领域再次核对来源回执的公开上界。"""
    article = document.article
    if article.published_at:
        stamp = article.published_at
        stamp = stamp.replace(tzinfo=BEIJING) if stamp.tzinfo is None else stamp.astimezone(BEIJING)
        if stamp.time() != time.min:
            return stamp.date() == article.disclosure_date and stamp <= cutoff
    day = article.disclosure_date
    return day < cutoff.date() or day == cutoff.date() and (not explicit or cutoff.time() == time.max)


def _document_evidence(doc: EventDocument) -> dict[str, Any]:
    article = doc.article
    return {"source": article.source, "url": article.url, "title": article.title,
            "announcement_id": article.upstream_id, "disclosure_date": article.disclosure_date.isoformat(),
            "document_hash": doc.document_hash, "verification": doc.verification, "read_at": doc.read_at.isoformat()}


def _key(value: object) -> str:
    return re.sub(r"[\s()（）,，]+", "", normalize("NFKC", str(value or ""))).casefold()


def _fact(facts: dict[str, Any], field: str) -> Any:
    return (facts.get(field) or {}).get("value")


def _day(value: Any) -> date | None:
    return date.fromisoformat(str(value)) if value else None


def _names(item: Filing) -> set[str]:
    return {_key(value) for value in (item.holder, *(item.parsed.get("aliases") or ())) if value}


def _holder_match(query: str, item: Filing) -> bool:
    name = _key(query)
    role = item.parsed.get("role") or ""
    if query in {"控股股东", "实际控制人", "持股5%以上股东", "董监高"}:
        return any(_key(label).startswith(name) for label in re.split(r"[、/及]", role))
    return any(candidate.startswith(name) for candidate in _names(item))


def _partition(rows: list[Filing]) -> dict[tuple[str, str, str], list[Filing]]:
    """以首次公告或明确引用归批，避免不同股东或无出处的进展混入。"""
    groups: dict[tuple[str, str, str], list[Filing]] = defaultdict(list)
    index: dict[tuple[str, str], set[tuple[str, str, str]]] = defaultdict(set)
    plans = [record for record in rows if record.kind == "plan" and not record.parsed.get("correction")]
    for record in sorted(rows, key=lambda row: (_chronology(row), bool(row.parsed.get("replaces")))):
        topic = record.parsed["topic"]
        previous = record.parsed.get("replaces")
        matches = index.get((topic, str(previous)), set()) if previous else set()
        if record.holder:
            matches = {group for group in matches if not group[2] or any(
                _names(item) & _names(record) for item in groups[group]
            )}
        if len(matches) > 1 and not record.holder and record.parsed.get("unit_changes"):
            for group in sorted(matches):
                groups[group].append(record)
                if record.number:
                    index[topic, record.number].add(group)
            continue
        if len(matches) == 1:
            group = next(iter(matches))
        elif topic == "unlock":
            anchor = (_fact(record.facts, "registration_date") or record.parsed.get("issue_key")
                      or _fact(record.facts, "issue_key") or record.number
                      or record.document.article.upstream_id)
            group = (topic, str(anchor), "")
        else:
            reference = record.parsed.get("plan_no")
            started = _day(record.parsed.get("plan_disclosed_on"))
            found = {(plan.number, _key(plan.holder)) for plan in plans if _names(plan) & _names(record)
                     and (plan.number == reference if reference else started == plan.disclosed)}
            if len(found) == 1:
                anchor, holder = next(iter(found))
            else:
                anchor = reference or record.number or record.document.article.upstream_id
                holder = _key(record.holder)
            group = (topic, str(anchor), holder)
        groups[group].append(record)
        for number in (record.number, record.document.article.upstream_id):
            if number:
                index[topic, number].add(group)
    return groups


def _updated_facts(prior: Filing, update: Filing) -> dict[str, Any]:
    """只使用更正后的原文字段或按正式更正单位重读旧表值。"""
    facts = {**prior.facts, **update.facts}
    for field, change in (update.parsed.get("unit_changes") or {}).items():
        if field in update.facts or field not in prior.facts:
            continue
        old = prior.facts[field]
        raw = str(old.get("raw_value", "")).replace(",", "")
        new_unit = change.get("unit")
        if old.get("raw_unit") != change.get("previous_unit") or new_unit not in {"股", "万股"} or not re.fullmatch(
            r"\d+(?:\.\d+)?", raw
        ):
            facts.pop(field, None)
            continue
        converted = Decimal(raw) * (10000 if new_unit == "万股" else 1)
        if converted != converted.to_integral_value():
            facts.pop(field, None)
            continue
        facts[field] = {**old, "value": str(int(converted)), "unit": "股", "raw_unit": new_unit,
                        "evidence": [old["evidence"], change["evidence"]]}
    return facts


def _resolve_editions(rows: list[Filing]) -> tuple[list[Filing], list[str], list[dict[str, Any]]]:
    """应用有明确指向的更正，对同日无可核顺序的相冲突字段留缺。"""
    active: list[Filing] = []
    gaps: list[str] = []
    conflicts: list[dict[str, Any]] = []
    for row in rows:
        replaces = row.parsed.get("replaces")
        if row.parsed.get("correction") and replaces and row.kind != "withdrawal":
            matches = [prior for prior in active if replaces in (prior.number, prior.document.article.upstream_id,
                                                                  *(prior.parsed.get("revised") or ()))]
            if len(matches) == 1:
                prior = matches[0]
                content = {**prior.parsed, **row.parsed, "kind": prior.kind,
                           "holder": row.holder or prior.holder, "facts": _updated_facts(prior, row),
                           "revised": [*(prior.parsed.get("revised") or ()), replaces]}
                active.remove(prior)
                active.append(Filing(row.document, content))
                continue
            gaps.append("修订公告未能唯一定位受影响的正式版本，修订事实留待核对。")
            conflicts.append(row.evidence)
            continue
        active.append(row)
    same_day: dict[tuple[str, date], list[Filing]] = defaultdict(list)
    for row in active:
        if row.kind in {"listing", "plan", "result"}:
            same_day[row.kind, row.disclosed].append(row)
    for editions in same_day.values():
        if len(editions) < 2 or all(_chronology(row)[1] for row in editions) and len(
            {_chronology(row)[1] for row in editions}
        ) == len(editions):
            continue
        fields = {field for row in editions for field in row.facts}
        disputed = {field for field in fields if len({_key(_fact(row.facts, field)) for row in editions
                                                      if field in row.facts}) > 1}
        if not disputed:
            continue
        gaps.append("同一日的正式版本有冲突，暂无法确认适用版本，冲突字段留缺。")
        conflicts.extend(row.evidence for row in editions)
        for row in editions:
            cleaned = {field: value for field, value in row.facts.items() if field not in disputed}
            active[active.index(row)] = Filing(row.document, {**row.parsed, "facts": cleaned})
    return active, gaps, conflicts


def _issue_effective(rows: list[Filing], cutoff: datetime) -> tuple[str, Filing, dict[str, Any], list[str]]:
    """保留原始锁定量及正式获准上市量，按证据选择所用版本。"""
    locks = [row for row in rows if row.kind == "lockup"]
    approvals = [row for row in rows if row.kind != "lockup"]
    chosen = (approvals or locks)[-1]
    facts = {**(locks[-1].facts if locks else {}), **chosen.facts}
    gaps: list[str] = []
    if chosen.kind == "withdrawal":
        return "cancelled", chosen, locks[-1].facts if locks else {}, gaps
    if not approvals:
        return "lockup", chosen, facts, gaps
    if chosen.parsed.get("listing_confirmed"):
        return "listed_confirmed", chosen, facts, gaps
    listing = _day(_fact(facts, "listing_date"))
    return ("listing_due" if listing and listing <= cutoff.date() else "listing_scheduled"), chosen, facts, gaps


def _computed(value: int | Decimal, unit: str, rows: list[Filing], **details: Any) -> dict[str, Any]:
    """以十进制原值记录计算输入和所引公告。"""
    value = str(value) if isinstance(value, int) else format(value, "f")
    return {"value": value, "unit": unit, "raw_value": value, "raw_unit": unit,
            "evidence": [row.evidence for row in rows], **details}


def _segment(record: Filing) -> dict[str, Any]:
    return {"start": _fact(record.facts, "actual_start"), "end": _fact(record.facts, "actual_through"),
            "shares": str(_fact(record.facts, "actual_shares")), "methods": _fact(record.facts, "actual_methods"),
            "cumulative": bool(record.parsed.get("cumulative") or record.kind == "result"),
            **({"notice_received_on": record.facts["notice_received_on"]} if "notice_received_on" in record.facts else {}),
            "evidence": record.evidence, "disclosed_on": record.disclosed.isoformat()}


def _chronology(row: Filing) -> tuple[date, str]:
    stamp = row.document.article.published_at
    return row.disclosed, stamp.isoformat() if stamp and stamp.time() != time.min else ""


def _progress_totals(rows: list[Filing], gaps: list[str]) -> dict[str, Any]:
    """复算互不重叠的披露区间，累计披露覆盖的旧段无需重复相加。"""
    if not rows:
        return {}
    if len(rows) == 1:
        return {key: value for key, value in rows[0].facts.items() if key in _ACTUAL}
    segments = [(row, _segment(row)) for row in rows]
    if any(not item["start"] or not item["end"] for _, item in segments):
        gaps.append("部分进展缺少可核成交区间，累计股数留待确认。")
        return {}
    segments.sort(key=lambda pair: (pair[1]["start"], -date.fromisoformat(pair[1]["end"]).toordinal()))
    selected: list[tuple[Filing, dict[str, Any]]] = []
    for row, item in segments:
        if selected and selected[-1][1]["end"] >= item["start"]:
            _, prior = selected[-1]
            same_period = prior["start"] == item["start"] and prior["end"] == item["end"]
            if same_period and Decimal(str(prior["shares"])) == Decimal(str(item["shares"])):
                continue
            if not same_period and prior["cumulative"] and prior["end"] >= item["end"] and (
                Decimal(str(prior["shares"])) >= Decimal(str(item["shares"]))
            ):
                continue
            gaps.append("正式进展的成交区间重叠，尚未核到适用累计值。")
            return {}
        selected.append((row, item))
    picked = [row for row, _ in selected]
    if len(picked) == 1:
        return {key: value for key, value in picked[0].facts.items() if key in _ACTUAL}
    summary = {
        "actual_start": picked[0].facts["actual_start"], "actual_through": picked[-1].facts["actual_through"],
        "actual_shares": _computed(sum(int(item["shares"]) for _, item in selected), "股", picked,
                                    basis="disclosed_segments"),
    }
    if all(item["methods"] for _, item in selected):
        counts: dict[str, int] = defaultdict(int)
        for _, item in selected:
            for method, count in item["methods"].items():
                counts[method] += int(count)
        summary["actual_methods"] = {**summary["actual_shares"], "value": {key: str(value) for key, value in counts.items()}}
    if all("actual_amount" in row.facts for row in picked):
        summary["actual_amount"] = _computed(
            sum((Decimal(str(_fact(row.facts, "actual_amount"))) for row in picked), Decimal(0)), "元", picked)
    for key in ("holding_after", "holding_after_ratio"):
        if key in picked[-1].facts:
            summary[key] = picked[-1].facts[key]
    return summary


def _is_expired(end: date | None, cutoff: datetime) -> bool:
    return bool(end and (end < cutoff.date() or end == cutoff.date() and cutoff.time() == time.max))


def _limited_trade_window(window: ShareWindow, known: dict[str, Any], rows: list[Filing],
                          gaps: list[str]) -> dict[str, Any]:
    """指定子区间时只采用明确披露的对应成交段，禁止从全轮累计拆分。"""
    first, last = _day(_fact(known, "actual_start")), _day(_fact(known, "actual_through"))
    if first == window.start and last == window.end:
        return known
    matching = [row for row in rows if _day(_fact(row.facts, "actual_start")) == window.start and
                _day(_fact(row.facts, "actual_through")) == window.end]
    if matching:
        return _progress_totals(matching, gaps)
    inside = sorted((row for row in rows if (start := _day(_fact(row.facts, "actual_start"))) and
                     (end := _day(_fact(row.facts, "actual_through"))) and
                     window.start <= start <= end <= window.end),
                    key=lambda row: _fact(row.facts, "actual_start"))
    if (inside and _day(_fact(inside[0].facts, "actual_start")) == window.start and
            _day(_fact(inside[-1].facts, "actual_through")) == window.end and
            all(_day(_fact(right.facts, "actual_start")) <= _day(_fact(left.facts, "actual_through")) + timedelta(days=1)
                for left, right in zip(inside, inside[1:]))):
        combined = _progress_totals(inside, gaps)
        if combined:
            return combined
    if first and last:
        shares = _fact(known, "actual_shares")
        total = f"，该完整区间合计 {int(shares):,} 股" if shares is not None else ""
        gaps.append(f"所问子区间缺少正式成交明细，已核实的汇总区间为 {first} 至 {last}{total}。")
        return {key: known[key] for key in ("actual_start", "actual_through")}
    gaps.append("所问成交区间暂未核到可对账的正式明细。")
    return {}


def _reduction_effective(rows: list[Filing], cutoff: datetime, window: ShareWindow | None
                         ) -> tuple[str, Filing, dict[str, Any], list[dict[str, Any]], list[str]]:
    """先冻结计划，再单独选择有效成交与公布的收尾结果。"""
    plans = [row for row in rows if row.kind == "plan"]
    events = [row for row in rows if row.kind != "plan"]
    plan = plans[-1] if plans else None
    terminal = next((row for row in reversed(events) if row.kind in {"result", "withdrawal"}), None)
    progress = [row for row in events if row.kind == "progress" and "actual_shares" in row.facts
                and (through := _day(_fact(row.facts, "actual_through"))) and through <= cutoff.date()]
    stages = [row for row in events if row.kind == "progress"]
    chosen = terminal or (stages or plans or rows)[-1]
    gaps: list[str] = []
    facts = {key: value for key, value in (plan.facts if plan else {}).items()
             if key not in _ACTUAL and key != "remaining_shares"}
    for key in ("plan_shares", "plan_ratio", "plan_start", "plan_end", "plan_methods", "related_listing_date",
                "share_origin", "holding_before", "total_shares"):
        if key in chosen.facts and (key not in facts or chosen.parsed.get("correction")):
            facts[key] = chosen.facts[key]
    start = _day(_fact(facts, "plan_start"))
    end = _day(_fact(facts, "plan_end"))
    if terminal:
        reason = terminal.parsed.get("end_reason")
        stage = "cancelled" if terminal.kind == "withdrawal" else {
            "not_executed": "not_executed", "terminated": "terminated", "cancelled": "cancelled",
        }.get(reason, "completed")
        actual = {key: value for key, value in terminal.facts.items() if key in _ACTUAL}
        if "actual_shares" not in actual and stage == "completed":
            gaps.append("已核到结果公告，但全轮实际股数留待核对。")
        if stage in {"cancelled", "terminated"} and "actual_shares" not in actual and progress:
            actual = _progress_totals(progress, gaps)
            gaps.append("收尾公告未披露全轮累计，本次保留此前公开的成交统计。")
        if "remaining_shares" in terminal.facts:
            facts["remaining_shares"] = {**terminal.facts["remaining_shares"], "basis": "unused_on_close"}
    else:
        actual = _progress_totals(progress, gaps)
        if _is_expired(end, cutoff):
            stage = "expired_pending"
        elif progress:
            stage = "in_progress"
        elif start and cutoff.date() < start:
            stage = "planned"
        else:
            stage = "window_open" if plan and start else "in_progress" if stages else "planned"
        if stage in {"window_open", "expired_pending"}:
            gaps.append("截至所问时点尚未核到本轮结果公告。" if stage == "expired_pending"
                        else "目前可核对计划窗口，实际成交待进一步披露。")
        plan_cap, traded = _fact(facts, "plan_shares"), _fact(actual, "actual_shares")
        if stage == "in_progress" and plan_cap is not None and traded is not None and _fact(actual, "actual_through"):
            gap = int(plan_cap) - int(traded)
            if gap >= 0:
                facts["remaining_shares"] = _computed(
                    gap, "股", [*(progress or [chosen])], basis="disclosed_gap",
                    as_of=_fact(actual, "actual_through"), plan_limit=str(plan_cap), disclosed_shares=str(traded))
            else:
                gaps.append("本轮已披露成交与当前可核上限不一致，额度差额留缺。")
    if window and window.axis == "trade_period":
        actual = _limited_trade_window(window, actual, progress, gaps)
        facts.pop("remaining_shares", None)
    receipts = [_segment(row) for row in progress]
    if terminal and "actual_shares" in terminal.facts:
        receipts.append(_segment(terminal))
    return stage, chosen, {**facts, **actual}, receipts, gaps


def _assemble(symbol: str, key: tuple[str, str, str], rows: list[Filing], request: StockUnlockReductionInput,
              cutoff: datetime) -> dict[str, Any]:
    """生成可在聊天追问中引用的确定批次，保留公告与实际统计日期。"""
    topic = key[0]
    rows.sort(key=lambda row: (row.disclosed, bool(row.parsed.get("replaces")), _chronology(row)[1]))
    active, version_gaps, conflicts = _resolve_editions(rows)
    segments: list[dict[str, Any]] = []
    if not active:
        stage, chosen, facts, gaps = "pending_evidence", rows[-1], {}, []
    elif topic == "unlock":
        stage, chosen, facts, gaps = _issue_effective(active, cutoff)
    else:
        stage, chosen, facts, segments, gaps = _reduction_effective(active, cutoff, request.window)
    gaps.extend(version_gaps)
    initial = next((row for row in rows if row.kind in {"plan", "lockup"}), rows[0])
    first_day = initial.parsed.get("plan_disclosed_on") if initial.kind not in {"plan", "lockup"} else None
    public_days = [row.disclosed.isoformat() for row in rows]
    announcement_ids = sorted({item for row in rows for item in (row.number, row.document.article.upstream_id) if item})
    aliases = sorted({str(name) for row in rows for name in row.parsed.get("aliases") or () if name})
    stage_label = "届满，已披露结果" if chosen.parsed.get("end_reason") == "expired" and stage == "completed" else STAGE_NAMES[stage]
    return {"topic": topic, "event_ref": ":".join((symbol, *key)), "title": initial.document.article.title,
            "holder": initial.holder or chosen.holder or None, "aliases": aliases, "announcement_ids": announcement_ids,
            "announcement_number": initial.number or chosen.number,
            "first_disclosed_on": str(first_day or public_days[0]), "disclosed_on": chosen.disclosed.isoformat(),
            "stage": stage, "stage_label": stage_label, "facts": facts, "segments": segments, "gaps": gaps,
            **({"notice_received_on": chosen.facts["notice_received_on"]} if "notice_received_on" in chosen.facts else {}),
            "evidence": conflicts or chosen.evidence, "_rows": rows, "_public_days": public_days}


def _window_matches(row: dict[str, Any], window: ShareWindow | None) -> bool:
    if not window:
        return True
    facts = row["facts"]
    if window.axis == "listing_date" and row["topic"] == "unlock":
        planned = _day(_fact(facts, "listing_date"))
        return planned is None or window.start <= planned <= window.end
    if window.axis == "disclosed_on":
        return any(window.start <= date.fromisoformat(day) <= window.end for day in row["_public_days"])
    if window.axis in {"plan_window", "trade_period"} and row["topic"] == "reduction":
        first, last = _day(_fact(facts, "plan_start")), _day(_fact(facts, "plan_end"))
        return (first is None or first <= window.end) and (last is None or last >= window.start)
    return True


def _select(rows: list[dict[str, Any]], request: StockUnlockReductionInput, cutoff: datetime) -> list[dict[str, Any]]:
    """应用明确的股东、批次、日期轴和最近一轮等条件。"""
    selector = request.selector
    selected = []
    for row in rows:
        topic = row["topic"]
        if selector:
            if selector.event_ref and f":{topic}:" in selector.event_ref and selector.event_ref != row["event_ref"]:
                continue
            if selector.announcement_id and selector.announcement_id not in row["announcement_ids"]:
                continue
            if selector.first_disclosed_on and selector.first_disclosed_on.isoformat() != row["first_disclosed_on"]:
                continue
            if selector.holder and topic == "reduction" and not any(
                _holder_match(selector.holder, item) for item in row["_rows"]
            ):
                continue
        pinned = bool(selector and selector.event_ref == row["event_ref"])
        if (not pinned or row["stage"] != "lockup") and not _window_matches(row, request.window):
            continue
        selected.append(row)
    if not selector or selector.recency is None or selector.event_ref:
        return selected
    if selector.recency == "current":
        return [row for row in selected if row["stage"] in {
            "lockup", "listing_scheduled", "planned", "window_open", "in_progress",
        }]
    results = []
    for topic in request.topics:
        candidates = [row for row in selected if row["topic"] == topic]
        if selector.recency == "latest":
            start = (cutoff.date() - timedelta(days=90)).isoformat()
            if request.window is None:
                candidates = [row for row in candidates if row["disclosed_on"] >= start]
            if candidates:
                last = max(row["first_disclosed_on"] for row in candidates)
                results.extend(row for row in candidates if row["first_disclosed_on"] == last)
        elif topic == "unlock":
            last_day = (cutoff.date() + timedelta(days=365)).isoformat()
            scheduled = [(day, row) for row in candidates if (day := _fact(row["facts"], "listing_date")) and
                         cutoff.date().isoformat() <= day <= last_day]
            if scheduled:
                first = min(day for day, _ in scheduled)
                results.extend(row for day, row in scheduled if day == first)
            else:
                results.extend(row for row in candidates if row["stage"] == "lockup")
    return results


def _relationship(unlock: dict[str, Any], reduction: dict[str, Any]) -> dict[str, Any] | None:
    """以双方公告的明确业务日期、同一主体和首发前股份建立关联。"""
    before, after = unlock["facts"], reduction["facts"]
    listing = _fact(before, "listing_date")
    old_origin, new_origin = _fact(before, "share_origin"), _fact(after, "share_origin")
    names = {_key(row["name"]) for row in _fact(before, "holders") or []}
    names.add(_key(unlock["holder"]))
    if (not listing or listing != _fact(after, "related_listing_date") or not reduction["holder"] or
            _key(reduction["holder"]) not in names or not all(
                origin and re.search(r"首[次发]|IPO", origin, re.I) for origin in (old_origin, new_origin))):
        return None
    evidence = [item for source in (unlock["evidence"], after["related_listing_date"]["evidence"])
                for item in (source if isinstance(source, list) else [source])]
    return {"holder": reduction["holder"], "listing_date": listing, "share_origin": new_origin, "evidence": evidence}


def _trading_days() -> tuple[date, ...]:
    """只采用独立交易日历已校验的日期。"""
    from client.services.trading_calendar import get_calendar

    try:
        return get_calendar().verified_days().days
    except ValueError:
        return ()


def _first_plan_session(facts: dict[str, Any]) -> dict[str, Any] | None:
    """公告窗口有明确起止时，核对其中首个市场开市日。"""
    start, end = _day(_fact(facts, "plan_start")), _day(_fact(facts, "plan_end"))
    if not start or not end:
        return None
    days = _trading_days()
    if not days or not days[0] <= start <= min(end, days[-1]):
        return None
    first = days[bisect_left(days, start)]
    if first > end:
        return None
    return {"value": first.isoformat(), "unit": "日期", "raw_value": start.isoformat(), "raw_unit": "日期",
            "evidence": facts["plan_start"]["evidence"], "calendar_basis": "A股核验交易日历"}


def _add_float_ratio(symbol: str, row: dict[str, Any], request: StockUnlockReductionInput,
                     cutoff: datetime) -> None:
    """按可见日期与相同股类核验分母，保留真实分子分母。"""
    from client.services.stock_indicator_capital import capital_fields
    from client.services.stock_indicators import IndicatorGroup, QueryTime

    facts, gaps = row["facts"], row["gaps"]
    listing = _day(_fact(facts, "listing_date"))
    count_field = "listed_shares" if "listed_shares" in facts else "unlock_shares"
    released = _fact(facts, count_field)
    if not listing or released is None:
        gaps.append("尚无已核上市流通股数和日期，流通盘占比待核。")
        return
    basis = request.selector.float_basis if request.selector else None
    public_by = _now() if basis == "current" else cutoff
    anchor = public_by.date() if basis else listing
    day = None
    calendar = _trading_days()
    if calendar and calendar[0] < anchor <= calendar[-1]:
        end = bisect_right if basis and public_by.time() >= time(15) else bisect_left
        day = calendar[end(calendar, anchor) - 1]
    if day is None or day > public_by.date():
        caption = f"上市流通前一交易日 {day}" if day else "所需基准交易日"
        gaps.append(f"{caption} 的流通 A 股股本在所问截止内尚不可核，流通盘占比留缺。")
        return
    group = IndicatorGroup(symbols=[symbol], metrics=["float_shares"], time=QueryTime(mode="on_date", date=str(day)),
                           known_at=public_by.isoformat() if basis != "current" else None)
    try:
        point = capital_fields(group, symbol, ["float_shares"], public_by, request.local_only, None)["float_shares"]
    except (MySQLError, PoolTimeout):
        gaps.append(f"股本证据库暂不可用，{day} 的流通盘占比留缺。")
        return
    if (point.get("status") != "ok" or point.get("symbol") != symbol or point.get("trade_date") != str(day) or
            point.get("scope") != "上市流通 A 股" or not point.get("value")):
        gaps.append(f"暂未核到 {day} 可用的流通 A 股股本，流通盘占比留缺。")
        return
    amount = Decimal(str(released))
    base = Decimal(str(point["value"]))
    raw_ratio = amount * Decimal(100) / base
    display = str(raw_ratio.quantize(Decimal("0.0001")))
    facts["float_share_ratio"] = {"value": display, "unit": "%", "raw_value": str(raw_ratio),
                                  "raw_unit": "%", "basis_date": str(day), "numerator": str(released),
                                  "denominator": str(point["value"]), "denominator_evidence": point,
                                  "evidence": facts[count_field]["evidence"]}


def _public_result(row: dict[str, Any], request: StockUnlockReductionInput, cutoff: datetime) -> dict[str, Any]:
    """限制所问字段，保留必需的统计日期、证据和缺口。"""
    facts = row["facts"]
    requested = {field for group in request.fields or [] for field in FIELD_GROUPS.get(group, (group,))}
    if row["topic"] == "unlock":
        if "float_share_ratio" in requested:
            _add_float_ratio(request.symbol, row, request, cutoff)
            requested.add("total_share_ratio")
        holder = request.selector.holder if request.selector else None
        if holder and "holders" in requested and (holding := facts.get("holders")):
            named = [item for item in holding["value"] if _key(item["name"]).startswith(_key(holder))]
            if len(named) == 1:
                facts["holders"] = {**holding, "value": named, "raw_value": named}
            else:
                facts.pop("holders")
                row["gaps"].append("所问股东未能在本批明细中唯一匹配。")
        if row["stage"] == "lockup" and requested:
            requested.update(("issued_shares", "lock_months", "share_origin"))
            row["gaps"].append("截至所问时点尚未核到本批正式上市流通公告，上市日期和获准流通股数留缺。")
    elif requested:
        if "plan_first_trade_day" in requested:
            requested.update(("plan_start", "plan_end"))
            if first := _first_plan_session(facts):
                facts["plan_first_trade_day"] = first
        if row["stage"] == "expired_pending":
            requested.update(("actual_shares", "actual_through"))
        if "actual_shares" in requested or request.window and request.window.axis == "trade_period":
            requested.update(("actual_start", "actual_through"))
        if not requested.intersection({"actual_shares", "actual_start", "actual_through"}):
            row["segments"] = []
    relevant = UNLOCK_FIELDS if row["topic"] == "unlock" else REDUCTION_FIELDS
    missing = [field for field in requested & relevant if field not in facts and field in FIELD_NAMES]
    missing = set(missing) - {"float_share_ratio"}
    if row["stage"] == "lockup":
        missing -= {"listing_date", "unlock_shares"}
    for field in sorted(missing):
        row["gaps"].append(f"{FIELD_NAMES[field]}暂未在所问口径的正式资料中核到。")
    row["facts"] = {key: _wire_fact(key, value) for key, value in facts.items()
                    if key in relevant and (not requested or key in requested)}
    return {key: value for key, value in row.items() if not key.startswith("_")}


def _wire_fact(key: str, fact: dict[str, Any]) -> dict[str, Any]:
    """把股数和金额序列化为精确十进制文本，保留原文单位与取证。"""
    value = fact["value"]
    if isinstance(value, (int, Decimal)):
        value = str(value)
    elif key == "holders":
        value = [{name: str(item) if isinstance(item, (int, Decimal)) else item for name, item in row.items()}
                 for row in value]
    return {**fact, "value": value}


def query_stock_unlock_reduction(symbol: str, topics: list[ShareTopic], known_at: str | None = None,
                                 window: dict[str, Any] | None = None, selector: dict[str, Any] | None = None,
                                 fields: list[str] | None = None, *, local_only: bool = False) -> dict[str, Any]:
    """按历史公开截止查询沪深 A 股的解禁和股东减持正式公告。"""
    try:
        request = StockUnlockReductionInput(symbol=symbol, topics=topics, known_at=known_at, window=window,
                                            selector=selector, fields=fields, local_only=local_only)
    except ValueError as exc:
        return {"status": "invalid_request", "symbol": symbol, "results": [], "gaps": [f"查询条件无效。{exc}"]}

    now = _now()
    cutoff = request.cutoff(now)
    explicit = request.known_at is not None and (len(request.known_at) > 10 or cutoff.date() < now.date())
    since = min(cutoff.date(), request.window.start if request.window else cutoff.date()) - timedelta(days=365)
    if request.selector and request.selector.first_disclosed_on:
        since = min(since, request.selector.first_disclosed_on)
    read = read_share_documents(symbol, tuple(request.topics), since, cutoff,
                                local_only=local_only, explicit_cutoff=explicit)
    filings = [Filing(doc, item) for doc in read.documents if doc.article.code == symbol and
               _visible(doc, cutoff, explicit) and (not local_only or doc.read_at <= cutoff)
               for item in parse_share_disclosure(doc) if item["topic"] in request.topics]
    unsupported = [doc for doc in read.documents if doc.article.code == symbol and _visible(doc, cutoff, explicit)
                   and not any(row.document is doc for row in filings)]
    rows = [_assemble(symbol, key, word, request, cutoff) for key, word in _partition(filings).items()]
    selected = _select(rows, request, cutoff)
    selected.sort(key=lambda row: (request.topics.index(row["topic"]), row["first_disclosed_on"], row["event_ref"]))
    origin_links = [(unlocked, sold, relation) for unlocked in selected if unlocked["topic"] == "unlock"
                    for sold in selected if sold["topic"] == "reduction"
                    if (relation := _relationship(unlocked, sold))]
    relation = None
    if len(origin_links) == 1:
        unlocked, sold, relation = origin_links[0]
        if not (request.selector and request.selector.event_ref):
            selected = [unlocked, sold]
    first_by_topic = {topic: min(row["first_disclosed_on"] for row in selected if row["topic"] == topic)
                      for topic in {row["topic"] for row in selected}}
    unsupported = [doc for doc in unsupported if not selected or any(
        doc.article.disclosure_date.isoformat() >= first_by_topic[topic]
        for topic in disclosure_topics(doc.article) & first_by_topic.keys())]
    sources_complete = read.complete and not unsupported
    gaps = []
    if not read.complete:
        gaps.append("所查正式公告目录或正文覆盖不完整，尚缺的事项或字段暂无法确认。")
    if unsupported:
        gaps.append("部分已核公告正文未能提取可确认的事实，口径留缺。")
    notices = [{"source": article.source, "announcement_id": article.upstream_id, "title": article.title,
                "url": article.url, "disclosure_date": article.disclosure_date.isoformat()}
               for article in getattr(read, "notices", ()) if not any(
                   row.document.article.title == article.title and row.disclosed == article.disclosure_date for row in filings)
               and (not selected or any(article.disclosure_date.isoformat() >= first_by_topic[topic]
                                        for topic in disclosure_topics(article) & first_by_topic.keys()))]
    known_at_display = cutoff.isoformat() if cutoff == now else request.known_at
    reply = {"symbol": symbol, "known_at": known_at_display, "results": [], "candidates": [],
             "relationship": relation, "coverage": list(read.coverage), "attempts": list(read.attempts),
             "notices": notices, "leads": list(getattr(read, "leads", ())), "gaps": gaps}
    if not selected:
        return {**reply, "status": "no_event" if sources_complete else "unavailable"}
    if any(sum(row["topic"] == topic for row in selected) > 1 for topic in request.topics):
        keys = {"event_ref", "title", "holder", "topic", "first_disclosed_on", "announcement_number", "evidence"}
        reply["candidates"] = [{key: value for key, value in row.items() if key in keys} for row in selected]
        return {**reply, "status": "ambiguous"}
    results = [_public_result(row, request, cutoff) for row in selected]
    if set(request.topics) != {row["topic"] for row in results}:
        gaps.append("另一类事项在所查范围内未核到匹配事实。")
    if len(request.topics) == 2 and not relation and len(results) == 2:
        gaps.append("尚未核到足以关联两项披露的同一股东与股份来源证据。")
    return {**reply, "status": "partial" if gaps or any(row["gaps"] for row in results) else "ok", "results": results}
