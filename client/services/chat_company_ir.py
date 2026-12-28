"""使用用户给出的活动范围和可见会话引用执行机构调研查询。"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import re
from typing import Any
from urllib.parse import urlsplit

from client.services.chat_company_event import _CUTOFF, _DATE, _parse_day
from client.services.company_ir_contract import IR_TYPE_NAMES, TOOL
from client.services.market_quote_time import BEIJING
from client.services.tdx_file_parser import is_a_share

_MONTH = re.compile(r"(?<!\d)(?:(?P<year>20\d{2})\s*年\s*)?(?P<month>\d{1,2})\s*月(?:份)?")
_NUMBERS = "零〇一二两三四五六七八九十"
_HOUR = re.compile(
    rf"^\s*(?:当[天日]\s*)?(?P<part>凌晨|早上|上午|中午|下午|晚上|晚间|晚|早)?\s*"
    rf"(?P<hour>\d{{1,2}}|[{_NUMBERS}]{{1,3}})\s*[点时]"
    rf"(?P<half>半)?(?:过?\s*(?P<minute>\d{{1,2}}|[{_NUMBERS}]{{1,3}})\s*分?)?"
    rf"(?:(?P<second>\d{{1,2}}|[{_NUMBERS}]{{1,3}})\s*秒)?"
)
_COLON = re.compile(r"^\s*T?(?P<hour>\d{1,2})[:：](?P<minute>\d{2})(?:[:：](?P<second>\d{2}))?")
_SAME_DAY = re.compile(r"^\s*(?:那(?:么)?\s*[,，]?\s*)?(?:如果\s*)?"
                       r"(?:按(?:照)?|到|在|回到|改回|改到|改成|换到|换成|截至|截止到?)?\s*"
                       r"(?:同日|当[天日]|那[天日])?\s*")
_AT_TIME = re.compile(r"^\s*(?:当[天日]\s*)?(?P<market>开盘|收盘)(?P<before>之前|以前|前|时)?")
_CUTOFF_DAY = re.compile(r"^\s*(?:全天|日终|当[时日天](?:能看到|已知)|能看到)")
_BARE_DAY = re.compile(r"^\s*(?:那|按|查|回到|改成|改到|换成|截至|截止到?)?[\s年月日\d-]+(?:全天|日终)?\s*[呢吗？?。！!]*$")
_COMPARE = re.compile(r"对比|比较|对照|放一起|放在一起|前后|改口|一致吗|相比|比上次")
_LIST = re.compile(r"哪些(?:场|次|活动|会议|交流会|说明会|电话会|调研)|哪几(?:场|次)|开过.*(?:哪些|什么)|活动清单|活动列表|调研记录[有汇表]|最近.*(?:会|调研).*有哪些|最近.{0,16}哪些机构.{0,8}(?:关注|调研|参加)")
_LATEST = re.compile(r"(?:最新|最近|最后)(?:的)?(?:一场|一次|那场|一份|一条|(?=(?:公司)?怎么说))")
_PREVIOUS = re.compile(r"上一次|上次|上一场|前一场")
_SAME = re.compile(r"这场|那场|这次会议|刚才.{0,4}(?:场|次)|这份记录")
_NOW = re.compile(r"现在|目前|今天|今日")
_SOURCES_ONLINE = re.compile(r"(?:允许|同意|可以|改为|改成|恢复)(?:再)?联网|联网查")
_TYPE_PATTERNS = {
    "research": r"特定对象调研",
    "site_visit": r"现场(?:调研|参观|交流)|实地(?:调研|参观)",
    "earnings_meeting": r"业绩说明会|业绩交流会",
    "roadshow": r"路演",
    "call": r"电话会(?:议)?",
    "online_reception": r"(?:网上|集体|线上)接待(?:日)?|接待日",
}
_FIELDS = {
    "hosts": r"(?:公司|上市公司).{0,8}(?:谁|哪些人).{0,6}(?:接待|出席)|(?:谁|哪些人|人员).{0,6}接待|接待人员",
    "participants": r"哪些机构|(?:谁|什么机构)来(?:了|的)|谁参加|到场|(?:机构|参加方|与会者|参与方).{0,4}名单|也来了吗|参加了吗",
    "qas": r"问答|答复|怎么说|说了什么|都说了|问了什么|有(?:没)?(?:说到|提到)|有说|有没有|确认吗|聊了|表态",
    "opening": r"开场|发言稿|先介绍",
    "quote": r"原话|原文(?:怎么写|怎么说)",
}
_PRODUCT = re.compile(r"(?<![\d\w.])\d+(?:\.\d+)?\s*(?:Gbps|Tbps|[TG])(?![A-Za-z0-9])", re.I | re.ASCII)
_TOPICS = [
    ("收入占比", r"收入占比|营收占比|收入比重"),
    ("客户订单", r"客户.{0,6}订单|订单明细|客户.{0,7}下单"),
    ("出货", r"出货|交付"),
    ("需求", r"需求|砍单"),
    ("量产", r"量产|方案成熟"),
]
_AMOUNT = re.compile(r"(?<![\d.])\d[\d,.，]*\s*(?:多)?\s*(?:万|亿|%|％)")
_INSTITUTION = re.compile(r"([A-Za-z·\u4e00-\u9fff]{2,25}?)(?:也?(?:来了|参加了|参与了|在场了)吗)")
_ID = re.compile(r"(?<!\d)(20\d{2}-\d{3,4})(?![\d-])")


@dataclass(frozen=True)
class ChatCompanyIr:
    """保留所问条件，并将自动命中与明确锁场分别传递。"""

    arguments: dict[str, Any]
    label: str
    asked_amounts: tuple[str, ...] = ()

    def binding(self, result: dict[str, Any]) -> dict[str, Any]:
        """仅保存可复用参数和本轮唯一可见场次的稳定引用。"""
        scope = {**self.arguments, "label": self.label}
        rows = result.get("rows") or []
        if len(rows) == 1 and rows[0].get("activity_id"):
            scope["selected_ref"] = _activity_ref(rows[0])
            if (scope.get("activity_refs") or scope.get("recency") == "previous") and scope["view"] != "compare":
                scope["activity_refs"] = [scope["selected_ref"]]
                scope.pop("recency", None)
        return scope


def _activity_ref(row: dict[str, Any]) -> dict[str, str]:
    """使用场次标识和活动日期构成用于续查的引用。"""
    return {key: row[field] for key, field in (("activity_id", "activity_id"), ("on", "date"))
            if row.get(field)}


def _number(value: str | None) -> int:
    """转写时钟中的中文或阿拉伯数字。"""
    if not value or value.isdecimal():
        return int(value or 0)
    digits = "零一二三四五六七八九"
    value = value.replace("两", "二").replace("〇", "零")
    if "十" in value:
        tens, ones = value.split("十")
        return 10 * (digits.index(tens) if tens else 1) + (digits.index(ones) if ones else 0)
    return int("".join(str(digits.index(char)) for char in value))


def _clock(text: str, day: date) -> datetime | None:
    """按北京时间识别明确时钟及所问市场时点。"""
    if market := _AT_TIME.match(text):
        moment = datetime.combine(day, time(9, 30) if market["market"] == "开盘" else time(15), BEIJING)
        return moment - timedelta(microseconds=1) if market["before"] in {"之前", "以前", "前"} else moment
    clock = _COLON.match(text) or _HOUR.match(text)
    if not clock:
        return None
    values = clock.groupdict()
    hour = _number(values["hour"])
    if values.get("part") in {"下午", "晚上", "晚间", "晚"} and hour < 12:
        hour += 12
    minute = 30 if values.get("half") else _number(values.get("minute"))
    try:
        moment = datetime.combine(day, time(hour, minute, _number(values.get("second"))), BEIJING)
    except ValueError as exc:
        raise ValueError("请核对要回看的具体时刻。") from exc
    if re.match(r"^\s*(?:以前|之前|前)", text[clock.end():]):
        moment -= timedelta(microseconds=1)
    return moment


def _when(text: str, reference: date, previous: dict[str, Any]) -> tuple[str | None, list[re.Match[str]]]:
    """区分公开截止与用户要看的活动日期。"""
    stamps = list(_DATE.finditer(text))
    anchored = [
        stamp for stamp in stamps
        if (_CUTOFF.search(text[:stamp.start()]) or _CUTOFF_DAY.match(text[stamp.end():])
            or _clock(text[stamp.end():], reference))
    ]
    if len(anchored) > 1:
        raise ValueError("请为这项查询指定一个资料公开截止。")
    selected = anchored[0] if anchored else (stamps[0] if previous and _BARE_DAY.fullmatch(text) else None)
    if selected:
        day = _parse_day(selected, reference.year)
        following = text[selected.end():]
        moment = _clock(following, day)
        if not moment and re.match(r"^\s*(?:当[天日]\s*)?(?:盘中|盘前|盘后)", following):
            raise ValueError("请补充要回看的具体时刻。")
        activity_days = [stamp for stamp in stamps if stamp is not selected]
        # 单日带精确时间且点名同场时，用户同时指定了活动日期。
        if moment and len(stamps) == 1 and not _LATEST.search(text) and any(
            re.search(pattern, text) for pattern in _TYPE_PATTERNS.values()
        ):
            activity_days = [selected]
        return (moment.isoformat() if moment else day.isoformat()), activity_days
    if not stamps and (relative := re.search(r"(?:当天|当日)(?=开盘|收盘)", text)):
        refs = previous.get("activity_refs") or ([previous["selected_ref"]] if previous.get("selected_ref") else [])
        if len(refs) != 1 or not refs[0].get("on"):
            raise ValueError("请补充这场活动的日期，以便按当天的开盘或收盘时点回看。")
        if moment := _clock(text[relative.start():], date.fromisoformat(refs[0]["on"])):
            return moment.isoformat(), []
    if not stamps and previous:
        if moment := _clock(_SAME_DAY.sub("", text, count=1), reference):
            return moment.isoformat(), []
        if re.search(r"(?:同日|那天|当天)(?:全天|日终)", text):
            return reference.isoformat(), []
    return None, stamps


def _selectors(text: str, dates: list[re.Match[str]], year: int) -> list[dict[str, str]]:
    """为每一侧独立解析日、月份和紧随日期的会型。"""
    all_days = list(_DATE.finditer(text))
    months = [span for span in _MONTH.finditer(text)
              if not any(day.start() <= span.start() < day.end() for day in all_days)]
    stamps = sorted(dates + months, key=lambda match: match.start())
    selectors = []
    for stamp in stamps:
        if stamp.re is _DATE:
            ref = {"on": _parse_day(stamp, year).isoformat()}
        else:
            try:
                ref = {"month": date(int(stamp["year"] or year), int(stamp["month"]), 1).isoformat()[:7]}
            except ValueError as exc:
                raise ValueError("请核对要查的活动月份。") from exc
        tail = text[stamp.end():].lstrip()
        if event_type := next((key for key, pattern in _TYPE_PATTERNS.items()
                               if re.match(rf"(?:的|那场)?(?:{pattern})", tail)), None):
            ref["event_type"] = event_type
        selectors.append(ref)
    if identifier := _ID.search(text):
        if not selectors:
            selectors.append({"activity_id": identifier[1]})
        elif len(selectors) == 1:
            selectors[0]["activity_id"] = identifier[1]
    return selectors


def _business_window(selectors: list[dict[str, str]], text: str, cutoff_day: date) -> dict[str, str] | None:
    """为活动清单生成日期范围，按用户指定选择活动日或公开日。"""
    if not selectors:
        return None
    axis = "published_on" if re.search(r"(?:披露|发布|公开|公布)[了的]?(?:哪些|哪几|.*记录)|按公开(?:日|日期)", text) else "activity_date"
    bounds = []
    for ref in selectors:
        if "on" in ref:
            start = end = date.fromisoformat(ref["on"])
        elif "month" in ref:
            start = date.fromisoformat(ref["month"] + "-01")
            end = start.replace(day=monthrange(start.year, start.month)[1])
        else:
            continue
        bounds.append((start, end))
    if not bounds:
        return None
    start = min(row[0] for row in bounds)
    end = max(row[1] for row in bounds)
    if len(bounds) == 1 and re.search(r"从|起|以来", text):
        end = max(end, cutoff_day)
    return {"axis": axis, "start": start.isoformat(), "end": end.isoformat()}


def _topic(text: str, hint: str | None) -> str | None:
    """从本轮用户语句绑定话题，不把提问中的数字和判断写成事实。"""
    product = _PRODUCT.search(text)
    if product:
        scope = next((name for name, pattern in _TOPICS if re.search(pattern, text)), None)
        return " ".join(filter(None, (re.sub(r"\s+", "", product[0]).upper(), scope)))
    if hint and hint in text:
        value = hint
    elif re.search(_TOPICS[1][1], text):
        value = "客户订单"
    elif match := re.search(r"(?:关于|对|说到|提到|聊到|这场|那场)\s*([\u4e00-\u9fffA-Za-z0-9. ]{2,24}?)"
                            r"(?=吗|呢|怎么说|怎样|怎么看|[？?，,。]|$)", text):
        value = match[1].strip()
    else:
        return None
    if re.search(r"^(?:谁|哪[些家位]|有没有人)|(?:参加|接待|到场)(?:了|名单|人员)?$", value):
        return None
    if re.search(r"确认|属实|真的吗", text) and (amount := _AMOUNT.search(text)) and amount[0] not in value:
        return f"{value} {amount[0]}"
    return value


def ir_request(text: str, symbols: dict[str, str], history: list[dict[str, Any]], now: datetime, *,
               local_only: bool = False, topic_hint: str | None = None, institution_hint: str | None = None,
               view_hint: str | None = None) -> ChatCompanyIr:
    """由真实证券候选和历史查询条件绑定普通聊天所问内容。"""
    codes = set(symbols.values())
    if len(codes) > 1:
        raise ValueError("请为这项查询指定一家沪深 A 股公司。")
    previous = history[-1] if history else {}
    symbol = next(iter(codes), None) or previous.get("symbol")
    if not symbol or not re.fullmatch(r"\d{6}\.(SH|SZ)", symbol):
        raise ValueError("请告诉我想查询的沪深 A 股公司名称或股票代码。")
    if not is_a_share(symbol[:6], symbol[-2:].lower()):
        raise ValueError("机构调研查询适用于沪深 A 股上市公司。")
    if previous and previous["symbol"] != symbol:
        previous = {key: previous[key] for key in ("known_at", "local_only", "window") if key in previous}
    names = [name for name, code in symbols.items() if code == symbol and name in text and not name[0].isdigit()]
    label = max(names, key=len, default=previous.get("label") or symbol)

    today = now.astimezone(BEIJING).date()
    retained_cutoff = previous.get("known_at")
    reference = date.fromisoformat(retained_cutoff[:10]) if retained_cutoff else today
    cutoff, dates = _when(text, reference, previous)
    known_at = cutoff or (None if _NOW.search(text) else retained_cutoff)
    day = date.fromisoformat(known_at[:10]) if known_at else today
    selectors = _selectors(text, dates, day.year)
    types = [key for key, pattern in _TYPE_PATTERNS.items() if re.search(pattern, text)]
    recent = "previous" if _PREVIOUS.search(text) else "latest" if _LATEST.search(text) else None
    fields = [key for key, pattern in _FIELDS.items() if re.search(pattern, text)]
    topic = _topic(text, topic_hint)
    if topic:
        fields = list(dict.fromkeys([*fields, "qas"]))
    if "quote" in fields and not any(key in fields for key in ("qas", "opening", "participants", "hosts")):
        fields.append("qas")
    institution = institution_hint if institution_hint and institution_hint in text else None
    if not institution and "participants" in fields and (match := _INSTITUTION.search(text)):
        institution = match[1].removeprefix("那场").removeprefix("这场").removeprefix("还有")
    if institution and "participants" not in fields:
        fields.append("participants")

    list_wording = bool(_LIST.search(text))
    compare = view_hint == "compare" or len(selectors) == 2 and not list_wording or bool(
        _COMPARE.search(text) and (recent == "previous" or previous.get("view") == "compare")
    )
    listing = not compare and (list_wording or view_hint == "list" and not (fields or _SAME.search(text)))
    if compare:
        view = "compare"
    elif listing:
        view = "list"
    elif topic or "qas" in fields or "opening" in fields:
        view = "topic"
    elif fields or selectors or _SAME.search(text) or recent == "previous":
        view = "detail"
    else:
        view = previous.get("view") or view_hint or ("topic" if recent == "latest" else "list")

    window = previous.get("window")
    if view == "list":
        window = _business_window(selectors, text, day) or window
        selectors = []
        fields = fields or ["schedule"]
    elif selectors:
        if len(selectors) > (2 if view == "compare" else 1):
            raise ValueError("请为本项指定要看的场次，最多对比两场。")
    elif recent != "latest":
        selectors = list(previous.get("activity_refs") or [])
        if not selectors and (recent == "previous" or _SAME.search(text)):
            if selected := previous.get("selected_ref"):
                selectors = [selected]

    if recent == "previous" and not selectors:
        raise ValueError("请告诉我以哪场公开活动为起点，我再查该场之前的记录。")
    if selectors and len(selectors) == 1 and len(types) == 1 and selectors[0].get("on"):
        # 说明公开截止与活动日重合时，尾句的会型也属于明示选择。
        if dates:
            selectors = [{**selectors[0], "event_type": types[0]}]
    if not fields and view != "list":
        fields = previous.get("fields") or (["qas"] if view in {"topic", "compare"} else [])
    if not topic and "qas" in fields and not types and not selectors:
        topic = previous.get("topic")
    elif not topic and not dates and not recent and not _SAME.search(text) and (
        "qas" in fields and fields == previous.get("fields")
    ):
        topic = previous.get("topic")

    arguments: dict[str, Any] = {"symbol": symbol, "view": view}
    if known_at:
        arguments["known_at"] = known_at
    if selectors:
        arguments["activity_refs"] = selectors
    if window:
        arguments["window"] = window
    if not selectors and (types or (not recent and previous.get("event_types"))):
        arguments["event_types"] = types or previous["event_types"]
    if recent == "previous" or recent == "latest" and not selectors:
        arguments["recency"] = recent
    elif not selectors and previous.get("recency") == "latest" and view != "list":
        arguments["recency"] = "latest"
    if topic and view in {"topic", "compare"}:
        arguments["topic"] = topic
    if institution:
        arguments["institution"] = institution
    elif not fields and not dates and previous.get("institution"):
        arguments["institution"] = previous["institution"]
    if fields:
        arguments["fields"] = fields
    if local_only or previous.get("local_only") and not _SOURCES_ONLINE.search(text):
        arguments["local_only"] = True
    values = tuple(re.sub(r"\s+", "", item) for item in _AMOUNT.findall(text))
    return ChatCompanyIr(arguments, label, values)


def ir_options(result: dict[str, Any]) -> list[dict[str, Any]]:
    """把真实场次候选转换为普通聊天可点击选项。"""
    return [{"label": " · ".join(str(part) for part in (
        item.get("date"), IR_TYPE_NAMES.get(item.get("event_type")), item["activity_id"], item.get("title"),
    ) if part), "command": item["activity_id"], "ref": _activity_ref(item)}
            for item in result.get("options") or [] if item.get("activity_id")]


def ir_choice(selection: dict[str, Any], reply: str, now: datetime) -> ChatCompanyIr | None:
    """仅接受本会话签发的唯一候选，并复用原问题的截止限制。"""
    text = reply.strip().rstrip("。？!?")
    stamp = _DATE.fullmatch(text)
    try:
        on = _parse_day(stamp, now.astimezone(BEIJING).year).isoformat() if stamp else None
    except ValueError:
        return None
    matches = [choice for choice in selection["choices"]
               if text in {choice["label"], choice["command"]} or (on and on == choice["ref"].get("on"))]
    if len(matches) != 1:
        return None
    arguments = {key: value for key, value in selection["scope"].items()
                 if key not in {"label", "selected_ref", "recency"}}
    ref = matches[0]["ref"]
    selectors = list(arguments.get("activity_refs") or [])
    if arguments["view"] == "compare" and len(selectors) == 2:
        day = ref.get("on") or ""
        indexes = [pos for pos, old in enumerate(selectors)
                   if (old.get("on") == day or old.get("month") == day[:7] or old.get("activity_id") == ref["activity_id"])]
        if len(indexes) != 1:
            return None
        selectors[indexes[0]] = ref
    else:
        selectors = [ref]
    arguments["activity_refs"] = selectors
    return ChatCompanyIr(arguments, selection["scope"]["label"])


def _proof(evidence: dict[str, Any], pages: list[int] | None = None, label: str = "记录原文") -> str:
    """只从后端认可的正式证据构建物理页链接。"""
    url = str(evidence.get("url") or "")
    parsed = urlsplit(url)
    if pages:
        first, last = int(pages[0]), int(pages[-1])
        label = f"第 {first}–{last} 页" if first != last else f"第 {first} 页"
        parsed = parsed._replace(fragment=f"page={first}")
    if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username:
        return f"[{label}]({parsed.geturl()})"
    return label if pages else ""


def _publication(evidence: dict[str, Any]) -> str:
    """按公布证据精度展示日期或北京时间。"""
    when = evidence.get("published_at") or evidence.get("disclosure_date")
    if not when:
        return ""
    value = str(when).replace("T", " ")
    if evidence.get("precision") in {"day", "date"}:
        return value[:10]
    if evidence.get("precision") == "minute":
        return value[:16]
    return value[:19]


def _activity_when(row: dict[str, Any]) -> str:
    """保留实际活动日期和时段，并支持跨日调研。"""
    start, end = row.get("date"), row.get("end_date")
    start_time = str(row.get("start_time") or "").rsplit("T", 1)[-1][:5]
    end_time = str(row.get("end_time") or "").rsplit("T", 1)[-1][:5]
    if not start:
        return "活动日期待核"
    if end and end != start:
        return f"{start} {start_time} 至 {end} {end_time}".strip()
    span = "–".join(filter(None, (start_time, end_time)))
    return f"{start} {span}".strip()


def _gap_messages(gaps: list[Any]) -> list[str]:
    """收集服务提供的证据缺口。"""
    return list(dict.fromkeys(
        str(message) for item in gaps
        if (message := item.get("message") if isinstance(item, dict) else item)
    ))


def _row_lines(row: dict[str, Any], request: ChatCompanyIr,
               discussion: list[dict[str, Any]] | None = None) -> list[str]:
    """按活动输出出处、名单、公司发言和对应的问答页。"""
    evidence = row.get("evidence") or {}
    institution = request.arguments.get("institution")
    activities = "、".join(row.get("reported_types") or [IR_TYPE_NAMES.get(kind, kind) for kind in (
        row.get("event_types") or [row.get("event_type") or "other"]
    )])
    caption = " · ".join(filter(None, (_activity_when(row), activities, row.get("activity_id"))))
    if when := _publication(evidence):
        caption += f" · 公开于 {when}"
    lines = [f"**{caption}** {_proof(evidence, row.get('time_pages') or row.get('type_pages'))}".strip()]
    if institution and row.get("institution_match_confirmed") is False:
        lines.append(f"该场原文参与名单未列出「{institution}」。")
    elif institution and row.get("institution_match_confirmed") is None:
        lines.append(f"该场现有名单范围不足以确认「{institution}」是否参加。")
    for fact in row.get("question_only") or []:
        amounts = [item for item in fact["values"] if re.sub(r"\s+", "", item) in request.asked_amounts]
        if amounts:
            place = _proof(evidence, fact.get("pages"), "")
            lines.append(f"「{'、'.join(amounts)}」出现在投资者提问里。公司在对应答复中未确认这一数字。 {place}".strip())
    for field, title in (("hosts", "公司接待人员"), ("participants", "参与方")):
        names = [" ".join(filter(None, (party.get("name"), party.get("role"),
                                          _proof(evidence, party.get("pages"), ""))))
                 for party in row.get(field) or []]
        heading = f"名单中与「{institution}」相关的参与方" if institution and field == "participants" else title
        if names:
            lines.append(f"**{heading}** {'、'.join(names)}。")
    parts = [*(row.get("opening") or []), *(row.get("qas") or [])] if discussion is None else discussion
    for part in parts:
        if opening := part.get("text"):
            lines.append(f"**公司开场说明** {opening} {_proof(evidence, part.get('pages'), '')}".strip())
            continue
        number = part.get("number")
        suffix = f" {number}" if number else ""
        if q := part.get("question"):
            lines.append(f"**投资者提问{suffix}** {q['text']} {_proof(evidence, q.get('pages'), '')}".strip())
        if a := part.get("answer"):
            lines.append(f"**公司答复{suffix}** {a['text']} {_proof(evidence, a.get('pages'), '')}".strip())
    return lines


def ir_text(request: ChatCompanyIr, result: dict[str, Any]) -> str:
    """以正式记录及页码交付回答，可见性和未覆盖字段均由回执决定。"""
    when = str(result.get("known_at") or request.arguments.get("known_at") or "").replace("T", " ")[:19]
    until = f"截至北京时间 {when}，" if when else ""
    rows, notices, records = (result.get(key) or [] for key in ("rows", "notices", "records"))
    status = result.get("status")
    if status == "ambiguous":
        return "查到多份可能对应的活动记录。请选择你想查看的场次。"
    fields = request.arguments.get("fields") or ["qas"]
    want_discussion = bool({"qas", "opening", "quote"}.intersection(fields))
    comparison = (result.get("comparison") or {}) if want_discussion else {}
    if summary := result.get("summary"):
        lead = str(summary)
    elif conclusion := comparison.get("summary") or comparison.get("reason"):
        lead = f"{until}{conclusion}"
    elif rows:
        lead = f"{until}查到{request.label}的正式活动记录。"
    elif status == "no_event":
        lead = f"{until}已核查的范围内没有符合条件的活动记录。"
    elif notices:
        lead = f"{until}能核到{request.label}的活动预告，活动记录或所问发言仍待核实。"
    else:
        lead = f"{until}尚无可交付的{request.label}正式活动记录或所问答复。"
    sections = [lead]
    for index, row in enumerate(rows):
        discussion = comparison.get(("earlier", "later")[index]) if len(rows) == 2 else None
        sections.append("\n\n".join(_row_lines(row, request, discussion if want_discussion else [])))
    for title, entries in (("已公开的活动预告", notices), ("已核到目录，正文待核", records)):
        if entries:
            lines = []
            for item in entries:
                schedule = item.get("schedule") or {}
                line = f"- {_publication(item)} {item.get('title') or ''} {_proof(item, schedule.get('pages'))}".rstrip()
                if schedule:
                    line += f"。预告安排在 {_activity_when(schedule)}。"
                lines.append(line)
            sections.append(f"**{title}**\n\n" + "\n".join(lines))
    gaps = _gap_messages([*(result.get("gaps") or []), *(gap for row in rows for gap in row.get("gaps") or [])])
    if gaps:
        sections.append("\n".join(f"- {message}" for message in gaps))
    return "\n\n".join(sections)
