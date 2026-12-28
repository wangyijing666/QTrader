"""机构调研的历史选版、查询与原文证据交付。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict
from datetime import date, datetime, time
import re
from typing import Any

from client.services.company_event_contract import EventDocument
from client.services.company_ir_contract import CompanyIrInput, IrActivityRef, IrField, IrRecency, IrType, IrView
from client.services.company_ir_facts import (
    IRActivity, IRExchange, compare_ir_topics, match_ir_institution, match_ir_topic, parse_ir_document,
)
from client.services.company_ir_sources import ir_public_boundary, ir_visible, read_ir_documents
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING

_COMPLETE_LIST = {"named", "attachment"}
_NUMBER = re.compile(r"\d[\d,.，]*(?:多)?(?:万|亿|%|％)")
_NOTICE_DAY = re.compile(r"(?P<year>20\d{2})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日")
_NOTICE_TIME = re.compile(
    r"(?:活动|会议|召开|交流)(?:日期|时间)[:：]?"
    r"(?P<day>20\d{2}年\d{1,2}月\d{1,2}日)(?:[（(][^()（）]{1,12}[）)])?"
    r"(?:上午|下午|晚上)?(?P<start>\d{1,2}[:：]\d{2})?"
    r"(?:[-－—–~～至到](?P<end>\d{1,2}[:：]\d{2}))?"
)


def _now() -> datetime:
    return datetime.now(BEIJING)


def _iso(value: date | time | None) -> str | None:
    return value.isoformat() if value is not None else None


def _observed(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=BEIJING)
    return value


def _visible(article: Disclosure, request: CompanyIrInput, cutoff: datetime, explicit: bool,
             observed_at: datetime | None = None) -> bool:
    archived = _observed(getattr(article, "archived_at", None))
    return (article.code == request.symbol
            and (not request.local_only or (archived is not None and archived <= cutoff))
            and ir_visible(article, cutoff, explicit_cutoff=explicit,
                           observed_at=_observed(getattr(article, "observed_at", None)) or observed_at))


def _order(activity: IRActivity) -> tuple[date, time, datetime, str]:
    return (activity.end_date or activity.start_date or date.min, activity.end_time or time.min,
            ir_public_boundary(activity.document.article), activity.activity_id)


def _within(activity: IRActivity, start: date, end: date) -> bool:
    return bool(activity.start_date and activity.start_date <= end
                and (activity.end_date or activity.start_date) >= start)


def _matches(activity: IRActivity, ref: IrActivityRef) -> bool:
    days = ref.days()
    return ((not ref.activity_id or activity.activity_id == ref.activity_id)
            and (not ref.event_type or ref.event_type in activity.event_types)
            and (not days or _within(activity, *days)))


def _search_dates(request: CompanyIrInput, cutoff: datetime) -> tuple[date, date]:
    """区分业务窗口和取证起点。给排期保留活动开始前的公告检索范围。"""
    default_start = date.fromordinal(max(1, cutoff.date().toordinal() - 89))
    anchors = []
    for ref in request.activity_refs or ():
        if days := ref.days():
            anchors.append(days[0])
        elif ref.activity_id and re.fullmatch(r"20[0-9]{2}-[0-9]{1,6}", ref.activity_id):
            anchors.append(date(int(ref.activity_id[:4]), 1, 1))
    if request.window:
        anchors.append(request.window.start)
    if not anchors or request.recency == "previous" or (request.view == "compare"
                                                        and len(request.activity_refs or ()) == 1):
        anchors.append(default_start)
    start = min(anchors)
    search_start = start
    if request.view != "compare" and (request.activity_refs or request.window):
        search_start = date.fromordinal(max(1, start.toordinal() - 7))
    return start, search_start


def _version_kind(article: Disclosure) -> str:
    declared = getattr(article, "variant", "record")
    if declared in {"amendment", "withdrawal"}:
        return declared
    if re.search(r"撤回|取消披露|撤销", article.title):
        return "withdrawal"
    if re.search(r"更正|修订|更新|补充", article.title):
        return "amendment"
    return "record"


def _version_links(record: Disclosure, activity: IRActivity) -> bool:
    article = activity.document.article
    linked_id = getattr(record, "linked_id", None)
    return bool(linked_id and (linked_id == activity.activity_id
                               or linked_id == f"{article.source}:{article.upstream_id}"
                               or (record.source == article.source and linked_id == article.upstream_id)))


def _edition_rows(activities: Iterable[IRActivity], records: tuple[Disclosure, ...]
                  ) -> tuple[list[IRActivity], list[Disclosure], list[str]]:
    """只采用可验证的同版路径或可识别的后来版本，保留版本冲突。"""
    groups: dict[str, list[IRActivity]] = defaultdict(list)
    for activity in activities:
        groups[activity.activity_id].append(activity)

    selected = []
    version_records: list[Disclosure] = []
    gaps = []
    for identity, group in groups.items():
        editions: list[IRActivity] = []
        for activity in sorted(group, key=lambda item: ir_public_boundary(item.document.article)):
            if not any(activity.document.document_hash == prior.document.document_hash
                       or activity.document.pages == prior.document.pages for prior in editions):
                editions.append(activity)
        current = editions[-1]
        article = current.document.article
        verified = {(row.document.article.source, row.document.article.upstream_id) for row in group}
        blockers = [record for record in records if ir_public_boundary(record) >= ir_public_boundary(article)
                    and any(_version_links(record, row) for row in group)
                    and (_version_kind(record) == "withdrawal" or (_version_kind(record) == "amendment"
                         and (record.source, record.upstream_id) not in verified))]
        if blockers:
            gaps.append(f"活动 {identity} 有已公开的撤回或修订，适用正文暂缺。")
        elif len(editions) > 1 and (_version_kind(article) != "amendment" or
                                   ir_public_boundary(article) <= ir_public_boundary(editions[-2].document.article)):
            gaps.append(f"活动 {identity} 有不同正文，适用版本暂无法确认。")
        elif _version_kind(article) != "withdrawal":
            selected.append(current)
        else:
            gaps.append(f"活动 {identity} 的原记录已有正式撤回。")
        if current not in selected:
            version_records.extend(blockers or [row.document.article for row in editions])
    return sorted(selected, key=_order, reverse=True), version_records, gaps


def _evidence(article: Disclosure, document: EventDocument | None = None) -> dict[str, Any]:
    published = _observed(article.published_at)
    observed = _observed(getattr(article, "observed_at", None))
    archived = _observed(getattr(article, "archived_at", None))
    return {
        "source": article.source, "announcement_id": article.upstream_id, "title": article.title,
        "url": article.url, "disclosure_date": _iso(article.disclosure_date), "published_at": _iso(published),
        "precision": getattr(article, "precision", None) or ("second" if published else "date"),
        "directory_url": getattr(article, "directory_url", None), "actual_url": getattr(article, "actual_url", None),
        "archived_at": _iso(archived), "read_at": _iso(_observed(document.read_at) if document else observed),
        "sha256": document.document_hash if document else None,
        "verification": document.verification if document else "official_catalog",
    }


def _notice(item: Disclosure, document: EventDocument | None) -> dict[str, Any]:
    entry = _evidence(item, document)
    for number, page in enumerate(document.pages if document else (), 1):
        match = _NOTICE_TIME.search(re.sub(r"\s+", "", page))
        if match and (day := _NOTICE_DAY.fullmatch(match["day"])):
            entry.update(schedule={"date": date(int(day["year"]), int(day["month"]), int(day["day"])).isoformat(),
                                   "start_time": match["start"], "end_time": match["end"], "pages": [number]})
            break
    return entry


def _option(activity: IRActivity) -> dict[str, Any]:
    return {"activity_id": activity.activity_id, "title": activity.document.article.title,
            "date": _iso(activity.start_date), "end_date": _iso(activity.end_date),
            "event_type": next(iter(activity.event_types), None), "evidence": _evidence(activity.document.article,
                                                                                       activity.document)}


def _public_row(activity: IRActivity, request: CompanyIrInput) -> dict[str, Any]:
    fields = set(request.fields or (("schedule", "hosts", "participants") if request.view == "list"
                                    else ("schedule", "hosts", "participants", "qas", "opening")
                                    if request.view == "detail" and not request.topic else ("qas", "opening")))
    passages = match_ir_topic(activity, request.topic, tuple(fields)) if fields & {"qas", "opening", "quote"} else ()
    questions = [part for part in passages if isinstance(part, IRExchange)]
    opening = [part for part in passages if not isinstance(part, IRExchange)]
    people_requested = "participants" in fields or request.institution is not None
    people = (match_ir_institution(activity, request.institution) if request.institution
              else activity.participants) if people_requested else ()
    complete = activity.participant_scope in _COMPLETE_LIST
    people_count = (len({p.name for p in activity.participants if p.kind == "institution"})
                    if people_requested and complete and all(p.kind in {"institution", "person"}
                                                             for p in activity.participants) else None)
    confirmed = bool(people) if people or complete else None
    gaps = []
    if "schedule" in fields and not activity.start_date:
        gaps.append("活动时间在可读原文中未核实。")
    if "hosts" in fields and not activity.hosts:
        gaps.append("公司接待人员在可读原文中未核实。")
    if people_requested and not complete:
        gaps.append("原文的参加方信息有限，具体机构名单只能按已披露范围核对。")
    if fields & {"qas", "opening", "quote"} and not passages:
        gaps.append("该场可读记录中未核到所问的公司答复或说明。")

    # 留存仅出现在投资者提问中的数字及其原文页。
    question_only = []
    for item in questions:
        if item.question:
            question = re.sub(r"[\s,，]+", "", item.question.text)
            answer = re.sub(r"[\s,，]+", "", item.answer.text)
            missing = set(_NUMBER.findall(question)) - set(_NUMBER.findall(answer))
            if missing:
                question_only.append({"number": item.number, "values": sorted(missing), "pages": item.question.pages})
    return {
        **_option(activity), "start_time": _iso(activity.start_time), "end_time": _iso(activity.end_time),
        "event_types": activity.event_types, "reported_types": activity.reported_types,
        "time_pages": activity.time_pages, "type_pages": activity.type_pages,
        "hosts": [asdict(p) for p in activity.hosts] if "hosts" in fields else [],
        "participants": [asdict(p) for p in people],
        "participant_scope": activity.participant_scope if people_requested else None,
        "institution_count": people_count,
        "institution_match_confirmed": confirmed if request.institution else None,
        "qas": [asdict(item) for item in questions], "opening": [asdict(item) for item in opening],
        "question_only": question_only, "gaps": gaps,
    }


def _comparison_neighbor(anchor: IRActivity, candidates: list[IRActivity], topic: str | None) -> IRActivity | None:
    """优先采用此前最近一份可对齐口径的答复，保留较近的异口径证据供解释。"""
    earlier = [item for item in candidates if _order(item) < _order(anchor)]
    if not topic:
        return next(iter(earlier), None)
    return next((item for item in earlier if compare_ir_topics(item, anchor, topic)["status"]
                 not in {"different_scope", "insufficient"}), next(iter(earlier), None))


def _ranked_selection(activities: list[IRActivity], request: CompanyIrInput
                      ) -> tuple[list[IRActivity], list[IRActivity]]:
    """消费用户指认的场次。自选最近时优先有相关材料的记录。"""
    refs = request.activity_refs or ()
    fields = tuple(field for field in request.fields or () if field in {"qas", "opening"})
    matched = [row for row in activities if not request.topic or match_ir_topic(row, request.topic, fields)]
    if request.view == "list" and not refs:
        relevant = matched
        if request.institution:
            relevant = [row for row in relevant if match_ir_institution(row, request.institution)
                        or row.participant_scope not in _COMPLETE_LIST]
        return relevant, []
    if request.view == "compare" and not refs:
        if matched and (earlier := _comparison_neighbor(matched[0], matched[1:], request.topic)):
            return [matched[0], earlier], []
        return matched[:1], []
    if not refs:
        return matched[:1], []
    selected: list[IRActivity] = []
    for ref in refs:
        candidates = [row for row in activities if _matches(row, ref)]
        if len(candidates) > 1:
            return [], candidates
        if candidates and candidates[0] not in selected:
            selected.append(candidates[0])
    if len(refs) == 1 and selected and (request.view == "compare" or request.recency == "previous"):
        anchor = selected[0]
        earlier = (_comparison_neighbor(anchor, matched, request.topic) if request.view == "compare"
                   else next((row for row in matched if _order(row) < _order(anchor)), None))
        selected = ([anchor] if request.view == "compare" else []) + ([earlier] if earlier else [])
    return selected, []


def _in_query_window(row: IRActivity, request: CompanyIrInput, start: date, cutoff: datetime) -> bool:
    if request.event_types and not set(row.event_types).intersection(request.event_types):
        return False
    if request.window:
        window = request.window
        if window.axis == "published_on":
            return window.start <= row.document.article.disclosure_date <= window.end
        return _within(row, window.start, window.end)
    return bool(request.activity_refs or not row.start_date or _within(row, start, cutoff.date()))


def _in_record_window(record: Disclosure, request: CompanyIrInput) -> bool:
    if request.window and request.window.axis == "published_on":
        return request.window.start <= record.disclosure_date <= request.window.end
    return True


def query_company_ir_activity(
    symbol: str, view: IrView, known_at: str | None = None, window: dict[str, Any] | None = None,
    event_types: list[IrType] | None = None, activity_refs: list[dict[str, Any]] | None = None,
    topic: str | None = None, institution: str | None = None, fields: list[IrField] | None = None,
    recency: IrRecency | None = None, *, local_only: bool = False,
) -> dict[str, Any]:
    """按资料公开截止查询正式调研记录，并提供同一主题的前后证据。"""
    result: dict[str, Any] = {
        "symbol": symbol, "view": view, "known_at": known_at, "rows": [], "options": [], "notices": [],
        "records": [], "attempts": [], "coverage": [], "gaps": [], "comparison": None,
    }
    try:
        request = CompanyIrInput.model_validate({
            "symbol": symbol, "view": view, "known_at": known_at, "window": window, "event_types": event_types,
            "activity_refs": activity_refs, "topic": topic, "institution": institution, "fields": fields,
            "recency": recency, "local_only": local_only,
        })
    except ValueError as exc:
        return {**result, "status": "invalid_request", "error": str(exc)}
    now = _now()
    cutoff = request.cutoff(now)
    explicit = local_only or bool(known_at and (len(known_at) > 10 or cutoff.date() < now.date()))
    start, since = _search_dates(request, cutoff)
    result.update(known_at=cutoff.isoformat() if cutoff == now else known_at, cutoff=cutoff.isoformat(),
                  topic=request.topic, institution=request.institution)
    if since > cutoff.date():
        return {**result, "status": "unavailable", "gaps": ["所查活动取证窗口晚于资料公开截止。"]}

    read = read_ir_documents(symbol, since, cutoff, explicit_cutoff=explicit, local_only=local_only)
    if not explicit:
        cutoff = _now()
        result.update(known_at=cutoff.isoformat(), cutoff=cutoff.isoformat())
    result.update(attempts=list(read.attempts), coverage=list(read.coverage))
    records = tuple(article for article in getattr(read, "records", ())
                    if _visible(article, request, cutoff, explicit))
    documents = tuple(doc for doc in read.documents
                      if _visible(doc.article, request, cutoff, explicit, _observed(doc.read_at)))
    parsed = [row for doc in documents if (row := parse_ir_document(doc)) is not None]
    activities, version_records, gaps = _edition_rows(parsed, records)
    proven = {(row.document.article.source, row.document.article.upstream_id) for row in parsed}
    scope = [row for row in activities if _in_query_window(row, request, start, cutoff)]
    selected, options = _ranked_selection(scope, request)
    if options:
        return {**result, "status": "ambiguous", "options": [_option(row) for row in options]}

    unread = [article for article in records
              if ((article.source, article.upstream_id) not in proven
                  and _in_record_window(article, request)
                  and (not selected or article.disclosure_date >= min(row.start_date or
                        row.document.article.disclosure_date for row in selected)))]
    unread.extend(doc.article for doc in documents if
                  (doc.article.source, doc.article.upstream_id) not in proven
                  and doc.article not in unread and _in_record_window(doc.article, request))
    notice_text = {(doc.article.source, doc.article.upstream_id): doc
                   for doc in getattr(read, "notice_documents", ())
                   if _visible(doc.article, request, cutoff, explicit, _observed(doc.read_at))}
    notices = [_notice(item, notice_text.get((item.source, item.upstream_id)))
               for item in getattr(read, "notices", ()) if _visible(item, request, cutoff, explicit)
               and _in_record_window(item, request)]
    if selected:
        notices = []
    elif request.activity_refs:
        days = [interval for ref in request.activity_refs if (interval := ref.days())]
        notices = [notice for notice in notices if not days or (notice.get("schedule") and any(
            first.isoformat() <= notice["schedule"]["date"] <= last.isoformat() for first, last in days))]

    rows = [_public_row(row, request) for row in (sorted(selected, key=_order) if view == "compare" else selected)]
    if not read.complete:
        gaps.append("活动专项公告目录的所查范围尚未完整核实。")
    if unread:
        gaps.append("部分活动已查到正式目录，适用正文或所问字段暂未核实。")
    if notices:
        gaps.append("当时可见活动预告，实际出席和答复需等待活动记录。")
    if not selected and scope and request.topic:
        gaps.append("可见的活动记录中未定位到所问公司答复。")
    if not selected and request.activity_refs and not gaps:
        gaps.append("所指场次在该资料截止前没有可用的正式记录。")

    comparison = None
    if view == "compare":
        if len(selected) == 2:
            earlier, later = sorted(selected, key=_order)
            compared = compare_ir_topics(earlier, later, request.topic)
            comparison = {
                **compared, "earlier": [asdict(item) for item in compared.get("earlier", ())],
                "later": [asdict(item) for item in compared.get("later", ())],
            }
        else:
            comparison = {"status": "insufficient", "summary": "公开证据未齐，暂无法对照两次说法。"}
            gaps.append("对比所需的两场公开证据尚未齐全。")

    known_records = {(item.source, item.upstream_id): item for item in (*unread, *version_records)}
    result.update(rows=rows, notices=notices, records=[_evidence(item) for item in known_records.values()],
                  comparison=comparison, gaps=gaps)
    if rows or known_records or notices:
        status = "partial" if gaps or any(row["gaps"] for row in rows) else "ok"
    elif read.complete and not gaps:
        status = "no_event"
    else:
        status = "unavailable"
    return {**result, "status": status}
