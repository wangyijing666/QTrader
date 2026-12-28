"""Spec 119 财联社公开电报标识、首见和采样连续性。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit
import re

from client.services.market_news_backup import cls_rolling_rows, _plain
from client.services.report_dates import BEIJING

TELEGRAPH_URL = "https://m.cls.cn/telegraph"
NEWS_CADENCE = timedelta(minutes=5)
_IDENTIFIER = re.compile(r"[1-9][0-9]{0,25}")
_SOURCE_TAGS = ("subjects", "plate_list", "tags", "stock_list")


@dataclass(frozen=True)
class Telegraph:
    """公开源普通滚动条目及无法核验的发布时间。"""

    items: list[dict[str, Any]]
    gaps: tuple[datetime | None, ...]


def _detail_id(value: object) -> str | None:
    """从可核验的财联社原文链接取得编号。"""
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc not in ("www.cls.cn", "m.cls.cn", "cls.cn"):
        return None
    match = re.fullmatch(r"/detail/([1-9][0-9]{0,25})/?", url.path)
    return match[1] if match else None


def _published_at(value: object) -> datetime | None:
    """从公开源时间戳取得北京时间。"""
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value, BEIJING)
    except (ValueError, OSError, OverflowError):
        return None


def parse_telegraph(html: str, cutoff: datetime) -> Telegraph:
    """保存可核验条目并单列身份或时间证据缺口。"""
    by_id: dict[str, dict[str, Any]] = {}
    gaps: list[datetime | None] = []
    for row in cls_rolling_rows(html):
        if not isinstance(row, dict):
            gaps.append(None)
            continue
        if row.get("is_ad") or row.get("is_top"):
            continue
        published = _published_at(row.get("ctime"))
        if published is not None and published > cutoff:
            continue
        raw_id = str(row.get("id") or "")
        raw_id = raw_id if _IDENTIFIER.fullmatch(raw_id) else ""
        url_id = _detail_id(row.get("shareurl"))
        identifier = raw_id or url_id
        title = _plain(row.get("title"))
        body = _plain(row.get("content") or row.get("brief"))
        if published is None or not identifier or (raw_id and url_id and raw_id != url_id) or not (title or body):
            gaps.append(published)
            continue
        key = f"cls:{identifier}"
        by_id.setdefault(key, {
            "news_id": key, "published_at": published, "title": title or body[:100], "body": body,
            "url": f"https://www.cls.cn/detail/{identifier}",
            "labels": {field: row[field] for field in _SOURCE_TAGS if isinstance(row.get(field), list)},
        })
    return Telegraph(sorted(by_id.values(), key=lambda item: (item["published_at"], item["news_id"]),
                            reverse=True), tuple(gaps))


def archive_coverage(scans: Sequence[Mapping[str, Any]], start: datetime, end: datetime) -> dict[str, Any]:
    """按实际采集点合并可核验覆盖，恢复轮从自身读回重新起段。"""
    if start > end:
        raise ValueError("快讯查询窗口无效")
    segments: list[tuple[datetime, datetime]] = []
    identity_gaps: list[datetime] = []
    previous: Mapping[str, Any] | None = None
    for scan in sorted(scans, key=lambda row: row["slot_at"]):
        slot = scan["slot_at"]
        read = scan["observed_at"]
        gaps = scan.get("identity_gaps", ())
        covered = scan.get("covered_from")
        if (scan["status"] == "ready" and scan["head_id"] and covered and None not in gaps
                and slot <= read < slot + NEWS_CADENCE):
            joins = (bool(segments) and previous is not None and previous["status"] == "ready" and slot - previous["slot_at"] == NEWS_CADENCE
                     and previous["observed_at"] == segments[-1][1] and scan["prior_seen"])
            if joins:
                segments[-1] = (segments[-1][0], read)
            else:
                segments.append((covered if previous is None else read, read))
            identity_gaps.extend(gaps)
        previous = scan
    complete = (any(first <= start <= end <= last for first, last in segments)
                and not any(start <= gap <= end for gap in identity_gaps))
    return {"complete": complete, "segments": segments, "identity_gaps": identity_gaps}
