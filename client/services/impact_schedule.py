"""日历与官方催化剂的来源分日版本，支持按证据截止时点回读。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
import json
from typing import TYPE_CHECKING, Any, Iterable

from client.services.db_pool import execute_query, get_conn, transaction
from client.services.impact_storage import digest, ensure_impact_storage, local, naive, json_text
from client.services.report_dates import BEIJING

if TYPE_CHECKING:
    from client.services.impact_market import Observation

VALUE_FIELDS = ("previous_value", "forecast_value", "actual_value")
CALENDAR_URL = "https://finance.baidu.com/calendar"


def _identity(source: str, event: dict[str, Any]) -> str:
    """优先保留源编号，未提供编号时以可核查的原始事件字段定位。"""
    source_key = event.get("source_event_id") or (
        event.get("country"), event["title"], event.get("period") or event["event_date"],
    )
    return f"{source}:{digest(source_key)[:24]}"


def save_schedule_days(cur: Any, source: str, url: str, days: Iterable[date],
                       rows: list[dict[str, Any]], observed: datetime) -> None:
    """为来源已确认完整的日期追加快照，明确空日和撤回。"""
    days = tuple(sorted(set(days)))
    if not days:
        return
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_day[str(row["event_date"])].append(row)
    cur.execute(
        "SELECT event_date,payload.events_json FROM impact_schedule_day payload WHERE source=%s "
        "AND (source,event_date,visible_at) IN (SELECT source,event_date,MAX(visible_at) FROM impact_schedule_day "
        "WHERE source=%s AND event_date BETWEEN %s AND %s GROUP BY source,event_date)",
        (source, source, days[0], days[-1]),
    )
    previous = {str(day): json.loads(blob) for day, blob in cur.fetchall()}
    earlier_events = {event["event_id"]: event for batch in previous.values() for event in batch}
    versions = []
    for day in days:
        values = []
        for row in by_day.get(str(day), ()):
            identity = _identity(source, row)
            earlier = earlier_events.get(identity, {})
            payload = {key: value for key, value in row.items() if key not in ("ai_prompt", "source_event_id")}
            payload.update(event_id=identity, source=source, source_url=url,
                           first_seen_at=earlier.get("first_seen_at") or observed.isoformat(),
                           precision="minute" if _event_clock(row) is not None else "date")
            payload["value_visible_at"] = {
                key: (earlier.get("value_visible_at", {}).get(key) or observed.isoformat())
                if earlier.get(key) == payload.get(key) else observed.isoformat()
                for key in VALUE_FIELDS if payload.get(key) is not None}
            values.append(payload)
        values.sort(key=lambda item: item["event_id"])
        if str(day) not in previous or json_text(values) != json_text(previous[str(day)]):
            versions.append((source, day, naive(observed), json_text(values)))
    if versions:
        cur.executemany("INSERT INTO impact_schedule_day (source,event_date,visible_at,events_json) VALUES (%s,%s,%s,%s)",
                        versions)


def record_calendar_days(days: Iterable[date], rows: list[dict[str, Any]]) -> None:
    """保存百度已明确核对过的完整日历日期。"""
    ensure_impact_storage()
    with transaction(get_conn()) as cur:
        save_schedule_days(cur, "baidu_economic", CALENDAR_URL, days, rows, datetime.now(BEIJING))


def _event_clock(row: dict[str, Any]) -> time | None:
    """只为明确的小时分钟保留时间粒度。"""
    value = row.get("event_time")
    if not isinstance(value, str):
        return None
    try:
        return time.fromisoformat(value)
    except ValueError:
        return None


def _is_pending(day: date, event: dict[str, Any], cutoff: datetime) -> bool:
    """当前排期仅保留还未发生的项目。"""
    if event.get("actual_value") is not None:
        return False
    clock = _event_clock(event)
    return clock is None or datetime.combine(day, clock, BEIJING) >= cutoff


def read_impact_schedule(selection: Observation) -> dict[str, Any]:
    """从实际留存的来源版本取当前七日或历史当日排期。"""
    from client.services.catalyst_collector import CATALYST_SOURCES

    ensure_impact_storage()
    start, end = selection.schedule_days
    cutoff = selection.known_at
    expire = datetime.combine(end, time.min, BEIJING)
    if not selection.current_schedule:
        cutoff = min(cutoff, expire - timedelta(microseconds=1))
    entries = execute_query(
        "SELECT source,event_date,visible_at,events_json FROM impact_schedule_day WHERE (source,event_date,visible_at) IN "
        "(SELECT source,event_date,MAX(visible_at) FROM impact_schedule_day WHERE event_date>=%s AND event_date<%s "
        "AND visible_at<=%s GROUP BY source,event_date) ORDER BY event_date,source",
        (start, end, naive(cutoff)),
    )
    versions: dict[str, str] = {}
    # 先在可见版本中确认事件身份，再按排期日显示。
    events: dict[str, dict[str, Any]] = {}
    for entry in entries:
        day, stamp = entry["event_date"], local(entry["visible_at"]).isoformat()
        versions[f"{entry['source']}:{day}"] = stamp
        for event in json.loads(entry["events_json"]):
            if selection.current_schedule and not _is_pending(day, event, cutoff):
                continue
            prior = events.get(event["event_id"])
            if not prior or stamp > prior["visible_at"]:
                events[event["event_id"]] = {**event, "visible_at": stamp, "source_version": stamp}
    sources = ("baidu_economic", *(source for _, source, _ in CATALYST_SOURCES))
    coverage = {
        source: len([key for key in versions if key.startswith(f"{source}:")])
        for source in sources
    }
    complete = all(count == (end - start).days for count in coverage.values())
    status = ("ready" if events else "verified_empty") if complete else "partial" if versions else "unavailable"
    reason = None if complete else "当前排期来源或日期覆盖不足" if selection.current_schedule else "历史排期证据缺失"
    return {"status": status, "reason": reason, "window": "upcoming" if selection.current_schedule else "historical",
            "start": str(start), "end_exclusive": str(end), "known_at": cutoff.isoformat(),
            "events": sorted(events.values(), key=lambda row: (str(row["event_date"]), row.get("event_time") or "", row["title"])),
            "coverage": coverage, "versions": versions}
