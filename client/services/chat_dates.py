"""从用户原话分别绑定行情观察日和资料可见截止。"""
from __future__ import annotations

import re
from calendar import isleap
from datetime import date, datetime, time, timedelta
from typing import Any

from client.services.report_dates import BEIJING, POSTCLOSE_START, PREOPEN_END

_DATE = re.compile(
    r"(?<![\d/-])(?:(?P<year>\d{4})\s*[-年/]\s*)?"
    r"(?P<month>0?[1-9]|1[0-2])\s*(?P<separator>[-月/])\s*(?P<day>0?[1-9]|[12]\d|3[01])(?!\d)(?:\s*[日号])?"
    r"|(?P<relative>今天|今日|本日|昨天|昨日|前天|前日)"
    r"|(?P<week>上(?:个)?(?:自然)?|本|这(?:个)?)(?:周|星期|礼拜)(?P<weekday>[一二三四五六日天])"
)
_RELATIVE_DAYS = {"今天": 0, "今日": 0, "本日": 0, "昨天": 1, "昨日": 1, "前天": 2, "前日": 2}
_MARKET_DATE = re.compile(_DATE.pattern + r"|(?P<future>明[天日]|后天)|(?P<compact>(?<!\d)(?:19|20)\d{6}(?!\d))")
_CLOCK = re.compile(
    r"(?<![\d:+-])(?P<hour>[01]?\d|2[0-3])\s*(?:[：:]\s*(?P<minute>[0-5]\d)"
    r"|[点时]\s*(?:(?P<word_minute>[0-5]?\d)\s*分?|(?P<half>半))?)(?::(?P<second>[0-5]\d))?(?!\d)"
)
_BOUNDARY = re.compile(r"收盘(?:以|之)?前|开盘(?:以|之)?前|盘前|开盘时")
_CLOSE = re.compile(r"刚(?:刚)?收盘|收盘(?:当时|时点|的?那一刻|那个时点|时(?:已经|能|可))|收盘(?=看)")
_CUTOFF = re.compile(r"(?:截至|截止(?:到|于)?)\s*[：:]?\s*")
_DATE_TIME_JOIN = re.compile(r"\A\s*(?:T|当[日天])?\s*")
_VISIBILITY = re.compile(r"当时|那时|那会儿|时点|那一刻|当刻|可见|已知|已公开|能看到|已经知道|"
                         r"做记录|作记录|当场记录|盘后才|收盘后才")
_TIME_PERSPECTIVE = re.compile(r"(?:站在|停在)\s*(?:北京时间\s*)?")
_EVIDENCE = re.compile(r"资料|信息|数据|证据|材料|消息|公告|报道|只用|仅用|可见|已知")


def _day(match: re.Match[str], today: date) -> date:
    if relative := match["relative"]:
        return today - timedelta(days=_RELATIVE_DAYS[relative])
    if week := match["week"]:
        weekday = min("一二三四五六日天".index(match["weekday"]), 6)
        return today + timedelta(days=weekday - today.weekday() - (7 if week.startswith("上") else 0))
    return date(int(match["year"] or today.year), int(match["month"]), int(match["day"]))


def mentioned_dates(clause: str, today: date) -> list[date]:
    """按原文顺序解析明确日期，排除形似日期的短横线公告编号。"""
    return [_day(match, today) for match in _DATE.finditer(clause)
            if match["separator"] != "-" or match["year"]]


def market_date_scope(clause: str, original: str) -> str:
    """补齐大盘摘录紧邻的日期及单独的日期标题，避免跨问项借用时间。"""
    if not clause or clause == original or original.count(clause) != 1:
        return clause
    before, _, after = original.partition(clause)
    parts = re.split(r"([，,\n])", re.split(r"[。！？!?；;]", before)[-1])
    prefix = parts[-1]
    if len(parts) >= 3 and _MARKET_DATE.fullmatch(parts[-3].strip()):
        prefix = "".join(parts[-3:])
    suffix = re.split(r"[，,。！？!?；;\n]", after, maxsplit=1)[0]
    return prefix + clause + (suffix if _MARKET_DATE.match(suffix.lstrip(" \t（(")) else "")


def historical_market_dates(clause: str, today: date, *, include_relative: bool = False) -> tuple[str, ...]:
    """按原文顺序绑定明确月日。大盘快照可同时指定相对日，资料可见截止另行解析。"""
    if not include_relative and re.search(r"明[天日]", clause):
        return ()
    if re.search(r"未来|明年|下(?:个|周|月|年)|预计|预测|前年|后年|年报|季报|半年报|报告期|"
                 r"公开截止|可见|已知|盘前|收盘前|开盘前|截至当时|盘中实时", clause) or _CLOCK.search(clause):
        return ()
    matches = [m for m in _MARKET_DATE.finditer(clause)
               if (m["month"] and (m["year"] or m["separator"] == "月"))
               or (include_relative and (m["relative"] or m["week"] or m["separator"] == "/" or m["future"] or m["compact"]))]
    if not matches:
        return ()
    days: list[date] = []
    explicit_year = None
    for index, match in enumerate(matches):
        if match["future"]:
            days.append(today + timedelta(days=1 if match["future"].startswith("明") else 2))
            continue
        if match["compact"]:
            days.append(date.fromisoformat(match["compact"]))
            continue
        if match["relative"] or match["week"]:
            days.append(_day(match, today))
            continue
        month, day = int(match["month"]), int(match["day"])
        prefix = clause[:match.start()].rstrip()
        if match["year"]:
            explicit_year = int(match["year"])
        elif prefix.endswith(("去年", "今年")):
            explicit_year = today.year - int(prefix.endswith("去年"))
        elif days and explicit_year and month < days[-1].month and prefix.endswith(("至", "到")):
            explicit_year += 1
        year = explicit_year or today.year - int((month, day) > (today.month, today.day))
        if not explicit_year and (month, day) == (2, 29):
            while not isleap(year):
                year -= 1
        days.append(date(year, month, day))
        # 同一行情句中省略月份的日期承接前一完整月日，排除均线周期和连续天数。
        remainder = clause[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(clause)]
        for short in re.finditer(r"(?:比到|算到|看到|减去?|除以?|相对|相比|比|至|到|和|跟|与|、|，|,|；|;)\s*"
                                 r"(\d{1,2})[日号](?!均线|线|内|前|后|均量|均值|涨幅|跌幅|收益率)", remainder):
            if not re.search(r"[。？！?\n]", remainder[:short.start()]):
                days.append(date(year, month, int(short[1])))
    return tuple(dict.fromkeys(d.isoformat() for d in days))



def referenced_market_dates(clause: str, original: str, today: date, *, include_relative: bool = False) -> tuple[str, ...]:
    """当前分句明确引用时间时，使用原问中最近的可核实日期组。"""
    if dates := historical_market_dates(clause, today, include_relative=include_relative):
        return dates
    if (not clause or clause not in original or _CLOCK.search(clause) or _BOUNDARY.search(clause) or _VISIBILITY.search(clause)
            or re.search(r"未来|明[天日年]|下(?:个|周|月|年)|预计|预测|年报|季报|报告期", clause)):
        return ()
    plural = re.search(r"(?:这|那|上述|前述)([两二三四五六七八九几\d]+)(?:个)?(?:交易日|天|日)"
                       r"|([两二三四五六七八九几\d]+)(?:个)?(?:交易日|天|日)(?=都|分别|各)", clause)
    singular = re.search(r"同一?(?:个)?(?:交易日|天|日)|(?:这|那)一?(?:天|日)|当[天日]", clause)
    each = re.search(r"(?:上述|前述)日期|各天|各日|两个日子", clause)
    short_days = re.findall(r"(?<![\d月])([12]\d|3[01]|0?[1-9])[日号](?!均线|线|内|前|后|均值|均量)", clause)
    if not (plural or singular or each or short_days):
        return ()
    cardinality = 1 if singular and not (plural or each) else None
    if plural:
        label = plural[1] or plural[2]
        cardinality = int(label) if label.isdecimal() else {"两": 2, **dict(zip("二三四五六七八九", range(2, 10)))}.get(label)
    before = original[:original.rindex(clause)]
    for part in reversed(re.split(r"[。！？!?；;\n]", before)):
        if dates := historical_market_dates(part, today, include_relative=include_relative):
            if short_days:
                months = {day[:7] for day in dates}
                if len(months) != 1:
                    return ()
                month = months.pop()
                try:
                    return tuple(dict.fromkeys(date.fromisoformat(f"{month}-{int(day):02}").isoformat() for day in short_days))
                except ValueError:
                    return ()
            matches = len(dates) == cardinality if cardinality is not None else len(dates) >= 2
            return dates if matches else ()
    return ()


def _clock_at(match: re.Match[str], day: date) -> datetime:
    minute = int(match["minute"] or match["word_minute"] or (30 if match["half"] else 0))
    return datetime.combine(day, time(int(match["hour"]), minute, int(match["second"] or 0)), BEIJING)


def _session_at(label: str, day: date) -> datetime:
    stamp = datetime.combine(day, POSTCLOSE_START if "收" in label else PREOPEN_END, BEIJING)
    return stamp - timedelta(microseconds=1) if "前" in label else stamp


def _visibility_requested(clause: str) -> bool:
    """区分时间上的「站在某日」与「站在行业角度」等分析视角。"""
    return bool(_VISIBILITY.search(clause)) or any(
        _DATE.match(clause, match.end()) or _CLOCK.match(clause, match.end())
        for match in _TIME_PERSPECTIVE.finditer(clause)
    )


def _named_cutoff(clause: str, today: date) -> tuple[date | datetime, int, int] | None:
    """读取「截至某日某时」的日期和时钟，并记录所占原文区间。"""
    for marker in reversed(list(_CUTOFF.finditer(clause))):
        if not (day_match := _DATE.match(clause, marker.end())):
            continue
        day = _day(day_match, today)
        remaining = _DATE_TIME_JOIN.sub("", clause[day_match.end():])
        position = len(clause) - len(remaining)
        if clock := _CLOCK.match(clause, position):
            return _clock_at(clock, day), marker.start(), clock.end()
        if boundary := _BOUNDARY.match(clause, position):
            return _session_at(boundary[0], day), marker.start(), boundary.end()
        if clause.startswith("收盘", position):
            return _session_at("收盘", day), marker.start(), position + len("收盘")
        return day, marker.start(), day_match.end()
    return None


def requested_clock(clause: str, today: date) -> datetime | None:
    """取盘中问法中的明确时刻，日期沿用同一时刻前的最近日期。"""
    clocks = list(_CLOCK.finditer(clause))
    if not clocks:
        return None
    clock = clocks[-1]
    days = mentioned_dates(clause[:clock.start()], today)
    return _clock_at(clock, days[-1] if days else today)


def requested_cutoff(clause: str, today: date, *, require_date: bool = False,
                     default_day: date | None = None) -> datetime | None:
    """解析严格回看的精确时刻。普通收盘复盘不设资料可见截止。"""
    if (named := _named_cutoff(clause, today)) and isinstance(named[0], datetime):
        return named[0]
    visibility = _visibility_requested(clause)
    clock = _CLOCK.search(clause) if visibility or _CUTOFF.search(clause) else None
    closing = _CLOSE.search(clause)
    if closing and closing[0] == "收盘" and not visibility:
        closing = None
    anchors = [match for match in (clock, _BOUNDARY.search(clause), closing) if match is not None]
    if not anchors:
        return None
    anchor = min(anchors, key=lambda match: match.start())
    days = mentioned_dates(clause[:anchor.start()], today)
    if require_date and not days and not anchor[0].startswith("刚"):
        return None
    day = days[-1] if days else default_day or today
    return _clock_at(anchor, day) if anchor is clock else _session_at(anchor[0], day)


def bind_evidence_cutoff(clause: str, today: date, arguments: dict[str, Any], *, previous: str = "") -> str:
    """绑定已确定的截止并返回供观察日期提取的原话，未解析的限制须由参数提取补齐。"""
    explicit_evidence = _EVIDENCE.search(clause) is not None
    if explicit_evidence and (named := _named_cutoff(clause, today)):
        stamp, start, end = named
        arguments["known_at"] = stamp.isoformat()
        return clause[:start] + " " + clause[end:]
    days = mentioned_dates(clause, today)
    boundary = _BOUNDARY.search(clause)
    if _visibility_requested(clause) or boundary or (_CUTOFF.search(clause) and explicit_evidence):
        if cutoff := requested_cutoff(clause, today, require_date=True):
            arguments["known_at"] = cutoff.isoformat()
        elif len(days) == 1 and not _CLOCK.search(clause) and not boundary and not _CLOSE.search(clause):
            arguments["known_at"] = days[0].isoformat()
        elif not arguments.get("known_at"):
            raise ValueError("请确认资料可见的截止日期和时刻。")
    elif days or not (_visibility_requested(previous) or _CUTOFF.search(previous)):
        arguments.pop("known_at", None)
    return clause
