"""按可信交易日采集财联社滚动电报，并按实际归档时点读取。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
import json

from client.services.db_pool import execute_query, get_conn, transaction
from client.services.impact_news import NEWS_CADENCE, TELEGRAPH_URL, Telegraph, archive_coverage, parse_telegraph
from client.services.impact_storage import ensure_impact_storage, json_text, local, naive
from client.services.market_read_budget import MarketReadError, public_response, read_public_capability
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, get_calendar

START = time(8, 30)
END = time(16)
_WINDOW = "impact_telegraph"


def read_public_telegraph() -> tuple[Telegraph, datetime]:
    """直接读取公开滚动列表，保留网络读取完成时间。"""
    def fetch() -> tuple[Telegraph, datetime]:
        response = public_response(TELEGRAPH_URL, 8)
        observed = datetime.now(BEIJING)
        try:
            return parse_telegraph(response.content.decode("utf-8"), observed), observed
        except UnicodeError as error:
            raise MarketReadError("source_payload_invalid") from error

    return read_public_capability("cls", _WINDOW, fetch)


def _write_scan(slot: datetime, observed: datetime, feed: Telegraph | None, error: str | None) -> dict[str, Any]:
    """幂等归档扫描、原文首见和来源标签修订。"""
    items = feed.items if feed else []
    gaps = feed.gaps if feed else ()
    status = ("unavailable" if error else "late" if observed >= slot + NEWS_CADENCE else
              "partial" if not items or None in gaps else "ready")
    head = items[0]["news_id"] if items else None
    tail = items[-1]["published_at"] if items else None
    ensure_impact_storage()
    with transaction(get_conn()) as cur:
        cur.execute("SELECT head_id,status FROM impact_news_scan WHERE slot_at=%s", (naive(slot - NEWS_CADENCE),))
        previous = cur.fetchone()
        ids = [item["news_id"] for item in items]
        prior_seen = bool(previous and previous[1] == "ready" and previous[0] in ids)
        if not error:
            error = ("读回超过计划窗口" if status == "late" else "滚动条目覆盖无法核验" if status == "partial"
                     else "缺少上一轮滚动条目" if previous and previous[1] == "ready" and not prior_seen else None)
        saved = cur.execute(
            "INSERT IGNORE INTO impact_news_scan "
            "(slot_at,observed_at,status,head_id,covered_from,prior_seen,identity_gaps,reason) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (naive(slot), naive(observed), status, head, naive(tail) if tail else None, prior_seen,
             json_text(gaps), error),
        )
        if not saved:
            return {"status": "recorded", "slot_at": slot.isoformat()}
        if items:
            cur.executemany(
                "INSERT INTO impact_news_item (news_id,published_at,first_seen_at,title,body,url) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                "published_at=IF(VALUES(first_seen_at)<first_seen_at,VALUES(published_at),published_at),"
                "title=IF(VALUES(first_seen_at)<first_seen_at,VALUES(title),title),"
                "body=IF(VALUES(first_seen_at)<first_seen_at,VALUES(body),body),"
                "first_seen_at=LEAST(first_seen_at,VALUES(first_seen_at))",
                [(row["news_id"], naive(row["published_at"]), naive(observed), row["title"], row["body"],
                  row["url"]) for row in items],
            )
            placeholders = ",".join(["%s"] * len(ids))
            cur.execute(
                "SELECT news_id,labels_json FROM impact_news_labels WHERE (news_id,visible_at) IN "
                f"(SELECT news_id,MAX(visible_at) FROM impact_news_labels WHERE news_id IN ({placeholders}) "
                "AND visible_at<=%s GROUP BY news_id)", (*ids, naive(observed)),
            )
            latest = {key: json.loads(value) for key, value in cur.fetchall()}
            versions = [(row["news_id"], naive(observed), json_text(row["labels"])) for row in items
                        if latest.get(row["news_id"]) != row["labels"]]
            if versions:
                cur.executemany("INSERT INTO impact_news_labels (news_id,visible_at,labels_json) VALUES (%s,%s,%s)",
                                versions)
    return {"status": status, "slot_at": slot.isoformat(), "observed_at": observed.isoformat(),
            "items": len(items), "first_id": head, "prior_seen": prior_seen, "reason": error}


def collect_impact_telegraph() -> dict[str, Any]:
    """交易日 08:30 到 16:00 的调度入口，保留午休扫描。"""
    now = datetime.now(BEIJING)
    slot = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    if not START <= slot.time() <= END:
        return {"status": "outside_collection_hours"}
    calendar = get_calendar().verified_days()
    if calendar.source != VERIFIED_SOURCE or not calendar.days[0] <= now.date() <= calendar.days[-1]:
        raise ValueError("可信日历未覆盖财联社计划采集日期")
    if now.date() not in calendar.days:
        return {"status": "closed_market"}
    ensure_impact_storage()
    if execute_query("SELECT slot_at FROM impact_news_scan WHERE slot_at=%s", (naive(slot),)):
        return {"status": "recorded", "slot_at": slot.isoformat()}
    try:
        feed, observed = read_public_telegraph()
    except MarketReadError as error:
        return _write_scan(slot, datetime.now(BEIJING), None, error.reason)
    return _write_scan(slot, observed, feed, None)


def _news_scans(day: date, cutoff: datetime) -> list[dict[str, Any]]:
    """列出所有已到计划点，区分待采、迟到和未留存记录。"""
    start = datetime.combine(day, START, BEIJING)
    finish = min(cutoff, datetime.combine(day, END, BEIJING))
    by_slot = {
        local(row["slot_at"]): {
            **row, "slot_at": local(row["slot_at"]), "observed_at": local(row["observed_at"]),
            "covered_from": local(row["covered_from"]) if row["covered_from"] else None,
            "identity_gaps": [datetime.fromisoformat(gap) if gap else None for gap in json.loads(row["identity_gaps"])],
        }
        for row in execute_query(
            "SELECT slot_at,observed_at,status,head_id,covered_from,prior_seen,identity_gaps,reason FROM impact_news_scan "
            "WHERE slot_at BETWEEN %s AND %s AND observed_at<=%s", (naive(start), naive(finish), naive(cutoff)),
        )
    }
    slots = []
    while start <= finish:
        observed = by_slot.get(start)
        slots.append(observed or {
            "slot_at": start, "observed_at": None,
            "status": "missing" if start + NEWS_CADENCE <= cutoff else "pending",
            "head_id": None, "covered_from": None, "prior_seen": False, "identity_gaps": [],
            "reason": "计划点未留存扫描记录" if start + NEWS_CADENCE <= cutoff else "本轮扫描尚未归档",
        })
        start += NEWS_CADENCE
    return slots


def read_impact_news(day: date, cutoff: datetime) -> dict[str, Any]:
    """读取日内新闻，覆盖判定使用同日计划点及截至时点的标签版本。"""
    ensure_impact_storage()
    first = datetime.combine(day, time.min, BEIJING)
    limit = min(first + timedelta(days=1, microseconds=-1), cutoff)
    rows = execute_query(
        "SELECT n.news_id,n.published_at,n.first_seen_at,n.title,n.body,n.url,l.visible_at,l.labels_json "
        "FROM impact_news_item n LEFT JOIN impact_news_labels l ON l.news_id=n.news_id "
        "AND l.visible_at=(SELECT MAX(x.visible_at) FROM impact_news_labels x "
        "WHERE x.news_id=n.news_id AND x.visible_at<=%s) "
        "WHERE n.published_at>=%s AND n.published_at<=%s AND n.first_seen_at<=%s "
        "ORDER BY n.published_at DESC,n.news_id DESC",
        (naive(cutoff), naive(first), naive(limit), naive(cutoff)),
    )
    items = [{
        "news_id": row["news_id"], "published_at": local(row["published_at"]).isoformat(),
        "first_seen_at": local(row["first_seen_at"]).isoformat(),
        "labels_visible_at": local(row["visible_at"]).isoformat() if row["visible_at"] else None,
        "title": row["title"], "body": row["body"], "url": row["url"], "source": "财联社公开电报",
        "labels": json.loads(row["labels_json"]) if row["labels_json"] else {},
        "post_close": row["published_at"].time() >= time(15),
    } for row in rows]
    start = datetime.combine(day, START, BEIJING)
    end = min(cutoff, datetime.combine(day, END, BEIJING))
    scans = _news_scans(day, cutoff) if start <= end else []
    # 缺失计划点参与断档判定，未到归档期限的点只在页面显示待采。
    coverage_scans = [{**row, "observed_at": row["observed_at"] or row["slot_at"]} for row in scans
                      if row["status"] != "pending"]
    coverage = archive_coverage(coverage_scans, start, end) if start <= end else {
        "complete": False, "segments": [], "identity_gaps": []}
    status = ("ready" if items else "verified_empty") if coverage["complete"] else (
        "partial" if items or coverage["segments"] else "unavailable")
    return {"status": status, "source": "财联社公开电报", "url": TELEGRAPH_URL,
            "reason": None if coverage["complete"] else "查询窗口有未覆盖、待采或断档",
            "items": items, "scans": scans, "coverage": coverage,
            "coverage_window": [start, end] if start <= end else None, "includes_midday": True}
