"""从发布机构公开日程采集可核实的催化剂事件（16-SPEC）。"""
import calendar
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from threading import Event
from typing import Any

import httpx
from bs4 import BeautifulSoup

from client.services.catalyst_storage import sync_catalyst_source
from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress
from client.services.report_dates import BEIJING

logger = logging.getLogger(__name__)
DAYS_AHEAD = 180
_MONTHS = {month: index for index, month in enumerate(calendar.month_name) if index}
_DATE_RANGE = re.compile(r"([A-Z][a-z]+)\s+(\d{1,2})\s*[–-]\s*(\d{1,2}),\s*(\d{4})")


def _fed_events(page: BeautifulSoup, start: date, end: date) -> list[dict[str, Any]]:
    """按公告中的美东日期提取议息会议第二天；政策策略会议采用开始日。"""
    events = []
    for year in range(start.year, end.year + 1):
        header = page.find(string=f"{year} FOMC Meetings")
        panel = header.find_parent(class_="panel") if header else None
        rows = panel.select(".fomc-meeting") if panel else []
        if len(rows) != 8:
            raise ValueError(f"美联储 {year} 年常规日程缺失或不完整")
        months: set[str] = set()
        for row in rows:
            month = row.select_one(".fomc-meeting__month")
            schedule = row.select_one(".fomc-meeting__date")
            dates = re.fullmatch(r"(\d{1,2})\s*[-–]\s*(\d{1,2})\*?",
                                 schedule.get_text(strip=True) if schedule else "")
            name = month.get_text(strip=True) if month else ""
            if not dates or name not in _MONTHS or name in months:
                raise ValueError(f"美联储 {year} 年日程格式异常")
            months.add(name)
            strategy = "Monetary Policy Strategy Meeting" in row.get_text(" ", strip=True)
            event_day = date(year, _MONTHS[name], int(dates[1 if strategy else 2]))
            title = "美联储FOMC货币政策策略会议（美东日期）" if strategy else "美联储FOMC利率决议（美东日期）"
            events.append({"event_date": event_day.isoformat(), "title": title,
                           "source_event_id": f"{year}-{name}", "date_timezone": "America/New_York",
                           "category": "international", "importance": 3})
    return events


def _exhibition_event(page: BeautifulSoup, selector: str, title: str) -> list[dict[str, Any]]:
    """读取主办方展期；拒绝将缺失或无法解析的日期按无事件处理。"""
    date_line = page.select_one(selector)
    match = _DATE_RANGE.search(date_line.get_text(" ", strip=True) if date_line else "")
    if not match:
        raise ValueError("主办方页面未提供可识别的完整展期")
    month, first, last, year = match.groups()
    if month not in _MONTHS or int(first) > int(last):
        raise ValueError("主办方展期格式异常")
    event_day = date(int(year), _MONTHS[month], int(first))
    date(int(year), _MONTHS[month], int(last))
    return [{"event_date": event_day.isoformat(), "title": title,
             "source_event_id": str(event_day.year), "category": "industry", "importance": 2}]


CATALYST_SOURCES = (
    ("美联储", "fed_official", "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"),
    ("bauma CHINA", "bauma_official", "https://bauma-china.com/en/discover/"),
    ("SEMICON China", "semicon_official", "https://portal2027.semiconchina.org/home"),
)


class CatalystCollector:
    """只同步已读到的官方排期，来源故障保留上次记录。"""

    def collect(self, cancel_event: Event | None = None,
                progress_cb: Callable[[str], None] | None = None, *,
                source_key: str | None = None,
                progress_update: CollectionProgressCallback | None = None) -> dict[str, Any]:
        """核对全部或指定发布机构未来 180 天的排期。"""
        sources = [item for item in CATALYST_SOURCES if source_key is None or item[1] == source_key]
        if not sources:
            raise ValueError("请选择已接入的排期发布机构")
        start = datetime.now(BEIJING).date()
        end = start + timedelta(days=DAYS_AHEAD)
        start_iso, end_iso = start.isoformat(), end.isoformat()
        result: dict[str, Any] = {"window_start": start_iso, "window_end": end_iso,
                                  "sources_ok": 0, "sources_failed": 0, "saved": 0, "retired": 0}
        errors = []

        def publish(phase: str, current: str | None = None) -> None:
            publish_collection_progress(progress_update, phase, "家", done=result["sources_ok"],
                                        total=len(sources), current=current, metrics={
                                            "处理排期": (result["saved"], "条"),
                                            "归档排期": (result["retired"], "条"), "失败机构": (len(errors), "家"),
                                        })

        with httpx.Client(timeout=15, follow_redirects=True) as client:
            for label, source, url in sources:
                if cancel_event and cancel_event.is_set():
                    break
                publish("核对机构公开排期", label)
                try:
                    response = client.get(url)
                    response.raise_for_status()
                    page = BeautifulSoup(response.content, "html.parser")
                    if source == "fed_official":
                        candidates = _fed_events(page, start, end)
                    elif source == "bauma_official":
                        candidates = _exhibition_event(page, ".text-date", "bauma CHINA 上海工程机械展")
                    else:
                        candidates = _exhibition_event(page, ".HeroSub", "SEMICON China 中国国际半导体展")
                except (httpx.HTTPError, ValueError) as exc:
                    errors.append(f"{label}：{exc}")
                    logger.warning("催化剂来源 %s 核验失败：%s", label, exc)
                    continue
                if cancel_event and cancel_event.is_set():
                    break
                events = [row for row in candidates if start_iso <= row["event_date"] <= end_iso]
                saved, retired = sync_catalyst_source(source, url, events, start, end)
                result["saved"] += saved
                result["retired"] += retired
                result["sources_ok"] += 1
                if progress_cb:
                    progress_cb(f"{label}已核对，窗口内 {saved} 条事件")
        publish("本轮核对结束")
        if errors:
            result["sources_failed"] = len(errors)
            result["reason"] = "；".join(errors)
        return result
