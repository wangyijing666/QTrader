"""按公告原文提取限售安排、上市流通和股东减持的可核证事实。"""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from client.services.company_event_contract import EventDocument
from client.services.company_event_facts import (
    _ANNOUNCEMENT,
    _MONEY,
    _NUMBER,
    _SHARES,
    _Hit,
    _Notice,
    _compact,
    _date,
    _evidence,
    _fact,
    _number,
)

_DAY = r"(?:20\d{2}年\d{1,2}月\d{1,2}日|20\d{2}[./-]\d{1,2}[./-]\d{1,2})"
_RANGE = rf"(?P<start>{_DAY})(?:至|到|~|～|-)(?P<end>{_DAY}|\d{{1,2}}月\d{{1,2}}日)"
_SHARE_VALUE = rf"(?P<number>{_NUMBER})(?P<unit>{_SHARES})"
_PERCENT = rf"(?P<number>{_NUMBER})%"
_METHOD = r"(?P<method>(?:集中)?竞价|大宗交易)"
_METHOD_NAME = {"竞价": "集中竞价", "集中竞价": "集中竞价", "大宗交易": "大宗交易"}
_SHARE_SCALE = {"股": 1, "万股": 10_000, "亿股": 100_000_000}
_RELATION = r"(?:首次公开发行前|IPO前|首发前|向特定对象发行|非公开发行|定向发行)"
_SECTION_END = r"\n[ \t]*(?:[一二三四五六七八九十]+[、.]|[（(][一二三四五六七八九十]+[）)])"
_PLAN_HEADING = r"(?:本次)?减持计划(?:的)?主要内容"
_RESULT_HEADING = r"(?:本次)?减持计划(?:的)?(?:实施结果|实施情况|实施进展|进展情况)"
_RAW_DAY = r"20\d{2}\s*(?:年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2})"
_RAW_METHOD = r"(?P<method>集\s*中\s*竞(?:\s*价)?(?:\s*交\s*易)?|大\s*宗\s*交(?:\s*易)?)"
_LISTING_DAY = rf"(?:本次)?(?:解除限售)?(?:股票|股份|限售股)?(?:的)?(?:可)?上市流通(?:日期|时间|日)(?:为|[:：])(?P<stamp>{_DAY})"
_RELEASE_TOTAL = rf"(?:本次)?(?:上市流通(?:的限售(?:股份|股))?|解除限售(?:的)?(?:股份)?)(?:总数|数量)(?:共计|为|[:：]){_SHARE_VALUE}"
_AMENDMENT = r"更正|调整减持计划|延期|更改|补充"
_SUBJECT_ALIAS = (
    r"(?:控股股东|股东|副总经理|董事|监事|实际控制人)"
    r"(?P<holder>(?:(?!控股股东|股东|公告|减持计划)[^。,，；;《》\d()]|\((?!以下简称|下称)[^()]{1,30}\)){2,125}?)"
    r"\((?:以下简称|下称)[:：]?[“「\"][^”」\"]+[”」\"]\)"
)


@dataclass(frozen=True)
class _Text:
    """保存跨页正文及每页起点，匹配结果仍可定位到原 PDF。"""

    value: str
    starts: tuple[int, ...]

    @classmethod
    def from_pages(cls, pages: tuple[str, ...], *, compact: bool = False) -> _Text:
        pieces = []
        starts = []
        offset = 0
        for page in pages:
            raw = unicodedata.normalize("NFKC", page)
            raw = re.sub(r"\r\r?\n|\r", "\n", raw)
            raw = re.sub(r"\A\s*\d{1,3}[ \t]*\n", "", raw, count=1)
            value = _compact(raw) if compact else raw.rstrip() + "\n"
            starts.append(offset)
            pieces.append(value)
            offset += len(value)
        return cls("".join(pieces), tuple(starts))

    def matches(self, pattern: str | re.Pattern[str], start: int = 0, end: int | None = None) -> Iterator[_Hit]:
        stop = len(self.value) if end is None else end
        for match in re.compile(pattern).finditer(self.value, start, stop):
            yield _Hit(bisect_right(self.starts, match.start()), match)

    def find(self, pattern: str | re.Pattern[str], start: int = 0, end: int | None = None) -> _Hit | None:
        return next(self.matches(pattern, start, end), None)


def _digits(raw: str) -> Decimal:
    return Decimal(raw.replace(",", ""))


def _days(notice: _Notice, hit: _Hit | None, start_key: str, end_key: str) -> None:
    if hit is None:
        return
    start_raw = hit.match["start"]
    start = _date(start_raw)
    if not start:
        return
    end_raw = hit.match.groupdict().get("end") or start_raw
    end = _date(end_raw if re.match(r"20\d{2}", end_raw) else f"{start.year}年{end_raw}")
    if end is None or end < start:
        return
    _fact(notice, start_key, hit, start.isoformat(), "日期", start_raw)
    _fact(notice, end_key, hit, end.isoformat(), "日期", end_raw)


def _day(notice: _Notice, key: str, hit: _Hit | None, name: str = "stamp") -> None:
    if hit and (stamp := _date(hit.match[name])):
        _fact(notice, key, hit, stamp.isoformat(), "日期", hit.match[name])


def _origin(notice: _Notice, hit: _Hit | None) -> None:
    if not hit:
        return
    raw = hit.match["origin"]
    exact = _compact(raw)
    if "战略配售" in exact:
        origin = "战略配售"
    elif "网下配售" in exact:
        origin = "网下配售"
    elif re.search(r"向特定对象发行|非公开发行|定向发行", exact):
        origin = "定向发行"
    elif re.search(r"首次公开发行|IPO|首发", exact, re.I):
        origin = "首发前股份"
    elif "股权激励" in exact:
        origin = "股权激励"
    else:
        origin = exact
    _fact(notice, "share_origin", hit, origin, "类别", raw)


def _share(notice: _Notice, key: str, hit: _Hit | None) -> None:
    _number(notice, key, hit, "股", unit_name="unit")


def _output(notice: _Notice, topic: str, hit: _Hit, **details: Any) -> dict[str, Any]:
    return {
        "topic": topic,
        "kind": notice.role,
        "announcement_no": notice.identifier,
        "first_disclosed_on": notice.document.article.disclosure_date.isoformat(),
        "evidence": _evidence(notice, hit),
        "facts": notice.facts,
        **details,
    }


def _name_text(value: str) -> str:
    return _compact(value) if re.search(r"[\u3400-\u9fff]", value) else " ".join(value.split())


def _listing_holders(notice: _Notice, raw: _Text, body: _Text) -> None:
    section = raw.find(
        r"限售股上市流通明细清单|本次(?:限售股份|解除限售股份)?上市流通明细|"
        r"(?:本次)?(?:股份)?解除限售(?:股份)?及上市流通具体情况如下"
    )
    if section is None:
        return
    start = section.match.end()
    stop = raw.find(r"合\s*计|小计|限售股上市流通情况表|" + _SECTION_END, start)
    end = stop.match.start() if stop else len(raw.value)
    number = r"\d[\d,]*"
    if "解除限售" in section.match[0]:
        _release_rows(notice, raw, body, start, end)
        return
    columns = (
        rf"(?P<restricted>{number})\s+"
        rf"(?P<weight>{_NUMBER})%?\s+"
        rf"(?P<listed>{number})\s+(?P<remaining>{number})(?=[ \t]*(?:\n|$))"
    )
    rows = []
    first = None
    for hit in raw.matches(
        rf"(?m)^[ \t]*\d{{1,3}}[ \t]+(?P<name>[^\d\n][^\d]{{1,100}}?)\s+{columns}",
        start,
        end,
    ):
        first = first or hit
        groups = hit.match
        rows.append({
            "name": _name_text(groups["name"]),
            "restricted_shares": int(_digits(groups["restricted"])),
            "listed_shares": int(_digits(groups["listed"])),
            "remaining_restricted_shares": int(_digits(groups["remaining"])),
            "weight_pct": str(_digits(groups["weight"])),
            "evidence": _evidence(notice, hit),
        })
    if first and rows:
        _fact(notice, "holders", first, rows, "股东", "限售股上市流通明细清单")


def _release_rows(notice: _Notice, raw: _Text, body: _Text, start: int, stop: int) -> None:
    first_row = raw.find(r"(?m)^\s*\d{1,3}[ \t]+[^\d.\s]", start, stop)
    if first_row is None:
        return
    header = _compact(raw.value[start:first_row.match.start()])
    if not re.search(r"所持限售股份(?:总数|数量).*本次(?:申请)?解除限售(?:股份)?数量", header):
        return
    number = r"\d[\d,]*"
    prefix = rf"(?m)(?:^|(?<=--))[ \t]*\d{{1,3}}\s+(?P<name>[^\d\n][^\d]{{1,100}}?)\s+(?P<restricted>{number})\s+(?P<released>{number})"
    explicit = bool(re.search(r"实际可上市流通(?:的股份)?数量", header))
    no_restrictions = bool(body.find(r"本次解除限售股份不存在(?:被)?质押[、,]冻结"))
    pattern = prefix + (rf"\s+(?P<listed>{number})(?![\d,])" if explicit else r"(?=[ \t]*(?:--|\n|$))")
    rows = []
    first = None
    for hit in raw.matches(pattern, first_row.match.start(), stop):
        first = first or hit
        groups = hit.match
        restricted = int(_digits(groups["restricted"]))
        released = int(_digits(groups["released"]))
        row = {
            "name": _name_text(groups["name"]),
            "restricted_shares": restricted,
            "released_shares": released,
            "evidence": _evidence(notice, hit),
        }
        if explicit:
            row["listed_shares"] = int(_digits(groups["listed"]))
        elif no_restrictions and "--" in raw.value[groups.end():groups.end() + 5]:
            row["listed_shares"] = released
            row["remaining_restricted_shares"] = restricted - released
        rows.append(row)
    if first and rows:
        _fact(notice, "holders", first, rows, "股东", "解除限售及上市流通明细")
        released = notice.facts.get("unlock_shares")
        if "listed_shares" not in notice.facts and released and all("listed_shares" in row for row in rows):
            listed = sum(row["listed_shares"] for row in rows)
            if listed == released["value"]:
                _fact(notice, "listed_shares", first, listed, "股", "解除限售及上市流通明细")


def _unlock(notice: _Notice, body: _Text, raw: _Text) -> list[dict[str, Any]]:
    registration = body.find(
        rf"(?P<stamp>{_DAY})[^。；;]{{0,180}}(?:出具的[《<]证券变更登记证明|办理完成登记托管及限售手续)"
    )
    _day(notice, "registration_date", registration)
    lock = body.find(r"(?:限售期为|锁定期为|认购的本次发行的股票自)[^。；;]{0,60}?(?P<number>\d{1,3})个月")
    _number(notice, "lock_months", lock, "月")
    origin = body.find(r"(?P<origin>战略配售(?:限售股|股份)|网下配售(?:限售股|股份)|股权激励限售股份|首发(?:前)?限售股份?|首次公开发行(?:前|的?部分)?限售股|"
                       r"向特定对象发行(?:股份|股票|人民币普通股)?|非公开发行|定向发行)")
    _origin(notice, origin)
    _share(notice, "issued_shares", body.find(
        rf"(?:发行数量[:：]?|(?:向特定对象发行|非公开发行)人民币普通股(?:\(A股\))?){_SHARE_VALUE}"
    ))
    if registration and notice.facts.get("share_origin", {}).get("value") == "定向发行":
        registered = notice.facts.get("registration_date")
        if registered:
            _fact(notice, "issue_key", registration, f"定向发行:{registered['value']}", "标识")
    listing = None
    confirmed = None
    if notice.role == "listing":
        listing = body.find(_LISTING_DAY)
        confirmed = body.find(
            rf"本次(?:解除限售)?(?:的)?(?:限售股份|限售股|股份|股票)已于(?P<stamp>{_DAY})(?:起)?(?:全部)?"
            r"(?:完成|办理完成)?上市流通"
        )
        _day(notice, "listing_date", confirmed or listing)
        _share(notice, "unlock_shares", body.find(_RELEASE_TOTAL))
        _number(notice, "total_share_ratio", body.find(
            rf"占(?:目前)?(?:公司)?(?:总股本|股本总数)(?:\({_NUMBER}股\))?(?:的|比重为|比例为)?{_PERCENT}"
        ), "%")
        available = rf"实际可上市流通(?:的股份)?数量(?:为|[:：]){_SHARE_VALUE}"
        _share(notice, "listed_shares", body.find(available))
        _number(notice, "listed_total_share_ratio", body.find(
            rf"(?:实际可上市流通(?:的股份)?数量(?:为|[:：]){_NUMBER}(?:{_SHARES}))[,，]占(?:目前)?(?:公司)?"
            rf"(?:总股本|股本总数)(?:的)?(?:比例为|为)?{_PERCENT}"
        ), "%")
        _share(notice, "total_shares", body.find(
            rf"(?:目前公司总股本|占公司总股本)\({_SHARE_VALUE}\)"
        ))
        if "total_shares" not in notice.facts:
            _number(notice, "total_shares", raw.find(
                rf"(?m)(?:^|[一二三四][、.])\s*总股本\s+(?P<number>{_NUMBER})\s+100(?:\.0+)?%?\s+[-0]+"
            ), "股")
        _number(notice, "holder_count", body.find(
            r"(?:限售股股东|涉及股东|解除(?:股份)?限售的股东)(?:总数|数量|人数|户数|共计|共)?为?(?P<number>\d{1,5})(?:名|户)"
        ), "名")
        _listing_holders(notice, raw, body)
    anchor = confirmed or listing or lock or registration
    if anchor is None:
        return []
    details = {"issue_key": notice.facts["issue_key"]["value"]} if "issue_key" in notice.facts else {}
    if confirmed:
        details["listing_confirmed"] = True
    return [_output(notice, "unlock", anchor, **details)]


def _aliases(body: _Text, holder: str) -> list[str]:
    names = []
    for hit in body.matches(rf"{re.escape(holder)}\(([^)]{{2,120}})\)"):
        names.extend(re.findall(r"(?:曾用名|原名|原名称)[:：]?([^,)“”]+)", hit.match[1]))
        names.extend(re.findall(r"以下简称[:：]?[“「\"]([^”」\"]+)[”」\"]", hit.match[1]))
    return list(dict.fromkeys(name for name in names if name != holder))


def _role(body: _Text, holder: str, title: str, single: bool) -> str | None:
    name = re.escape(holder)
    if body.find(rf"控股股东(?:为|是)?{name}|{name}[^。；;]{{0,45}}(?:为|系)(?:本?公司)?控股股东"):
        return "控股股东"
    if single and ("控股股东减持" in title or body.find(r"本次权益变动为公司控股股东履行")):
        return "控股股东"
    if body.find(rf"持股5%以上股东{re.escape(holder)}"):
        return "持股5%以上股东"
    if single and re.search(r"(?:持股)?5%以上股东减持", title):
        return "持股5%以上股东"
    return None


def _share_value(hit: _Hit) -> Decimal:
    return _digits(hit.match["number"]) * _SHARE_SCALE[hit.match.groupdict().get("unit") or "股"]


def _methods(notice: _Notice, key: str, hits: list[_Hit]) -> bool:
    quantities: dict[str, str] = {}
    for hit in hits:
        method = _compact(hit.match["method"])
        name = _METHOD_NAME.get(method, "集中竞价" if method.startswith("集中竞") else "大宗交易")
        value = format(_share_value(hit), "f")
        if name in quantities and quantities[name] != value:
            return False
        quantities[name] = value
    if hits:
        _fact(notice, key, hits[0], quantities, "股", "；".join(hit.match[0] for hit in hits))
        notice.facts[key]["component_evidence"] = [_evidence(notice, hit) for hit in hits]
    return bool(hits)


def _before_and_origin(notice: _Notice, body: _Text, holder: str, stop: int) -> None:
    for hit in body.matches(
        rf"{re.escape(holder)}(?:\([^)]{{1,100}}\))?持有[^。；;]{{0,100}}?{_SHARE_VALUE}", end=stop
    ):
        _share(notice, "holding_before", hit)
        next_clause = body.find(
            r"股份来源(?:于|为)?(?P<origin>[^。；;,]+)", hit.match.end(), min(stop, hit.match.end() + 160)
        )
        if next_clause:
            _origin(notice, next_clause)
            if re.search(_RELATION, next_clause.match["origin"]):
                _day(notice, "related_listing_date", body.find(
                    rf"(?P<stamp>{_DAY})起(?:全部|已)?上市流通",
                    next_clause.match.start(), next_clause.match.end(),
                ))
        return


def _prior_documents(body: _Text, start: int = 0, end: int | None = None) -> Iterator[_Hit]:
    pattern = (
        rf"(?:(?P<stamp>{_DAY})[^。；;]{{0,130}}?)?[《<](?P<title>[^《<》>。；;]{{2,170}})[》>]"
        r"(?:\((?:公告)?编号[:：]?(?P<number>(?:临)?20\d{2}-\d{2,4})\))?"
    )
    return body.matches(pattern, start, end)


def _reference(body: _Text, start: int = 0, end: int | None = None) -> tuple[str | None, str | None]:
    hits = [hit for hit in _prior_documents(body, start, end) if _reduction_kind(hit.match["title"]) == "plan"]
    numbers = {hit.match["number"] for hit in hits if hit.match["number"]}
    dates = {_date(hit.match["stamp"]) for hit in hits if hit.match["stamp"]}
    stamp = next(iter(dates)) if len(dates) == 1 else None
    return (next(iter(numbers)) if len(numbers) == 1 else None, stamp.isoformat() if stamp else None)


def _reduction(
    notice: _Notice, body: _Text, title: str, hit: _Hit, holder: str, single: bool,
    plan_date: str | None = None, plan_no: str | None = None, cumulative: bool = False,
    end_reason: str | None = None,
) -> dict[str, Any]:
    aliases = _aliases(body, holder)
    if notice.role in {"progress", "result"}:
        names = "|".join(re.escape(name) for name in [holder, *aliases])
        _day(notice, "notice_received_on", body.find(
            rf"(?P<stamp>{_DAY})[,，]?[^。；;]{{0,80}}?收到(?:股东)?(?:{names})"
            r"(?:\([^)]{1,100}\))?(?:出具的|的)?[《<][^《》>。]{0,65}减持[^《》>。]{0,65}(?:告知函|通知)[》>]"
        ))
    return _output(
        notice, "reduction", hit, holder=holder, aliases=aliases,
        role=_role(body, holder, title, single), plan_no=plan_no, plan_disclosed_on=plan_date,
        cumulative=cumulative, end_reason=end_reason,
        correction=bool(re.search(_AMENDMENT, title)),
    )


def _plan_terms(notice: _Notice, body: _Text, start: int, stop: int) -> None:
    _share(notice, "plan_shares", body.find(
        rf"(?:计划|拟)减持数量[:：]?(?:合计)?(?:不超过[:：]?)?{_SHARE_VALUE}", start, stop
    ))
    _number(notice, "plan_ratio", body.find(
        rf"(?:计划|拟)减持比例[:：]?(?:不超过[:：]?)?{_PERCENT}", start, stop
    ), "%")
    _days(notice, body.find(rf"(?:减持期间|减持时间区间)[:：]?{_RANGE}", start, stop), "plan_start", "plan_end")
    _methods(notice, "plan_methods", list(body.matches(
        rf"{_METHOD}(?:方式|减持|交易)?[,，:：]?(?:不超过[:：]?)?{_SHARE_VALUE}", start, stop
    )))
    _origin(notice, body.find(
        r"拟减持股份来源[:：]?(?P<origin>[^。；;\d]{2,35}?)(?=\d|拟减持原因|[。；;]|$)",
        start, stop
    ))


def _actual_terms(notice: _Notice, body: _Text, start: int, stop: int) -> None:
    _share(notice, "actual_shares", body.find(
        rf"(?<!计划)(?<!对应)(?:(?:实际|累计|本次)?减持)数量[:：]?{_SHARE_VALUE}", start, stop
    ))
    _number(notice, "actual_ratio", body.find(
        rf"(?<!计划)(?:实际|累计|本次)?减持比例[:：]?{_PERCENT}", start, stop
    ), "%")
    _days(notice, body.find(
        rf"(?:减持期间|减持时间区间)[:：]?{_RANGE}", start, stop
    ), "actual_start", "actual_through")
    interval = body.find(
        rf"减持价格(?:区间|范围)[:：]?(?P<min>{_NUMBER})(?:~|～|至|-)(?P<max>{_NUMBER})元/股", start, stop
    )
    _number(notice, "price_min", interval, "元/股", name="min")
    _number(notice, "price_max", interval, "元/股", name="max")
    _number(notice, "actual_amount", body.find(
        rf"减持(?:总金额|金额)[:：]?(?P<number>{_NUMBER})(?P<unit>{_MONEY})", start, stop
    ), "元", unit_name="unit")
    _share(notice, "remaining_shares", body.find(
        rf"(?:减持完成情况未完成|尚未减持(?:数量)?|剩余(?:可)?减持(?:股数|数量))[:：]?{_SHARE_VALUE}", start, stop
    ))
    _methods(notice, "actual_methods", list(body.matches(
        rf"{_METHOD}(?:交易)?减持[,，:：]?{_SHARE_VALUE}", start, stop
    )))
    _share(notice, "holding_after", body.find(
        rf"(?:当前|减持后)持股数量[:：]?{_SHARE_VALUE}", start, stop
    ))
    _number(notice, "holding_after_ratio", body.find(
        rf"(?:当前|减持后)持股比例[:：]?{_PERCENT}", start, stop
    ), "%")


def _end_reason(notice: _Notice, body: _Text, hit: _Hit, stop: int, single: bool) -> str | None:
    actual = notice.facts.get("actual_shares")
    if actual and actual["value"] == 0:
        return "not_executed"
    if notice.role == "withdrawal":
        return "cancelled"
    if body.find(
        r"提前终止减持计划[:：]?(?:□是)?[√\u2611]是|(?:决定|现决定)提前终止(?:本次)?(?:股份)?减持计划",
        hit.match.end(), stop,
    ):
        return "terminated"
    text_start = 0 if single else hit.match.end()
    if body.find(
        rf"(?:计划|减持)?时间区间届满|减持期限届满|计划期限届满|减持股份实施情况暨期限届满|减持(?:股份)?(?:计划)?期间于{_DAY}届满",
        text_start, stop,
    ):
        return "expired"
    if body.find(r"减持完成情况(?:已完成|完成[。；;])|(?:计划|减持)已(?:全部)?实施完毕|减持计划完成的公告", text_start, stop):
        return "completed"
    return None


def _tables(document: EventDocument, identifier: str | None, body: _Text, title: str, kind: str) -> list[dict[str, Any]]:
    heading = _PLAN_HEADING if kind == "plan" else _RESULT_HEADING
    starts = list(body.matches(rf"[一二三四五六七八九十]+[、.]{heading}"))
    start = starts[0].match.end() if starts else 0
    labels = (
        r"(?:计划|拟)减持(?:数量|比例|方式)|减持(?:计划首次披露日期|数量|期间|时间区间|方式)"
    )
    entries = list(body.matches(
        rf"股东名称[:：]?(?!减持|股份性质|计划|拟减持)(?P<holder>[^\d。；;:：,]{{2,75}}?)(?={labels})", start
    ))
    results = []
    single = len(entries) == 1
    for index, hit in enumerate(entries):
        holder = hit.match["holder"]
        stop = entries[index + 1].match.start() if index + 1 < len(entries) else len(body.value)
        note = _Notice(document, kind, identifier, set())
        _before_and_origin(note, body, holder, start or hit.match.start())
        if kind == "plan":
            _plan_terms(note, body, hit.match.end(), stop)
            plan_no, plan_date = identifier, document.article.disclosure_date.isoformat()
        else:
            _actual_terms(note, body, hit.match.end(), stop)
            plan_no, plan_date = _reference(body) if single else _reference(body, hit.match.start(), stop)
            _day(note, "plan_disclosed_on", body.find(
                rf"减持计划首次披露日期[:：]?(?P<stamp>{_DAY})", hit.match.end(), stop
            ))
            fact_date = note.facts.pop("plan_disclosed_on", None)
            if fact_date:
                plan_date = fact_date["value"]
        end_reason = _end_reason(note, body, hit, stop, single) if kind in {"result", "withdrawal"} else None
        cumulative = kind == "result" or bool(body.find(r"累计减持", hit.match.end(), stop))
        results.append(_reduction(note, body, title, hit, holder, single, plan_date, plan_no, cumulative, end_reason))
    return results


def _direct_holdings(notice: _Notice, raw: _Text, holder: str) -> bool:
    section = raw.find(r"(?<!未)发生直接持股变动的主体\s*[:：]?")
    if section is None:
        return False
    stop = raw.find(r"未发生直接持股变动的主体|(?:\n|^)\s*合计", section.match.end())
    name = r"\s*".join(re.escape(character) for character in holder)
    hit = raw.find(
        rf"{name}\s+(?P<before>{_NUMBER})\s+(?P<before_pct>{_NUMBER})%?\s+"
        rf"(?P<after>{_NUMBER})\s+(?P<after_pct>{_NUMBER})%?",
        section.match.end(), stop.match.start() if stop else None,
    )
    if hit is None:
        return False
    _number(notice, "holding_before", hit, "股", "before")
    _number(notice, "holding_after", hit, "股", "after")
    _number(notice, "holding_after_ratio", hit, "%", "after_pct")
    return True


def _name_pattern(names: list[str]) -> str:
    return "|".join(r"\s*".join(re.escape(character) for character in name) for name in sorted(names, key=len, reverse=True))


def _planned_narrative(body: _Text) -> dict[str, _Hit]:
    """只收录原文明写要实施减持的名称，持股关系和告知函抬头不充当交易主体。"""
    paragraph = _SUBJECT_ALIAS + (
        r"(?:先生|女士)?(?:拟|计划(?:自|在))[^。；;]{0,210}?(?:合计)?(?:减持|减持累计)"
        r"[^。；;]{0,38}?不超过[:：]?" + _SHARE_VALUE
    )
    return {hit.match["holder"]: hit for hit in body.matches(paragraph)}


def _planning_from_text(notice: _Notice, body: _Text, hit: _Hit) -> None:
    _share(notice, "plan_shares", hit)
    _days(notice, body.find(_RANGE, hit.match.start(), hit.match.end()), "plan_start", "plan_end")
    stop = body.find(r"[。；;]", hit.match.end())
    _number(notice, "plan_ratio", body.find(
        rf"(?:\(占|,即不超过|,占)(?:公司)?(?:总股本|股份总数)(?:的|比例)?{_PERCENT}",
        hit.match.end(), stop.match.start() if stop else None,
    ), "%")


def _horizontal_holdings(notice: _Notice, raw: _Text, heading: _Hit, names: str) -> None:
    start = heading.match.end()
    hit = raw.find(
        rf"(?:{names})\s*合\s*计持有\s*股份\s*"
        rf"(?P<before>{_NUMBER})\s+{_NUMBER}%?\s+(?P<after>{_NUMBER})\s+(?P<pct>{_NUMBER})",
        start,
    )
    if hit is None:
        return
    labels = list(raw.matches(rf"股数\s*\((?P<unit>{_SHARES})\)", start, hit.match.start()))
    if len(labels) != 2:
        return
    for label, key, column in zip(labels, ("holding_before", "holding_after"), ("before", "after")):
        unit = label.match["unit"]
        raw_value = hit.match[column]
        value = _digits(raw_value) * _SHARE_SCALE[unit]
        _fact(notice, key, hit, int(value) if value == value.to_integral_value() else str(value), "股", raw_value, unit)
        notice.facts[key]["unit_evidence"] = _evidence(notice, label)
    _number(notice, "holding_after_ratio", hit, "%", "pct")


def _horizontal_results(
    document: EventDocument, identifier: str | None, body: _Text, raw: _Text, title: str, kind: str,
) -> list[dict[str, Any]]:
    header = raw.find(r"股\s*东\s*名\s*称\s*减\s*持\s*方(?:\s*式)?\s*减\s*持\s*期\s*间")
    if header is None:
        return []
    holdings_heading = raw.find(r"股东本次减持前后持股情况", header.match.end())
    end = holdings_heading.match.start() if holdings_heading else len(raw.value)
    subjects = _planned_narrative(body)
    positions = []
    for holder in subjects:
        names = _name_pattern([holder, *_aliases(body, holder)])
        subject = raw.find(rf"(?:{names})(?=\s*(?:集\s*中\s*竞|大\s*宗\s*交))", header.match.end(), end)
        if subject:
            positions.append((subject, holder, names))
    if not positions:
        for hit in raw.matches(
            rf"(?m)^[ \t]*(?P<holder>[\u3400-\u9fff]{{2,7}})(?=\s+{_RAW_METHOD}\s*{_RAW_DAY})",
            header.match.end(), end,
        ):
            holder = hit.match["holder"]
            positions.append((hit, holder, re.escape(holder)))
    positions.sort(key=lambda entry: entry[0].match.start())
    if not positions:
        return []
    columns = _compact(raw.value[header.match.end():positions[0][0].match.start()])
    price_first = bool(re.search(r"减持价格区间.*减持均价", columns))
    price_last = bool(re.search(r"减持均价.*减持(?:价格)?区间", columns))
    if "减持股数" not in columns or not re.search(r"减持比例|占(?:公司)?总股本(?:的)?比例", columns):
        return []
    single = len(positions) == 1
    plan_no, plan_date = _reference(body)
    results = []
    for index, (subject, holder, names) in enumerate(positions):
        stop = positions[index + 1][0].match.start() if index + 1 < len(positions) else end
        note = _Notice(document, kind, identifier, set())
        if holder in subjects:
            _planning_from_text(note, body, subjects[holder])
        price_columns = rf"(?:(?P<min>{_NUMBER})\s*[-~～至]\s*(?P<max>{_NUMBER})|/|--?)\s+"
        interval = rf"(?P<start>{_RAW_DAY})(?:\s*(?:至|~|～|-)\s*(?P<end>{_RAW_DAY}))?"
        values = (price_columns if price_first else "") + rf"{_NUMBER}\s+"
        values += (price_columns if price_last else "") + rf"(?P<number>{_NUMBER})\s+(?P<ratio>{_NUMBER})(?:\s*%)?"
        rows = [
            row for row in raw.matches(rf"{_RAW_METHOD}\s*{interval}\s*{values}", subject.match.end(), stop)
            if _date(row.match["start"]) and _date(row.match["end"] or row.match["start"])
        ]
        reported = raw.find(
            rf"合\s*计\s+(?:--?\s+)+(?:{_NUMBER}\s+)?(?P<number>{_NUMBER})\s+(?P<ratio>{_NUMBER})(?:\s*%)?",
            subject.match.end(), stop,
        )
        if not rows and not reported:
            continue
        if rows:
            _methods(note, "actual_methods", rows)
            start_row = min(rows, key=lambda row: tuple(map(int, re.findall(r"\d+", row.match["start"]))))
            end_row = max(rows, key=lambda row: tuple(map(int, re.findall(r"\d+", row.match["end"] or row.match["start"]))))
            _day(note, "actual_start", start_row, "start")
            _day(note, "actual_through", end_row, "end" if end_row.match["end"] else "start")
            priced = [row for row in rows if row.match.groupdict().get("min")]
            if priced:
                _number(note, "price_min", min(priced, key=lambda row: _digits(row.match["min"])), "元/股", "min")
                _number(note, "price_max", max(priced, key=lambda row: _digits(row.match["max"])), "元/股", "max")
        aggregate = reported or (rows[0] if len(rows) == 1 else None)
        _number(note, "actual_shares", aggregate, "股")
        _number(note, "actual_ratio", aggregate, "%", "ratio")
        origin = raw.find(r"(?P<origin>战\s*略\s*配\s*售|首次公开发行前|协议转让取得)", subject.match.end(), stop)
        if origin:
            _origin(note, origin)
        elif body.find(r"本次减持的股份来源于公司首次公开发行前已发行的股份"):
            _origin(note, body.find(r"本次减持的股份来源于公司(?P<origin>首次公开发行前已发行的股份)"))
        if holdings_heading:
            _horizontal_holdings(note, raw, holdings_heading, names)
        reason_anchor = subjects.get(holder) or body.find(re.escape(holder))
        end_reason = _end_reason(note, body, reason_anchor, len(body.value), single) if kind != "progress" and reason_anchor else None
        results.append(_reduction(note, body, title, subject, holder, True, plan_date, plan_no, kind == "result", end_reason))
    return results


def _narrative_plan(document: EventDocument, identifier: str | None, body: _Text, title: str) -> list[dict[str, Any]]:
    plans = _planned_narrative(body)
    results = []
    for holder, hit in plans.items():
        notice = _Notice(document, "plan", identifier, set())
        _planning_from_text(notice, body, hit)
        if len(plans) == 1:
            _origin(notice, body.find(r"减持股份来源[:：](?P<origin>[^。；;]{2,65})", hit.match.end()))
            caps = list(body.matches(
                rf"{_METHOD}方式减持的股份总数不超过[^。；;]{{0,65}}?即不超过{_SHARE_VALUE}", hit.match.end()
            ))
            _methods(notice, "plan_methods", caps)
        plan_no, plan_date = identifier, document.article.disclosure_date.isoformat()
        results.append(_reduction(notice, body, title, hit, holder, len(plans) == 1, plan_date, plan_no))
    return results


def _horizontal_plan(
    document: EventDocument, identifier: str | None, body: _Text, raw: _Text, title: str,
) -> list[dict[str, Any]]:
    header = raw.find(r"序\s*号\s*股东名称\s*减持方式\s*拟减持股份数量")
    if header is None:
        return []
    start = header.match.end()
    stop = raw.find(r"(?:\n|^)[ \t]*(?:\d{1,2}[.、])?\s*减持期间", start)
    entries = list(raw.matches(
        rf"(?m)^[ \t]*\d{{1,3}}\s+(?P<holder>[^\d\n]{{2,75}}?)\s+{_RAW_METHOD}(?:\s*交易)?\s+"
        rf"(?P<number>{_NUMBER})\s+(?P<ratio>{_NUMBER})%",
        start, stop.match.start() if stop else None,
    ))
    results = []
    for hit in entries:
        holder = _name_text(hit.match["holder"])
        note = _Notice(document, "plan", identifier, set())
        _number(note, "plan_shares", hit, "股")
        _number(note, "plan_ratio", hit, "%", "ratio")
        _methods(note, "plan_methods", [hit])
        _days(note, body.find(rf"减持期间[:：]?{_RANGE}"), "plan_start", "plan_end")
        _origin(note, body.find(r"(?:减持)?股份来源[:：](?P<origin>[^。；;]{2,100})"))
        results.append(_reduction(
            note, body, title, hit, holder, len(entries) == 1, document.article.disclosure_date.isoformat(), identifier,
        ))
    return results


def _reduction_kind(title: str) -> str | None:
    if "减持" not in title or re.search(r"告知函|通知书|说明书|定期报告", title):
        return None
    if re.search(r"撤回|取消", title):
        return "withdrawal"
    if re.search(r"实施结果|减持(?:股份|股票)?(?:计划)?(?:的)?(?:结果|届满|完成)|(?:期限|期间|区间)届满|实施完毕|提前终止", title):
        return "result"
    if re.search(r"进展|实施情况|过半|触及", title):
        return "progress"
    return "plan" if re.search(r"计划|预披露", title) else None


def _hold_unit_hits(body: _Text, start: int, end: int | None = None) -> list[_Hit]:
    heading = body.find(r"(?:本次)?减持前持有股份", start, end)
    if heading is None:
        return []
    return list(body.matches(rf"股数\((?P<unit>{_SHARES})\)", heading.match.end(), end))


def _amended_notice(
    document: EventDocument, identifier: str | None, body: _Text, title: str,
    topic: str, kind: str,
) -> list[dict[str, Any]]:
    """使用原文引用锚定被更改的公告，只读取明示修正后的字段。"""
    references = [
        hit for hit in _prior_documents(body)
        if hit.match["number"] and hit.match["number"] != identifier and (
            "上市流通" in hit.match["title"] if topic == "unlock"
            else _reduction_kind(hit.match["title"]) in ({kind} if kind != "withdrawal" else {"plan"})
        )
    ]
    numbers = {hit.match["number"] for hit in references}
    if len(numbers) != 1:
        return []
    ref = references[0]
    replacement = ref.match["number"]
    notice = _Notice(document, kind, identifier, set())
    updated = body.find(r"(?:更正后|调整后|修改后|变更后|更正为|调整为)[:：]?|延期至")
    actor_hits = {hit.match["holder"]: hit for hit in body.matches(_SUBJECT_ALIAS)}
    holder = next(iter(actor_hits)) if len(actor_hits) == 1 else None
    unit_changes = {}
    if updated and kind != "withdrawal":
        start = updated.match.end()
        if topic == "unlock":
            date = body.find(_LISTING_DAY, start)
            if updated.match[0] == "延期至":
                date = body.find(rf"延期至(?P<stamp>{_DAY})", updated.match.start())
            _day(notice, "listing_date", date)
            _share(notice, "unlock_shares", body.find(_RELEASE_TOTAL, start))
        elif kind == "plan":
            _plan_terms(notice, body, start, len(body.value))
            if updated.match[0] == "延期至":
                _day(notice, "plan_end", body.find(rf"延期至(?P<stamp>{_DAY})", updated.match.start()))
        else:
            _actual_terms(notice, body, start, len(body.value))
            prior = body.find(r"(?:更正前|调整前|修改前|变更前)[:：]?", ref.match.end(), updated.match.start())
            if prior:
                old = _hold_unit_hits(body, prior.match.end(), updated.match.start())
                new = _hold_unit_hits(body, start)
                if len(old) == len(new) == 2 and body.find(r"原公告其他内容不变", start):
                    for key, before, after in zip(("holding_before", "holding_after"), old, new):
                        if before.match["unit"] != after.match["unit"]:
                            unit_changes[key] = {
                                "previous_unit": before.match["unit"], "unit": after.match["unit"],
                                "evidence": _evidence(notice, after),
                            }
    if topic == "unlock":
        return [_output(notice, topic, updated or ref, replaces=replacement, correction=kind != "withdrawal")]
    plan_no, plan_date = _reference(body)
    details = _output(
        notice, topic, updated or ref, holder=holder, aliases=_aliases(body, holder) if holder else [],
        role=_role(body, holder, title, True) if holder else None, plan_no=plan_no,
        plan_disclosed_on=plan_date, replaces=replacement, correction=kind != "withdrawal",
        cumulative=kind == "result", end_reason="cancelled" if kind == "withdrawal" else None,
    )
    if unit_changes:
        details["unit_changes"] = unit_changes
    return [details]


def _early_result(document: EventDocument, identifier: str | None, body: _Text, title: str) -> list[dict[str, Any]]:
    plan_no, plan_date = _reference(body)
    results = []
    for actor in body.matches(rf"{_SUBJECT_ALIAS}(?=于{_DAY}披露了?)"):
        holder = actor.match["holder"]
        names = "|".join(re.escape(name) for name in [holder, *_aliases(body, holder)])
        cease = body.find(rf"(?:{names})(?:决定|现决定)提前终止(?:本次)?(?:股份)?减持计划", actor.match.end())
        if cease is None:
            continue
        notice = _Notice(document, "result", identifier, set())
        zero = body.find(
            rf"(?:{names})(?:在计划减持期间内)?未(?:通过任何方式减持|发生减持|实施(?:本次)?减持)",
            actor.match.end(),
        )
        if zero:
            _fact(notice, "actual_shares", zero, 0, "股", zero.match[0])
        results.append(_reduction(
            notice, body, title, zero or cease, holder, True, plan_date, plan_no, cumulative=True,
            end_reason="not_executed" if zero else "terminated",
        ))
    return results


def _narrative_progress(document: EventDocument, identifier: str | None, body: _Text, raw: _Text, title: str) -> list[dict[str, Any]]:
    plan_no, plan_date = _reference(body)
    if plan_no is None and "权益变动" in title:
        return []
    names = {
        hit.match["holder"] for hit in body.matches(
            r"收到(?P<holder>[^。；;,:：()《》\d]{2,55}?)(?:\([^)]{1,150}\))?"
            r"(?:出具的?|的)?[《<][^《》>。]{0,60}减持[^《》>。]{0,60}(?:告知函|通知)[》>]"
        )
    }
    results = []
    for holder in sorted(names):
        note = _Notice(document, "progress", identifier, set())
        direct = _direct_holdings(note, raw, holder)
        if "权益变动" in title and not direct:
            continue
        names_pattern = "|".join(sorted((re.escape(name) for name in [holder, *_aliases(body, holder)]), key=len, reverse=True))
        dates = rf"(?P<start>{_DAY})(?:(?:至|到|~|～|-)(?P<end>{_DAY}|\d{{1,2}}月\d{{1,2}}日))?"
        hit = body.find(rf"{dates}(?:期间)?[,，](?:股东)?(?:{names_pattern})(?:在)?(?:通过|以)[^。]{{0,500}}")
        if not hit:
            continue
        methods = list(body.matches(
            rf"{_METHOD}(?:交易)?(?:的)?(?:方式)?[,，]?(?:(?:合计|累计|实际)?减持)[^。；;\d]{{0,55}}"
            rf"{_SHARE_VALUE}(?:[,，]?占(?:公司)?总股本(?:的|比例为)?(?P<ratio>{_NUMBER})%)?",
            hit.match.start(), hit.match.end(),
        ))
        if not _methods(note, "actual_methods", methods):
            continue
        _days(note, hit, "actual_start", "actual_through")
        total = sum(Decimal(value) for value in note.facts["actual_methods"]["value"].values())
        before = note.facts.get("holding_before")
        after = note.facts.get("holding_after")
        if len(methods) == 1:
            _share(note, "actual_shares", methods[0])
            if methods[0].match["ratio"] is not None:
                _number(note, "actual_ratio", methods[0], "%", name="ratio")
        elif before and after and before["value"] - after["value"] == total:
            _fact(note, "actual_shares", hit, int(total), "股", "；".join(method.match[0] for method in methods))
            note.facts["actual_shares"]["component_evidence"] = note.facts["actual_methods"]["component_evidence"]
        if "actual_shares" not in note.facts:
            continue
        results.append(_reduction(
            note, body, title, hit, holder, len(names) == 1, plan_date, plan_no, "累计减持" in hit.match[0],
        ))
    return results


def parse_share_disclosure(document: EventDocument) -> list[dict[str, Any]]:
    """按有效公告类型和直接实施主体返回可追溯事实，不推定跨公告状态。"""
    title = _compact(document.article.title)
    if re.search(r"核查意见|法律意见|提示(?:报价|交易)|H股|境外上市|回购.*注销|询价转让", title, re.I):
        return []
    body = _Text.from_pages(document.pages, compact=True)
    raw = _Text.from_pages(document.pages)
    top = body.starts[1] if len(body.starts) > 1 else len(body.value)
    code = body.find(r"(?:证券|股票)代码[:：]?(?P<code>\d{6})(?!\d)", end=min(180, top))
    if code and code.match["code"] != document.article.code.split(".", 1)[0]:
        return []
    header = body.find(_ANNOUNCEMENT, end=min(180, top))
    identifier = header.match["identifier"] if header else None
    if re.search(r"(?:限售股份?|解除限售).*上市流通|向特定对象发行.*上市公告书|非公开发行.*上市公告书", title):
        kind = "lockup" if "上市公告书" in title else "listing"
        if re.search(r"撤回|取消", title):
            return _amended_notice(document, identifier, body, title, "unlock", "withdrawal")
        if re.search(_AMENDMENT, title):
            return _amended_notice(document, identifier, body, title, "unlock", kind)
        return _unlock(_Notice(document, kind, identifier, set()), body, raw)
    kind = _reduction_kind(title)
    if kind:
        if kind == "withdrawal" or re.search(_AMENDMENT, title):
            return _amended_notice(document, identifier, body, title, "reduction", kind)
        entries = _tables(document, identifier, body, title, kind)
        if entries:
            return entries
        if kind == "plan":
            return _horizontal_plan(document, identifier, body, raw, title) or _narrative_plan(
                document, identifier, body, title
            )
        if kind == "progress":
            return _horizontal_results(document, identifier, body, raw, title, kind) or _narrative_progress(
                document, identifier, body, raw, title
            )
        return _horizontal_results(document, identifier, body, raw, title, kind) or (
            _early_result(document, identifier, body, title) if "提前终止" in title else []
        )
    if "权益变动" in title:
        return _narrative_progress(document, identifier, body, raw, title)
    return []
