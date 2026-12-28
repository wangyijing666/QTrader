"""财经日历采集器（05 spec §18 / 14-财经日历数据采集SPEC.md）

通过百度财经日历按区间采集全球重要经济事件
（FOMC/CPI/PPI/PMI/非农/GDP 等），按指定国家和地区过滤，按事件名分类，
幂等写入 MySQL trade_calendar_event（同 event_date+title 更新）。

用法:
    from client.services.calendar_collector import CalendarCollector
    result = CalendarCollector().collect_all()

定时:
    由 task_scheduler 在交易日 09:00 触发（spec 20 APScheduler cron，统一走 task_registry）。
"""
import logging
import re
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, Callable, Optional

import certifi
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from client.services.calendar_storage import save_calendar_events
from client.services.impact_schedule import record_calendar_days
from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress
from client.services.report_dates import BEIJING

logger = logging.getLogger(__name__)

_BAIDU_CALENDAR = "https://finance.baidu.com/calendar"
_BAIDU_API = "https://finance.pae.baidu.com/sapi/v1/financecalendar"
_PAGE_SIZE = 100
_COOKIE_KEYS = ("BAIDUID", "BAIDUID_BFESS", "HMACCOUNT", "HMACCOUNT_BFESS")

# 只保留这些国家的事件
COUNTRIES = {'中国', '美国', '欧元区', '日本', '英国', '韩国'}

# 事件类型分类关键词
EVENT_TYPE_MAP = {
    'interest_rate': ['利率', 'FOMC', '加息', '降息', 'LPR', '基准利率', '联邦基金'],
    'inflation': ['CPI', 'PPI', '通胀', '物价'],
    'employment': ['就业', '非农', '失业率', 'ADP'],
    'pmi': ['PMI', '采购经理'],
    'gdp': ['GDP', '国内生产总值'],
    'trade': ['贸易', '进出口', '出口', '进口'],
    'monetary': ['M2', '货币供应', '社融', '信贷'],
    'housing': ['房价', '房屋'],
    'retail': ['零售', '消费'],
    'industry': ['工业', '产出', '产值'],
}

# 低价值每日/每周重复事件黑名单（标题子串命中即丢弃）
# 贵金属持仓/期货库存/仓单/抵押贷款等对 A 股无直接影响的杂项，
# 2026-08 实测百度源大量返回此类，会淹没真正宏观事件。
NOISE_KEYWORDS = [
    '持仓', '仓单', 'COMEX', 'SPDR', 'iShares', '抵押贷款',
    '引伸需求', '燃料乙醇', '取暖油', '蒸馏油', '成品油',
    '设备利用率', '投产量', '产量变动', '库存变动', '库存',
]

# 核心宏观事件关键词 → importance 提升到 3（百度源重要性实测多为 1~2）
# 用"利率决议/基准利率"而非"利率"，避免把抵押贷款利率等分项误提升。
HIGH_IMPORTANCE_KEYWORDS = [
    'FOMC', '利率决议', '议息', '非农', 'CPI', 'PPI', 'GDP', 'LPR',
    '基准利率', '降息', '加息', '美联储', '欧洲央行', '日本央行',
]

DAYS_BACK = 7     # 回溯天数：补已发布事件实际值
DAYS_AHEAD = 30   # 前瞻天数：覆盖未来新事件


def calendar_range_days(start: date, end: date) -> int:
    """校验采集的首尾日期并返回自然日数，包含起止当天。"""
    days = (end - start).days + 1
    if not 1 <= days <= DAYS_BACK + DAYS_AHEAD + 1:
        raise ValueError("财经日历单次区间须为 1 至 38 个自然日")
    return days


def classify_event(event_name: str) -> str:
    """按事件名称关键词分类，未命中返回 'other'"""
    for etype, keywords in EVENT_TYPE_MAP.items():
        for kw in keywords:
            if kw in event_name:
                return etype
    return 'other'


def _to_str(val: Any) -> Optional[str]:
    """保留来源的数值和单位；未发布或缺值保存为 NULL。"""
    if val is None:
        return None
    value = str(val).strip()
    return value if value not in ("", "-", "--", "—", "未公布", "暂无", "nan", "None") else None


def _parse_event(row: dict[str, Any], day: date) -> Optional[dict[str, Any]]:
    """按百度实际列解析一条事件，保留既有国家和杂项过滤口径。"""
    if row["date"] != day.isoformat():
        raise ValueError(f"百度返回了不属于 {day} 的事件")
    title = row["title"].strip()
    country = row.get("region") or row.get("country")
    if not title or country not in COUNTRIES or any(word in title for word in NOISE_KEYWORDS):
        return None
    importance = int(row.get("star") or 1)
    if any(word in title for word in HIGH_IMPORTANCE_KEYWORDS):
        importance = 3
    return {
        "event_date": day.isoformat(), "event_time": _to_str(row.get("time")),
        "title": title, "country": country, "category": classify_event(title),
        "source_event_id": row.get("eventId") or row.get("id"),
        "period": _to_str(row.get("period")), "unit": _to_str(row.get("unit")),
        "importance": importance, "forecast_value": _to_str(row.get("indicateVal")),
        "actual_value": _to_str(row.get("pubVal")), "previous_value": _to_str(row.get("formerVal")),
    }


def _set_source_cookies(session: requests.Session) -> None:
    """从百度公开页面取得本轮请求所需的站点 Cookie。"""
    response = session.get(_BAIDU_CALENDAR)
    response.raise_for_status()
    script = re.search(r"(?:https:)?(//hm\.baidu\.com/hm\.js\?\w+)", response.text)
    if not script:
        raise ValueError("百度财经日历页面缺少所需的脚本地址")
    response = session.get("https:" + script[1])
    response.raise_for_status()
    session.headers["cookie"] = "; ".join(f"{name}={session.cookies[name]}" for name in _COOKIE_KEYS)


def _fetch_page(session: requests.Session, start: date, end: date,
                page: int) -> list[dict[str, Any]]:
    """读取指定区间的一页；错误响应不可按无事件处理。"""
    response = session.get(_BAIDU_API, params={
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "pn": page, "rn": _PAGE_SIZE, "cate": "economic_data", "finClientType": "pc",
    })
    response.raise_for_status()
    payload = response.json()
    if str(payload.get("ResultCode")) != "0" or "Result" not in payload:
        raise ValueError(f"百度财经日历未返回数据，业务状态 {payload.get('ResultCode')}")
    return payload["Result"]["calendarInfo"]


class CalendarCollector:
    """按完整日期入库；源端明确无事件与请求或分页不完整分开。"""

    def collect_range(self, start: date, end: date, cancel_event: Optional[Event] = None,
                      progress_cb: Optional[Callable[[str], None]] = None, *,
                      progress_update: CollectionProgressCallback | None = None) -> dict[str, Any]:
        """采集最长 38 个自然日，核对每天页数，部分失败只入库完整日期。"""
        days = calendar_range_days(start, end)
        expected = {start + timedelta(days=i) for i in range(days)}
        totals: dict[date, int] = {}
        batches: dict[date, list[dict[str, Any]]] = {}
        error = ""
        page = 0
        publish_collection_progress(progress_update, "连接财经日历来源", "天", total=days)
        # 通过文件显式传入可信证书，避免 Windows 项目中文路径导致 curl 无法读取默认证书。
        with tempfile.TemporaryDirectory(prefix="qtrader-calendar-") as temp:
            bundle = Path(temp) / "certificates.pem"
            bundle.write_bytes(Path(certifi.where()).read_bytes())
            with requests.Session(timeout=12, verify=str(bundle), impersonate="chrome110",
                                  headers={"accept": "application/vnd.finance-web.v1+json",
                                           "origin": "https://finance.baidu.com",
                                           "referer": "https://finance.baidu.com/",
                                           "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                                           "Chrome/142.0.0.0 Safari/537.36"}) as session:
                try:
                    if cancel_event is None or not cancel_event.is_set():
                        _set_source_cookies(session)
                    while cancel_event is None or not cancel_event.is_set():
                        publish_collection_progress(progress_update, "读取财经日历分页", "天",
                                                    total=days, current=f"第 {page + 1} 页")
                        records = _fetch_page(session, start, end, page)
                        seen: set[date] = set()
                        for block in records:
                            day = date.fromisoformat(block["date"])
                            count = int(block["total"])
                            if day not in expected or day in seen or count < 0:
                                raise ValueError("百度财经日历返回了重复日期或无效日期总数")
                            seen.add(day)
                            if count != totals.setdefault(day, count):
                                raise ValueError(f"百度财经日历 {day} 在翻页时总数发生变化")
                            rows = block.get("list") or []
                            if len(rows) != min(_PAGE_SIZE, max(0, count - page * _PAGE_SIZE)):
                                raise ValueError(f"百度财经日历 {day} 第 {page + 1} 页条数不符")
                            batches.setdefault(day, []).extend(rows)
                        if seen != expected:
                            raise ValueError("百度未明确返回区间内的全部日期")
                        page += 1
                        if progress_cb:
                            progress_cb(f"财经日历已核对第 {page} 页")
                        if page * _PAGE_SIZE >= max(totals.values()):
                            break
                except (RequestException, AttributeError, TypeError, KeyError, ValueError) as exc:
                    error = str(exc)
                    logger.warning("财经日历 %s 至 %s 取数中断：%s", start, end, exc)

        complete = 0
        verified_days: list[date] = []
        empty = 0
        events: dict[tuple[str, str], dict[str, Any]] = {}
        for attempted, day in enumerate(sorted(expected)):
            publish_collection_progress(
                progress_update, "逐日核验事件", "天", done=complete, total=days, current=day.isoformat(),
                metrics={"无事件": (empty, "天"), "未核验": (attempted - complete, "天")})
            rows = batches.get(day)
            if rows is None or len(rows) != totals[day]:
                continue
            try:
                parsed = [event for row in rows if (event := _parse_event(row, day)) is not None]
                by_title = {event["title"]: event for event in parsed}
                if len(by_title) != len(parsed):
                    # 来源可能重复同一行；同日同标题有冲突时不任意选值。
                    for event in parsed:
                        if event != by_title[event["title"]]:
                            raise ValueError(f"百度财经日历 {day} 同标题事件字段冲突：{event['title']}")
            except (AttributeError, TypeError, KeyError, ValueError) as exc:
                error = str(exc)
                logger.warning("财经日历解析失败：%s", exc)
                continue
            complete += 1
            verified_days.append(day)
            empty += int(not by_title)
            events.update({(day.isoformat(), title): event for title, event in by_title.items()})
        publish_collection_progress(progress_update, "写入已核验事件", "天", done=complete, total=days,
                                    metrics={"无事件": (empty, "天"), "未核验": (days - complete, "天")})
        collected = save_calendar_events(list(events.values())) if events else 0
        if verified_days:
            record_calendar_days(verified_days, list(events.values()))
        result: dict[str, Any] = {
            "window_start": start.isoformat(), "window_end": end.isoformat(),
            "checked_days": complete, "empty_days": empty, "collected": collected,
            "actual_events": sum(event["actual_value"] is not None for event in events.values()),
            "failed_days": days - complete,
        }
        publish_collection_progress(progress_update, "本轮核对结束", "天", done=complete, total=days,
                                    metrics={
                                        "无事件": (empty, "天"), "未核验": (days - complete, "天"),
                                        "处理事件": (collected, "条"), "含公布值": (result["actual_events"], "条"),
                                    })
        if complete != days:
            result["reason"] = (f"财经日历 {days - complete}/{days} 天未核验："
                                f"{error or '采集已停止'}")
        elif error:
            result["reason"] = f"财经日历分页异常：{error}"
        return result

    def collect_all(self, cancel_event: Optional[Event] = None,
                    progress_cb: Optional[Callable[[str], None]] = None, *,
                    progress_update: CollectionProgressCallback | None = None) -> dict[str, Any]:
        """采集北京时间过去 7 天、当天及未来 30 天的事件。"""
        today = datetime.now(BEIJING).date()
        return self.collect_range(today - timedelta(days=DAYS_BACK), today + timedelta(days=DAYS_AHEAD),
                                  cancel_event, progress_cb, progress_update=progress_update)
