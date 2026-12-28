"""只读取所选交易日的公开异动、分时与公告证据。"""
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from client.services.market_monitor import TYPE_LABELS
from client.services.readonly_intraday import expected_minutes
from client.services.report_analysis import security_kind
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.report_review_archive import _read_optional_table


def _stamp(value: datetime) -> str:
    """库中业务时间统一按北京时间表达。"""
    return value.replace(tzinfo=BEIJING).isoformat()


def _intraday(code: str, day: date, cutoff: datetime) -> dict[str, Any]:
    """只统计截止时点前已保存的有效分钟收盘价和真实覆盖。"""
    expected = set(expected_minutes(day, cutoff))
    rows = _read_optional_table(
        """SELECT trade_time,close_price,data_source FROM trade_stock_minute
           WHERE stock_code=%s AND trade_date=%s AND period='1m' AND created_at<=%s
           AND close_price>0 ORDER BY trade_time""",
        (code, day, cutoff.replace(tzinfo=None)),
    )
    points = [row for row in rows if row["trade_time"].date() == day
              and row["trade_time"].strftime("%H%M") in expected]
    actual = {row["trade_time"].strftime("%H%M") for row in points}
    full = bool(expected) and actual == expected
    result: dict[str, Any] = {
        "trade_date": str(day), "valid": len(actual), "expected": len(expected),
        "status": "ready" if full else "partial" if actual else "unavailable",
        "sources": sorted({row["data_source"] for row in points}),
        "first": _stamp(points[0]["trade_time"]) if points else None,
        "last": _stamp(points[-1]["trade_time"]) if points else None,
    }
    if full:
        for label, point in (("high_close", max(points, key=lambda row: row["close_price"])),
                             ("low_close", min(points, key=lambda row: row["close_price"]))):
            result[label] = {"price": float(point["close_price"]), "at": _stamp(point["trade_time"])}
    return result


def _disclosures(code: str, day: date, source_at: datetime, cutoff: datetime) -> list[dict[str, Any]]:
    """保留公告原文和实际发布时间，区分异动前后及盘后披露。"""
    rows = _read_optional_table(
        """SELECT d.title,d.url,d.published_at,d.received_at FROM trade_disclosure_document d
           WHERE d.disclosure_date=%s AND d.received_at<=%s AND (d.published_at IS NULL OR d.published_at<=%s)
           AND EXISTS (SELECT 1 FROM trade_disclosure_reference r WHERE r.document_hash=d.document_hash AND r.stock_code=%s)
           ORDER BY d.published_at DESC,d.received_at DESC LIMIT 3""",
        (day, cutoff.replace(tzinfo=None), cutoff.replace(tzinfo=None), code),
    )
    output = []
    for row in rows:
        url = urlsplit(row["url"])
        host = url.hostname or ""
        if url.scheme not in {"http", "https"} or not any(
                host == domain or host.endswith("." + domain)
                for domain in ("cninfo.com.cn", "szse.cn", "sse.com.cn", "bse.cn")):
            continue
        published = row["published_at"]
        timing = ("unknown" if published is None else "post_close" if published.time() >= POSTCLOSE_START else
                  "before_move" if published <= source_at else "later_in_session")
        output.append({"title": row["title"], "url": row["url"], "timing": timing,
                       "published_at": _stamp(published) if published else None,
                       "received_at": _stamp(row["received_at"])})
    return output


def read_review_events(day: date, cutoff: datetime) -> dict[str, Any]:
    """取变化幅度靠前的三个公开异动样本，逐个附已验证的分时和公告。"""
    cutoff = cutoff.astimezone(BEIJING)
    stamp = cutoff.replace(tzinfo=None)
    scans = _read_optional_table(
        """SELECT checked_at,covered_from,scanned,expected,status FROM trade_market_anomaly_scan
           WHERE trade_date=%s AND checked_at<=%s""", (day, stamp),
    )
    rows = _read_optional_table(
        """SELECT stock_code,stock_name,event_type,source_at,observed_at,last_price,change_pct,delta_pct
           FROM trade_market_anomaly WHERE trade_date=%s AND observed_at<=%s AND source_at<=%s
           AND event_type IN ('quick_rise','quick_fall','limit_up','limit_down','reseal','open_board')
           ORDER BY ABS(COALESCE(delta_pct,change_pct)) DESC, source_at, stock_code LIMIT 40""",
        (day, stamp, stamp),
    )
    items = []
    used: set[str] = set()
    for row in rows:
        code = row["stock_code"]
        source_at = row["source_at"]
        if (code in used or security_kind(code) != "a_share" or source_at.date() != day
                or source_at.time() > POSTCLOSE_START or row["observed_at"].date() != day):
            continue
        used.add(code)
        items.append({
            "trade_date": str(day), "code": code, "name": row["stock_name"], "source": "QMT 盘中异动采样",
            "type": TYPE_LABELS.get(row["event_type"], row["event_type"]), "source_at": _stamp(source_at),
            "observed_at": _stamp(row["observed_at"]), "price": float(row["last_price"]),
            "change_pct": row["change_pct"], "delta_pct": row["delta_pct"],
            "intraday": _intraday(code, day, cutoff), "disclosures": _disclosures(code, day, source_at, cutoff),
        })
        if len(items) == 3:
            break
    scan = scans[0] if scans else {}
    for field in ("checked_at", "covered_from"):
        if scan.get(field):
            scan[field] = _stamp(scan[field])
    if items:
        status, reason = "ready", None
    elif scan.get("status") == "available":
        status, reason = "empty", "已核验样本中未记录所选类型的异动"
    else:
        status, reason = "unavailable", "所选时点缺少已核验的市场异动"
    return {"status": status, "reason": reason, "data": {"items": items, "coverage": scan}}
