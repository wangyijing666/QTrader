"""按物理页提取正式活动记录、参与人及公司问答。"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
import re
from typing import Literal, TypedDict
from unicodedata import normalize

from client.services.company_event_contract import EventDocument
from client.services.company_ir_contract import IrType

PersonKind = Literal["institution", "person", "group", "unknown"]
ParticipantScope = Literal["named", "attachment", "attachment_missing", "anonymous", "mixed", "missing"]
_EAST_ASIAN = r"\u3400-\u9fff"
_ATTACHED = re.compile(r"(?:见|参见|详见|见后附).{0,12}(?:附件|附表|附录|清单|名单)|(?:附件|附表|附录)详列")
_GROUP = re.compile(
    r"^(?:(?:参[与加会]|通过|来自|出席).{0,95}(?:投资者|股东|分析师)|"
    r"(?:网上|线上|线下|现场|个人|全体|机构及个人|中小|与会|参会|广大|部分|相关)*(?:投资者|股东))$"
)
_INSTITUTION = re.compile(r"基金|资管|证券|资产管理|投资|金融|[银銀]行|保险|资本|信托|财务公司|养老金|"
                          r"Asset|Capital|Securities|Investment|Management|Group|Limited|Ltd\b|LLC|Bank|Inc\b", re.I)
_HOST_ROLE = re.compile(
    r"(?P<role>.*?(?:董事会秘书|董秘|财务总监|财务负责人|证券事务代表|"
    r"投资者关系负责人|投资者关系经理|首席执行官|首席财务官|"
    r"董事长|董事|副总经理|总经理|副总裁|总裁|独立董事))"
    r"[ \t：:]*(?P<name>[\u3400-\u9fff·]{2,5}?)(?:先生|女士)?(?:等)?$"
)
_CHECKS = "√✓✔☑■▣"
_UNCHECKED = "□☐"
_TYPE_WORDS: tuple[tuple[IrType, str], ...] = (
    ("research", r"特定对象调研|现场调研|机构调研|实地调研"),
    ("site_visit", r"现场参观|参观考察"),
    ("earnings_meeting", r"业绩(?:说明|交流|发布)会|年报说明会"),
    ("roadshow", r"路演"),
    ("call", r"电话(?:会议|交流|沟通)|电话会|电话调研|电话连线"),
    ("online_reception", r"集体接待日|网上接待日|网络接待日|线上接待日|投资者网上接待"),
)
_TITLE = re.compile(r"投资者关系活动(?:情况)?(?:记录表|记录|纪要)|投资者交流活动(?:记录表|纪要)")
_CODE = re.compile(r"(?:证券|股票)代码\s*[:：]?\s*(\d{6})(?!\d)")
_IDENTIFIER = re.compile(r"(?:记录|活动)?编\s*号\s*[:：]\s*([A-Z0-9]+(?:[-－—][A-Z0-9]+)+|\d{2,})", re.I)
_DATE = re.compile(r"(?P<year>20\d{2})\s*[年/.\-]\s*(?P<month>\d{1,2})\s*[月/.\-]\s*(?P<day>\d{1,2})(?:\s*日)?")
_NEXT_DATE = re.compile(
    r"\s*(?:[-—–－~～至到]{1,2})\s*(?:(?P<year>20\d{2})\s*[年/.\-]\s*)?"
    r"(?:(?P<month>\d{1,2})\s*[月/.\-]\s*)?(?P<day>\d{1,2})(?:\s*日|(?!\d|[：:]))"
)
_CLOCK = re.compile(r"(?:(上午|下午|晚上|早上|中午)[ \t]*)?(?<!\d)(\d{1,2})[：:](\d{2})(?!\d)")
_ATTACHMENT = re.compile(r"(?m)^[ \t]*(?:附件|附表|附录)[ \t]*(?:[：:][ \t]*|$)")
_ANNEX_NAMES = re.compile(r"(?m)(?:^[ \t]*|(?<=[：:])[ \t]*)(?:参与|参加|调研|参会)(?:单位|机构)"
                          r"(?:名称|名单)?[ \t]*[：:]?[ \t]*")
_ANNEX_END = re.compile(r"(?m)^[ \t]*(?:备注[：:]|说明[：:]|(?:合计|总计)[ \t：:]|"
                        r"(?:日期[ \t：:]*)?20\d{2}年\d{1,2}月\d{1,2}日[ \t]*$)")
_TAIL = re.compile(
    r"(?m)^[ \t]*(?:(?:[一二三四五六七八九十]+[、.．][ \t]*)?(?:会议结束|交流结束|活动结束)"
    r"|备注[：:]|是否涉及\s*应披露|交流过程中[，,]|附件清单|签署日期|日期[ \t：:]+20\d{2})"
)
_MARK = re.compile(
    r"(?im)^[ \t]*(?:(?P<q>Q|提问|问题|问)[ \t]*(?P<q_no>\d{1,3})?[ \t]*[：:、]"
    r"|(?P<a>A|答复|回答|回复|答)[ \t]*(?P<a_no>\d{1,3})?[ \t]*[：:、]"
    r"|(?P<section>(?:[一二三四五六七八九十]+[、.．][ \t]*)?"
    r"(?:公司(?:高管|管理层|经营情况介绍)|(?:公司)?管理层(?:开场|总结)|开场(?:说明|发言)|"
    r"(?:投资者)?问答环节|互动问答|问答交流|交流的主要问题及答复|Q\s*&\s*A)"
    r"[^\n]*)$)"
)
_PARAGRAPH = re.compile(r"(?<=[。！？])[ \t]*\n[ \t]*(?=(?:\d{1,2}[、．.]|[^。！？\n]{1,8}[：:]|"
                        r"20\d{2}\s*年[^。！？\n]{0,12}(?:季度|半年)|展望\s*20\d{2}|针对\s*20\d{2}))")


@dataclass(frozen=True)
class IRPassage:
    """保留原文文本及 PDF 物理页位置。"""

    text: str
    pages: tuple[int, ...]


@dataclass(frozen=True)
class IRPerson:
    """一位接待人、参与方或原文明确的匿名参与群体。"""

    name: str
    role: str | None
    kind: PersonKind
    pages: tuple[int, ...]


@dataclass(frozen=True)
class IRExchange:
    """独立标记投资者提问和同一记录中给出的公司答复。"""

    number: str | None
    question: IRPassage | None
    answer: IRPassage


@dataclass(frozen=True)
class IRActivity:
    """仅表示所用正式原文记载的场次，不从公布时点倒推活动时间。"""

    document: EventDocument
    activity_id: str
    start_date: date | None
    end_date: date | None
    start_time: time | None
    end_time: time | None
    event_types: tuple[IrType, ...]
    reported_types: tuple[str, ...]
    time_pages: tuple[int, ...]
    type_pages: tuple[int, ...]
    participants: tuple[IRPerson, ...]
    hosts: tuple[IRPerson, ...]
    participant_scope: ParticipantScope
    questions: tuple[IRExchange, ...]
    opening: tuple[IRPassage, ...]


def _clean(value: str) -> str:
    parts = value.strip().splitlines()
    if not parts:
        return ""
    out = parts[0].strip()
    for line in parts[1:]:
        line = line.strip()
        if not line:
            continue
        if out and re.search(r"[A-Za-z0-9]$", out) and re.match(r"[A-Za-z0-9]", line):
            out += " "
        out += line
    return re.sub(rf"(?<=[{_EAST_ASIAN}])[ \t]+(?=[{_EAST_ASIAN}])", "", out)


class _PagedText:
    """将版式文字的坐标映射回物理页。"""

    def __init__(self, pages: tuple[str, ...]) -> None:
        parts = []
        self.starts = []
        offset = 0
        for index, value in enumerate(pages, 1):
            page = value.replace("\r\n", "\n").replace("\r", "\n").strip()
            page = re.sub(rf"^{index}[ \t]*\n|\n[ \t]*{index}$", "", page)
            self.starts.append(offset)
            parts.append(page)
            offset += len(page) + 1
        self.text = "\n".join(parts)

    def passage(self, start: int, stop: int) -> IRPassage:
        """物理页覆盖片段中的非空字符。"""
        raw = self.text[start:stop]
        value = raw.strip()
        if not value:
            return IRPassage("", ())
        first = bisect_right(self.starts, start + len(raw) - len(raw.lstrip()))
        last = bisect_right(self.starts, start + len(raw.rstrip()) - 1)
        return IRPassage(_clean(value), tuple(range(first, last + 1)))


def _form_label(*labels: str) -> re.Pattern[str]:
    forms = "|".join(r"\s*".join(label) for label in labels)
    return re.compile(rf"(?m)^[ \t]*(?:{forms})[ \t：:]*")


_FORM = {
    "types": _form_label("投资者关系活动类别", "投资者关系活动类型", "活动类别", "活动形式"),
    "participants": _form_label("参与单位名称及人员姓名", "参与单位名称及人员", "参与单位名称", "参加单位及人员",
                                "参与机构名称", "参会机构", "参与单位", "参加人员", "调研对象"),
    "when": _form_label("活动时间", "会议时间", "调研时间", "时间"),
    "place": _form_label("活动地点", "会议地点", "地点"),
    "hosts": _form_label("上市公司接待人员姓名", "上市公司接待人员", "公司接待人员", "接待人员", "出席人员"),
    "content": _form_label("投资者关系活动主要内容介绍", "投资者关系活动主要内容", "活动主要内容", "活动内容"),
}


def _form_sections(text: str, header_end: int) -> dict[str, tuple[int, int]]:
    matches = sorted((match.start(), match.end(), key) for key, pattern in _FORM.items()
                     if (match := pattern.search(text, 0, header_end)))
    return {key: (end, matches[index + 1][0] if index + 1 < len(matches) else header_end)
            for index, (_, end, key) in enumerate(matches)}


def _day(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _dates(value: str) -> tuple[date | None, date | None]:
    first = _DATE.search(value)
    if first is None:
        return None, None
    year, month, day = (int(first[key]) for key in ("year", "month", "day"))
    start = _day(year, month, day)
    lead = _NEXT_DATE.match(value, first.end())
    if lead is None:
        separate = _DATE.search(value, first.end())
        if separate is None:
            return start, start
        between = value[first.end():separate.start()]
        if not re.search(r"至|到|~|～|—|－|–|-", between):
            return start, start
        lead = separate
    end = _day(int(lead["year"] or year), int(lead["month"] or month), int(lead["day"]))
    return start, end if end and start and end >= start else None


def _clocks(value: str) -> tuple[time | None, time | None]:
    clocks: list[time | None] = []
    meridiem = ""
    for match in _CLOCK.finditer(value):
        meridiem = match[1] or meridiem
        hour, minute = int(match[2]), int(match[3])
        if 0 < hour < 12 and meridiem in ("下午", "晚上", "中午"):
            hour += 12
        try:
            clocks.append(time(hour, minute))
        except ValueError:
            clocks.append(None)
        if len(clocks) == 2:
            break
    padded = clocks + [None, None]
    return padded[0], padded[1]


def _categories(value: str) -> tuple[tuple[IrType, ...], tuple[str, ...]]:
    selected = tuple(_clean(match[1]) for match in re.finditer(
        rf"[{_CHECKS}]\s*([^{_CHECKS}{_UNCHECKED}\r\n]+)", value
    ) if match[1].strip())
    if not selected and value and not any(token in value for token in _UNCHECKED):
        selected = (_clean(value),)
    kinds: list[IrType] = []
    for label in selected:
        matches = [kind for kind, pattern in _TYPE_WORDS if re.search(pattern, label)]
        kinds.extend(matches or ["other"])
    return tuple(dict.fromkeys(kinds)), selected


def _member_name(value: str) -> str:
    return value.strip(" ；;、。:\n\t：")


def _member(passage: IRPassage) -> IRPerson | None:
    name = _member_name(passage.text)
    if not name or name in {"无", "不适用", "/", "-", "—"} or name.isdecimal():
        return None
    if _GROUP.fullmatch(name):
        kind: PersonKind = "group"
    elif _INSTITUTION.search(name):
        kind = "institution"
    elif name.endswith(("先生", "女士")):
        kind = "person"
    else:
        kind = "unknown"
    return IRPerson(name, None, kind, passage.pages)


def _members(paged: _PagedText, start: int, stop: int, *, rows: bool = False) -> tuple[IRPerson, ...]:
    block = paged.text[start:stop]
    separator = r"[^；;、\n]+" if rows or not re.search(r"[；;]", block) else r"[^；;]+"
    people = [_member(paged.passage(start + match.start(), start + match.end())) for match in re.finditer(separator, block)]
    return tuple(person for person in people if person is not None)


def _participants(paged: _PagedText, section: tuple[int, int], end_of_header: int) -> tuple[tuple[IRPerson, ...], ParticipantScope]:
    start, stop = section
    label = paged.passage(start, stop).text
    if _ATTACHED.search(label):
        attachment = _ATTACHMENT.search(paged.text, end_of_header)
        heading = _ANNEX_NAMES.search(paged.text, attachment.start()) if attachment else None
        if not heading:
            return (), "attachment_missing"
        end = _ANNEX_END.search(paged.text, heading.end())
        names = _members(paged, heading.end(), end.start() if end else len(paged.text), rows=True)
        return (names, "attachment") if names else ((), "attachment_missing")
    members = _members(paged, start, stop)
    if not members:
        return (), "missing"
    grouped = sum(person.kind == "group" for person in members)
    if grouped:
        return members, "anonymous" if grouped == len(members) else "mixed"
    return members, "named"


def _hosts(paged: _PagedText, start: int, stop: int) -> tuple[IRPerson, ...]:
    hosts = []
    for match in re.finditer(r"[^；;\n]+", paged.text[start:stop]):
        passage = paged.passage(start + match.start(), start + match.end())
        if role := _HOST_ROLE.fullmatch(passage.text):
            hosts.append(IRPerson(role["name"], role["role"], "person", passage.pages))
        elif named := re.fullmatch(rf"([{_EAST_ASIAN}·]{{2,5}}?)(?:先生|女士)?(?:等)?", passage.text):
            hosts.append(IRPerson(named[1], None, "person", passage.pages))
        elif passage.text and passage.text not in {"无", "不适用", "/", "-", "—"}:
            hosts.append(IRPerson(passage.text, None, "unknown", passage.pages))
    return tuple(hosts)


def _remarks(paged: _PagedText, start: int, stop: int) -> list[IRPassage]:
    points = [start, *[m.end() for m in _PARAGRAPH.finditer(paged.text, start, stop)], stop]
    return [passage for begin, end in zip(points, points[1:]) if (passage := paged.passage(begin, end)).text]


def _exchanges(paged: _PagedText, content: int) -> tuple[tuple[IRExchange, ...], tuple[IRPassage, ...]]:
    endings = [match.start() for marker in (_TAIL, _ATTACHMENT) if (match := marker.search(paged.text, content))]
    stop = min(endings, default=len(paged.text))
    marks = list(_MARK.finditer(paged.text, content, stop))
    opening = _remarks(paged, content, marks[0].start() if marks else stop)
    exchanges = []
    question: IRPassage | None = None
    question_number = None
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else stop
        passage = paged.passage(mark.end(), end)
        if mark["q"]:
            question, question_number = passage, mark["q_no"]
        elif mark["a"] and passage.text:
            number = mark["a_no"] or question_number
            related = question if question_number in (None, number) else None
            exchanges.append(IRExchange(number, related, passage))
            question, question_number = None, None
        elif mark["section"]:
            opening.extend(_remarks(paged, mark.end(), end))
            question, question_number = None, None
    return tuple(exchanges), tuple(opening)


def parse_ir_document(doc: EventDocument) -> IRActivity | None:
    """从正式调研 PDF 读取场次、名册和逐段证据。"""
    if not doc.pages:
        return None
    paged = _PagedText(doc.pages)
    header = paged.text[:1800]
    if not _TITLE.search(header):
        return None
    if (code := _CODE.search(header)) and code[1] != doc.article.code.split(".")[0]:
        return None
    content = _FORM["content"].search(paged.text)
    first_qa = _MARK.search(paged.text)
    header_end = content.end() if content else first_qa.start() if first_qa else len(paged.text)
    sections = _form_sections(paged.text, header_end)
    title_id = _IDENTIFIER.search(header)
    when = paged.passage(*sections.get("when", (0, 0)))
    types = paged.passage(*sections.get("types", (0, 0)))
    start_date, end_date = _dates(when.text)
    start_time, end_time = _clocks(when.text)
    event_types, reported_types = _categories(types.text)
    participants, scope = _participants(paged, sections.get("participants", (0, 0)), header_end)
    hosts = _hosts(paged, *sections.get("hosts", (0, 0)))
    questions, opening = _exchanges(paged, header_end)
    return IRActivity(doc, normalize("NFKC", title_id[1]).replace("—", "-") if title_id else doc.article.upstream_id,
                      start_date, end_date, start_time, end_time, event_types, reported_types,
                      when.pages, types.pages, participants, hosts, scope, questions, opening)


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", value)).casefold()


def match_ir_institution(activity: IRActivity, name: str) -> tuple[IRPerson, ...]:
    """按已核名单搜索名称片段，保留所匹配的各自原文实体。"""
    key = _compact(name)
    aliases = {"摩根士丹利": "morganstanley", "高盛": "goldmansachs", "贝莱德": "blackrock"}
    return tuple(person for person in activity.participants if key and person.kind != "group"
                 and (key in _compact(person.name)
                      or (key in aliases and aliases[key] in _compact(person.name))))


IREvidence = IRPassage | IRExchange

_PRODUCTS = re.compile(r"(?<![a-z0-9.])(?:\d+(?:\.\d+)?[gt](?![a-z0-9])|[a-z]{2,}\d[a-z0-9]*|"
                       r"cpo|npo|xpo|dsp|fau|oio|pcie|cxl|serdes|retimer)(?![a-z0-9])", re.I)
_AMOUNTS = re.compile(r"(?<![.\d])(?!(?:19|20)\d{2}年)(?:\d{3,})(?![a-z.\d])", re.I)
_REGIONS = re.compile(r"泰国|新加坡|越南|马来西亚|墨西哥|印度尼西亚|美国|德国|中国|日本|韩国|国内|海外|境内|境外|欧洲|北美|东南亚")
_DIMENSIONS = {
    "delivery": (r"出货|交付|起量|放量", r"出货|交付|起量|放量"),
    "demand": (r"需求|砍单|削单|订单", r"需求|下修|下调|砍单|订单"),
    "specific_orders": (r"具体客户|逐家客户|逐一.{0,8}客户|客户.{0,8}订单.{0,4}(?:明细|细节)",
                        r"具体客户|客户.{0,12}商业秘密|逐一(?:回应|披露)|逐家|客户订单(?:明细|细节)"),
    "revenue_share": (r"收入.{0,2}(?:占比|比例)|营收.{0,2}(?:占比|比例)|占(?:营业)?收入",
                      r"收入.{0,2}(?:占比|比例)|营收.{0,2}(?:占比|比例)|占(?:营业)?收入|具体比例不方便量化"),
    "production": (r"量产|方案成熟|研发生态", r"研发|成熟|量产|下一代|技术.{0,6}应用"),
    "capacity": (r"产能|扩建|扩产|工厂", r"产能|厂区|工厂|扩建|扩产|爬坡"),
    "gross_margin": (r"毛利率", r"毛利率"),
    "net_margin": (r"净利率|净利润率", r"净利率|净利润率"),
}
_STOP = re.compile(r"[^a-z0-9.\u3400-\u9fff]+|(?:请问|问一下|能否|有没有|想了解|怎么说|有没有说|说了什么|"
                   r"管理层|最新一次|有何变化|是否|哪些|发生了|怎么看|具体怎样|关于|的情况|的细节)")
_BATCH = re.compile(r"(?:早)?已(?:经)?批量(?:出货|交付)|正在批量交付|已实现.{0,6}出货")
_RAMP = re.compile(r"(?:正在|持续)起量")
_FIRM_ACTUAL = re.compile(f"{_BATCH.pattern}|{_RAMP.pattern}")
_NOT_ACTUAL = re.compile(r"(?:尚未|并未|预计|有望|计划).{0,8}(?:批量出货|起量|出货扩大|批量交付)")
_OUTPUT_SCALE = re.compile(r"出货(?:规模|量)?(?:持续|进一步|有所)?(?:扩大|增加|增长|提高)|"
                           r"(?:同比|环比)(?:持续|有所)?(?:增长|增加).{0,7}出货")
_REVENUE_GROWTH = re.compile(r"收入(?:进一步)?加速|收入增速.{0,5}(?:提升|提高|加快)|收入增势.{0,5}加快")
_INDUSTRY = re.compile(r"行业(?:总体|整体|总)?(?:的)?(?:[a-z0-9.、/]{2,20}(?:产品)?(?:的)?)?需求|"
                       r"(?:总体|整体)行业(?:的)?(?:[a-z0-9.、/]{2,20}(?:的)?)?需求|"
                       r"行业(?:[a-z0-9.、/]{2,20})?(?:总需求|总量)")
_UNCHANGED = re.compile(r"仍在.{0,8}(?:原预测|原预期)|仍维持.{0,15}(?:此前|之前|原有|原来)|"
                        r"(?:与|和|同)(?:此前|之前|原有|原先).{0,24}(?:没有变化|基本一致|持平)|"
                        r"(?:整体|行业|总体|总需求).{0,12}(?:未发生变化|没有变化|保持不变)")
_STRUCTURE = re.compile(r"客户.{0,12}结构|结构.{0,10}客户|个别客户存在产品结构|部分客户.{0,8}(?:上调|下调)")
_FORECAST = re.compile(r"预计|预期|预测|有望|展望|指引|目标|计划|规划")
_REVISE = re.compile(
    r"(?:预期|预测|预估|指引|计划|规划|目标)(?:由[^，,。]{2,22}|已|明确|进一步|较此前|较上次)?"
    r"(?P<after>上调|下调|上修|下修|调高|调低)"
    r"|(?P<before>上调|下调|上修|下修|调高|调低)[^，,。]{0,30}行业(?:整体|总体)?需求(?:的)?(?:预测|预期|指引|预估)"
)
_YEAR = re.compile(r"(?<!\d)(20\d{2})年|(?<!\d)(\d{2})年|(今年|明年|后年)")
_CLAUSE = re.compile(r"[^。！？；]+")
_SEGMENT = re.compile(r"[^。！？；，,]+")
_SCOPE_CONTINUATION = re.compile(r"^(?:与|同|和)(?:此前|之前|原有|上次)|^(?:仍|依然|继续)(?:维持|在|保持)|^基本(?:一致|不变)")
_PERIOD = re.compile(r"(?<!\d)(?:(20\d{2}|\d{2})年|(今年|明年|后年))(全年度?|上半年|下半年|前三季度|第?[一二三四1-4]季度)?")
_QUARTER = re.compile(r"(?<!\d)(20\d{2}|\d{2})q([1-4])")
_MARGIN_RANGE = re.compile(r"(?:预计(?:为|在|达到)?|有望(?:达到|维持在)|目标(?:为)?|区间(?:为)?|(?:维持|保持)在|达到|为|在)"
                           r"(?P<low>\d{1,2}(?:\.\d+)?)%?(?:[-—–~至到])(?P<high>\d{1,2}(?:\.\d+)?)%")
_GENERAL = (
    ("gross_margin", "公司整体毛利率", r"毛利率"),
    ("net_margin", "公司整体净利率", r"净利率|净利润率"),
    ("capacity", "产能计划", r"产能|扩建产线|扩产|年产|月产"),
)
_OUTSIDE_SCOPE = re.compile(r"行业(?:整体|平均|普遍)?(?:的)?(?:毛利率|净利率|产能)|"
                            r"(?:同行|对手|供应商|客户)(?:的)?(?:毛利率|净利率|产能)|"
                            r"(?:子公司|合营公司|事业部|分部|业务线)(?:的)?(?:毛利率|净利率|产能)")


def _query_words(query: str) -> set[str]:
    return {chunk[index:index + 2] for chunk in _STOP.split(query) if len(chunk) >= 2
            for index in range(len(chunk) - 1)}


def _evidence_text(item: IREvidence) -> str:
    return item.answer.text if isinstance(item, IRExchange) else item.text


def _topic_rank(item: IREvidence, query: str, products: set[str], numbers: set[str],
                regions: set[str], dimensions: set[str], words: set[str]) -> int:
    answer = _compact(_evidence_text(item))
    question = _compact(item.question.text) if isinstance(item, IRExchange) and item.question else ""
    text = question + " " + answer
    product_hits = len(products & set(_PRODUCTS.findall(text)))
    number_hits, region_hits = len(numbers & set(_AMOUNTS.findall(text))), len(regions & set(_REGIONS.findall(text)))
    if products and not product_hits:
        return 0
    if regions and not region_hits and not number_hits:
        return 0
    hits = sum(bool(re.search(_DIMENSIONS[k][1], text)) for k in dimensions)
    if dimensions and not hits and not number_hits:
        return 0
    for strict in dimensions & {"revenue_share", "specific_orders"}:
        if not re.search(_DIMENSIONS[strict][1], text):
            return 0
    exact = int(query in text)
    if not (exact or products or dimensions or numbers or regions):
        overlap = sum(word in text for word in words)
        minimum = max(1, (len(words) + 1) // 2)
        return overlap if overlap >= minimum else 0
    if numbers and not (number_hits or hits or region_hits or product_hits):
        return 0
    actual = bool(_FIRM_ACTUAL.search(answer) or _OUTPUT_SCALE.search(answer))
    if "delivery" not in dimensions:
        actual = False
    return (exact * 7 + product_hits * 5 + number_hits * 8 + region_hits * 6 + hits * 4
            + sum(p in set(_PRODUCTS.findall(answer)) for p in products) + int(actual) * 3)


def match_ir_topic(activity: IRActivity, topic: str | None, fields: Sequence[str] = ()) -> tuple[IREvidence, ...]:
    """定位与明确主题有关的整段证据，保留证据里各自的原始角色。"""
    opening = activity.opening if not fields or {"opening", "quote"}.intersection(fields) else ()
    questions = activity.questions if not fields or {"qas", "quote"}.intersection(fields) else ()
    evidence: tuple[IREvidence, ...] = (*opening, *questions)
    query = _compact(topic or "")
    if not query:
        return evidence
    dimensions = {name for name, (user, _) in _DIMENSIONS.items() if re.search(user, query)}
    products = set(_PRODUCTS.findall(query))
    numbers = set(_AMOUNTS.findall(query))
    regions = set(_REGIONS.findall(query))
    words = _query_words(query)
    scored = [(score, index) for index, item in enumerate(evidence)
              if (score := _topic_rank(item, query, products, numbers, regions, dimensions, words))]
    return tuple(evidence[index] for _, index in sorted(scored, key=lambda pair: (-pair[0], pair[1]))[:8])


class IRComparison(TypedDict):
    """两个已核活动之间的证据及可证结论。"""

    status: Literal["actual_progress", "same_forecast_scope", "different_scope", "insufficient"]
    summary: str
    earlier: tuple[IREvidence, ...]
    later: tuple[IREvidence, ...]
    shared_axes: tuple[str, ...]
    notes: tuple[str, ...]


def _years(value: str, activity_day: date | None) -> set[int]:
    relative = {"今年": 0, "明年": 1, "后年": 2}
    out = set()
    for year, short, term in _YEAR.findall(value):
        if year or short:
            out.add(int(year) if year else 2000 + int(short))
        elif activity_day:
            out.add(activity_day.year + relative[term])
    return out


def _industry_statement(items: tuple[IREvidence, ...], product: str, activity_day: date | None) -> dict[int, list[IREvidence]]:
    by_year: dict[int, list[IREvidence]] = {}
    for item in items:
        for match in _CLAUSE.finditer(_compact(_evidence_text(item))):
            clause = match[0]
            if not _INDUSTRY.search(clause) or product not in _PRODUCTS.findall(clause):
                continue
            for year in _years(clause, activity_day):
                if _FORECAST.search(clause) or (activity_day is not None and year > activity_day.year):
                    entries = by_year.setdefault(year, [])
                    if item not in entries:
                        entries.append(item)
    return by_year


def _delivery_details(items: tuple[IREvidence, ...], product: str) -> tuple[bool, bool, bool, bool]:
    values = [_compact(_evidence_text(item)) for item in items]
    related = [part for value in values for part in _SEGMENT.findall(value)
               if product in _PRODUCTS.findall(part) and not _NOT_ACTUAL.search(part)]
    return (any(_BATCH.search(text) for text in related),
            any(_RAMP.search(text) for text in related),
            any(_OUTPUT_SCALE.search(text) and not re.search(r"预计|有望", text) for text in related),
            any(_REVENUE_GROWTH.search(text) and not re.search(r"预计|有望", text) for text in related))


def _development_scope(items: tuple[IREvidence, ...], product: str) -> set[str]:
    scopes = set()
    quantity_word = re.escape(product)
    for item in items:
        for line in _CLAUSE.findall(_compact(_evidence_text(item))):
            if product not in _PRODUCTS.findall(line):
                continue
            if re.search(r"方案.{0,10}成熟", line):
                scopes.add("方案预计成熟" if _FORECAST.search(line) else "方案成熟情况")
            if re.search(r"研发", line):
                scopes.add("研发进度")
            if re.search(r"硅光|技术.{0,10}应用|下一代技术", line):
                scopes.add("技术应用")
            if re.search(rf"{quantity_word}(?:的|产品)?[^，,]{{0,12}}量产|量产[^，,]{{0,12}}{quantity_word}", line):
                scopes.add("量产")
    return scopes


def _scope_text(statements: Iterable[str], marker: str) -> list[str]:
    out = []
    for statement in statements:
        for sentence in _CLAUSE.findall(statement):
            parts = _SEGMENT.findall(sentence)
            for index, part in enumerate(parts):
                if re.search(marker, part):
                    end = parts[index + 1:index + 2]
                    if end and _SCOPE_CONTINUATION.match(end[0]):
                        part = f"{part}，{end[0]}"
                    out.append(part)
    return out


def _revision(statements: list[str]) -> str | None:
    for statement in statements:
        if not (match := _REVISE.search(statement)):
            continue
        before = statement[max(0, match.start() - 5):match.start()]
        if re.search(r"尚未|没有|不会|假设|可能|如果|是否", before) or re.search(r"属实|不实|传言|传闻|谣言", statement):
            continue
        return match["after"] or match["before"]
    return None


_ForecastScope = tuple[str, tuple[str, ...], tuple[str, ...]]


def _period(value: str, day: date | None) -> str | None:
    periods = set()
    relative = {"今年": 0, "明年": 1, "后年": 2}
    for year, term, season in _PERIOD.findall(value):
        if not year and not day:
            continue
        if year:
            num = int(year) + (2000 if len(year) == 2 else 0)
        elif day:
            num = day.year + relative[term]
        else:
            continue
        season = "全年" if season == "全年度" else season.removeprefix("第").translate(str.maketrans("1234", "一二三四"))
        periods.add(f"{num} 年{season or '全年'}")
    for year, quarter in _QUARTER.findall(value):
        num = int(year) + (2000 if len(year) == 2 else 0)
        periods.add(f"{num} 年{'一二三四'[int(quarter) - 1]}季度")
    return next(iter(periods)) if len(periods) == 1 else None


def _generic_forecasts(items: tuple[IREvidence, ...], activity: IRActivity, marker: str,
                       query: str) -> dict[_ForecastScope, list[str]]:
    requested_products = set(_PRODUCTS.findall(query))
    requested_regions = set(_REGIONS.findall(query))
    groups: dict[_ForecastScope, list[str]] = {}
    for item in items:
        for statement in _CLAUSE.findall(_compact(_evidence_text(item))):
            if not re.search(marker, statement) or not _FORECAST.search(statement) or _OUTSIDE_SCOPE.search(statement):
                continue
            products = tuple(sorted(set(_PRODUCTS.findall(statement))))
            regions = tuple(sorted(set(_REGIONS.findall(statement))))
            if ((products and not requested_products)
                    or (requested_regions and not requested_regions.intersection(regions))):
                continue
            if period := _period(statement, activity.start_date):
                groups.setdefault((period, regions, products), []).append(statement)
    return groups


def _margin_band(statements: list[str]) -> tuple[Decimal, Decimal] | None:
    bands = {(Decimal(match["low"]), Decimal(match["high"])) for statement in statements
             for match in _MARGIN_RANGE.finditer(statement)}
    if len(bands) != 1:
        return None
    low, high = next(iter(bands))
    return (low, high) if low <= high else None


def _forecast_scope(out: IRComparison, earlier: IRActivity, later: IRActivity, query: str) -> bool:
    for name, title, marker in _GENERAL:
        if not re.search(_DIMENSIONS[name][0], query):
            continue
        first = _generic_forecasts(out["earlier"], earlier, marker, query)
        second = _generic_forecasts(out["later"], later, marker, query)
        common = first.keys() & second.keys()
        if not common and first and second:
            out["status"] = "different_scope"
            out["summary"] = f"两场都提到{title}预期。地区、统计对象或期间未对齐，无法据此确认预期变化。"
            return True
        if len(common) != 1:
            continue
        period, regions, products = scope = next(iter(common))
        out["status"] = "same_forecast_scope"
        out["shared_axes"] = (title, period, *regions, *(product.upper() for product in products))
        subject = f"{period}{'、'.join(regions)}{title}"
        first_scope = _scope_text(first[scope], marker)
        later_scope = _scope_text(second[scope], marker)
        revision = _revision(later_scope)
        if revision:
            move = "上调" if revision in {"上调", "上修", "调高"} else "下调"
            out["summary"] = f"两场对照的是{subject}。较晚记录明确表示{move}这一预期。"
            return True
        before = _margin_band(first_scope) if name != "capacity" else None
        after = _margin_band(later_scope) if name != "capacity" else None
        if before and after:
            heading = f"{subject}预期区间"
            old_range = f"{before[0]:g}%至{before[1]:g}%"
            new_range = f"{after[0]:g}%至{after[1]:g}%"
            if before == after:
                out["summary"] = f"两场披露的{heading}均为 {old_range}。"
            else:
                low_change, high_change = after[0] - before[0], after[1] - before[1]
                direction = ("，区间两端均上移" if low_change > 0 and high_change > 0 else
                             "，区间两端均下移" if low_change < 0 and high_change < 0 else "")
                out["summary"] = f"{heading}从 {old_range} 调整为 {new_range}{direction}。"
        elif any(_UNCHANGED.search(text) for text in later_scope):
            out["summary"] = f"两场对照的是{subject}。较晚记录明确维持原预期。"
        else:
            out["summary"] = f"两场对照的是{subject}。可核材料尚不足以确认预期的变动方向。"
        return True
    return False


def compare_ir_topics(earlier: IRActivity, later: IRActivity, topic: str | None) -> IRComparison:
    """用两侧答复的产品、期间和指标口径给出可证判断。"""
    if earlier.start_date and later.start_date and earlier.start_date > later.start_date:
        earlier, later = later, earlier
    left, right = match_ir_topic(earlier, topic), match_ir_topic(later, topic)
    out: IRComparison = {"status": "insufficient", "summary": "公开记录缺少可核对的同口径表述。",
                         "earlier": left, "later": right, "shared_axes": (),
                         "notes": ("公司答复及明确公司陈述用于对比，投资者提问保留为背景。",)}
    if not left or not right or earlier.document.article.code != later.document.article.code:
        return out
    query = _compact(topic or "")
    products = tuple(dict.fromkeys(_PRODUCTS.findall(query)))
    if len(products) != 1:
        if _forecast_scope(out, earlier, later, query):
            return out
        out["summary"] = "已找到两场相关原文。表述是否变化需进一步核对同一事项、期间和指标口径。"
        return out
    product = products[0]
    label = product.upper()
    if re.search(_DIMENSIONS["demand"][0], query):
        first = _industry_statement(left, product, earlier.start_date)
        second = _industry_statement(right, product, later.start_date)
        shared = sorted(first.keys() & second.keys())
        if len(shared) == 1:
            year = shared[0]
            target_scope = rf"{_INDUSTRY.pattern}|^总需求"
            earlier_scope = _scope_text((_compact(_evidence_text(item)) for item in first[year]), target_scope)
            later_scope = _scope_text((_compact(_evidence_text(item)) for item in second[year]), target_scope)
            later_context = " ".join(_compact(_evidence_text(item)) for item in right)
            out["status"] = "same_forecast_scope"
            out["shared_axes"] = (label, "行业总体需求预期", f"{year} 年")
            direction = _revision(later_scope)
            if direction:
                update = "上调" if direction in ("上调", "上修", "调高") else "下调"
                out["summary"] = f"两场均谈到 {year} 年 {label} 行业总体需求。较晚记录明确表示{update}该口径的预期。"
            elif any(_UNCHANGED.search(text) for text in earlier_scope) and any(
                _UNCHANGED.search(text) for text in later_scope
            ):
                structure = "。较晚一场同时说明了部分客户的结构变化" if _STRUCTURE.search(later_context) else ""
                out["summary"] = f"两场对 {year} 年 {label} 行业总体需求的预期延续此前口径{structure}。"
            else:
                out["summary"] = f"两场均谈到 {year} 年 {label} 行业总体需求，材料尚不足以确认两次预期的变动方向。"
            return out
    if re.search(_DIMENSIONS["delivery"][0], query):
        batch, ramp, _, _ = _delivery_details(left, product)
        _, _, expansion, revenue = _delivery_details(right, product)
        if (batch or ramp) and expansion:
            out["status"] = "actual_progress"
            out["shared_axes"] = (label, "实际出货")
            stages = "并".join(phrase for matched, phrase in ((batch, "已批量出货"), (ramp, "持续起量")) if matched)
            extra = f"，公司同时提到 {label} 产品收入增势" if revenue else ""
            out["summary"] = f"较早一场披露 {label} {stages}，较晚一场披露相关产品出货规模扩大{extra}。"
            return out
    if re.search(_DIMENSIONS["production"][0], query):
        left_scope, right_scope = _development_scope(left, product), _development_scope(right, product)
        if left_scope and right_scope and "量产" not in left_scope & right_scope and left_scope != right_scope:
            out["status"] = "different_scope"
            out["shared_axes"] = (label,)
            out["summary"] = (
                f"两场均谈到 {label}。较早材料涉及{'、'.join(sorted(left_scope))}，"
                f"较晚材料涉及{'、'.join(sorted(right_scope))}。公开材料无法判定量产是否提前。"
            )
            return out
    if _forecast_scope(out, earlier, later, query):
        return out
    out["summary"] = "已找到两场相关原文。当前证据不足以对齐期间、指标、统计对象和表述性质。"
    return out
