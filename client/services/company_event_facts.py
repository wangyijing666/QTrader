"""从正式公告原文提取可追溯的事项事实，按批次和可见时点归并。"""
from __future__ import annotations

import re
import unicodedata
from calendar import monthrange
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from client.services.company_event_contract import EVENT_FIELD_NAMES, EventDocument, EventType
from client.services.market_quote_time import BEIJING

_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_MONEY = r"亿元|万元|元"
_SHARES = r"亿股|万股|股"
_DATE = r"(?:20\d{2}年\d{1,2}月(?:\d{1,2}日|底|末)|20\d{2}[-/]\d{1,2}[-/]\d{1,2})"
_ANNOUNCEMENT = re.compile(r"(?:公告)?编号[:：]?(?P<identifier>(?:临)?20\d{2}-\d{2,4})")
_BUYBACK_PLAN = r"关于以集中竞价(?:交易)?方式回购(?:公司|本公司)?股份(?:的)?方案"
_SNAPSHOT_FIELDS = {
    "purchased_shares", "paid_amount", "share_ratio_pct", "transaction_fee_basis",
    "progress_through", "price_min", "price_max",
}
_STAGES = {
    "plan_announced": 1, "authorized": 2, "in_progress": 3, "implementation_announced": 3,
    "completed": 4, "distributed": 4, "terminated": 4,
}
Pages = Sequence[tuple[int, str]]
Fact = dict[str, Any]


@dataclass(frozen=True)
class _Hit:
    page: int
    match: re.Match[str]


@dataclass
class _Notice:
    document: EventDocument
    role: str
    identifier: str | None
    references: set[str]
    anchor: date | None = None
    period: str | None = None
    batch: str | None = None
    approval: date | None = None
    stage: str | None = None
    stage_date: date | None = None
    stage_evidence: dict[str, Any] | None = None
    facts: dict[str, Fact] = field(default_factory=dict)
    monthly_facts: dict[str, dict[str, Fact]] = field(default_factory=dict)


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("–", "-").replace("—", "-")


def _find(pages: Pages, pattern: str | re.Pattern[str]) -> _Hit | None:
    for page, text in pages:
        match = re.search(pattern, text)
        if match:
            return _Hit(page, match)
    return None


def _date(raw: str) -> date | None:
    values = [int(part) for part in re.findall(r"\d+", raw)]
    if len(values) not in (2, 3):
        return None
    try:
        if len(values) == 2:
            values.append(monthrange(*values)[1])
        return date(*values)
    except ValueError:
        return None


def _date_from(hit: _Hit | None, name: str = "stamp") -> date | None:
    return _date(hit.match[name]) if hit else None


def _beijing(published_at: datetime | None) -> datetime | None:
    if published_at is None:
        return None
    return published_at.astimezone(BEIJING) if published_at.tzinfo else published_at.replace(tzinfo=BEIJING)


def _evidence(notice: _Notice, hit: _Hit) -> dict[str, Any]:
    article = notice.document.article
    publication = _beijing(article.published_at)
    return {
        "title": article.title,
        "source": article.source,
        "url": article.url,
        "announcement_id": notice.identifier or article.upstream_id,
        "upstream_id": article.upstream_id,
        "published_at": publication.isoformat() if publication else None,
        "disclosure_date": article.disclosure_date.isoformat(),
        "precision": "timestamp" if publication else "date",
        "page": hit.page,
        "document_hash": notice.document.document_hash,
        "verification": notice.document.verification,
        "read_at": notice.document.read_at.isoformat(),
        "quote": hit.match[0][:450],
    }


def _fact(
    notice: _Notice, key: str, hit: _Hit, value: Any, unit: str,
    raw: str | None = None, raw_unit: str | None = None,
    effective_on: date | None = None, as_of: date | None = None,
    target: dict[str, Fact] | None = None,
) -> None:
    evidence = _evidence(notice, hit)
    fact: Fact = {
        "value": value, "unit": unit, "raw_value": raw if raw is not None else hit.match[0],
        "raw_unit": raw_unit if raw_unit is not None else unit, "evidence": evidence,
    }
    if effective_on:
        fact["effective_on"] = effective_on.isoformat()
    if as_of:
        fact["as_of"] = as_of.isoformat()
    (notice.facts if target is None else target)[key] = fact


def _number(
    notice: _Notice, key: str, hit: _Hit | None, unit: str,
    name: str = "number", unit_name: str | None = None, effective_on: date | None = None,
    as_of: date | None = None, target: dict[str, Fact] | None = None,
) -> None:
    if hit is None:
        return
    raw = hit.match[name]
    raw_unit = hit.match[unit_name] if unit_name else unit
    val = Decimal(raw.replace(",", ""))
    if raw_unit.startswith("亿"):
        val *= 100_000_000
    elif raw_unit.startswith("万"):
        val *= 10_000
    value = int(val) if unit == "股" and val == val.to_integral_value() else format(val, "f")
    _fact(notice, key, hit, value, unit, raw, raw_unit, effective_on, as_of, target)


def _date_fact(notice: _Notice, key: str, hit: _Hit | None, as_of: date | None = None) -> None:
    stamp = _date_from(hit)
    if hit is not None and stamp:
        _fact(notice, key, hit, stamp.isoformat(), "日期", hit.match["stamp"], as_of=as_of)


def _stage(notice: _Notice, stage: str, hit: _Hit, event_date: date | None = None) -> None:
    notice.stage = stage
    notice.stage_date = event_date
    notice.stage_evidence = _evidence(notice, hit)


def _notice(document: EventDocument, pages: Pages, role: str) -> _Notice:
    header = _find(pages[:1], _ANNOUNCEMENT)
    identifier = header.match["identifier"] if header else None
    references = {match["identifier"] for _, page in pages for match in _ANNOUNCEMENT.finditer(page)}
    references.discard(identifier)
    return _Notice(document, role, identifier, references)


def _plan_terms(notice: _Notice, pages: Pages) -> None:
    cash = _find(
        pages,
        rf"(?:预计回购金额|回购股份(?:的)?(?:资金总额|金额)|回购金额|回购资金总额)[^。]{{0,30}}?"
        rf"(?P<min>{_NUMBER})(?P<min_unit>{_MONEY})(?:\(含\))?"
        rf"(?:[~～至-]|且不超过)(?:人民币)?(?P<max>{_NUMBER})(?P<max_unit>{_MONEY})",
    )
    if cash:
        _number(notice, "planned_amount_min", cash, "元", "min", "min_unit")
        _number(notice, "planned_amount_max", cash, "元", "max", "max_unit")
    cap = _find(pages, rf"(?:回购(?:股份)?价格上限[:：]?|回购股份(?:的)?价格[:：]?(?:为)?不超过|回购价格不超过)"
                rf"(?P<number>{_NUMBER})元/股")
    _number(notice, "price_cap", cap, "元/股")
    deadline = _find(
        pages, rf"(?:回购期限|回购股份期限|实施期限)[:：]?(?:为)?"
        rf"(?P<term>[^。;；]{{0,60}}?(?:之日起\d+个月内|至(?P<stamp>{_DATE})))",
    )
    if deadline:
        stamp = _date_from(deadline) if deadline.match["stamp"] else None
        _fact(
            notice, "buyback_deadline", deadline,
            stamp.isoformat() if stamp else deadline.match["term"], "日期" if stamp else "说明",
            deadline.match["term"],
        )
    purpose = _find(
        pages, r"(?:回购股份(?:将)?用于|本次回购(?:股份)?.{0,30}?用于|√)(?P<goal>"
        r"注销并减少(?:公司)?注册资本|减少(?:公司)?注册资本|实施(?:员工持股计划|股权激励)|"
        r"员工持股计划或股权激励|股权激励或员工持股计划|员工持股计划|股权激励|"
        r"转换(?:公司)?可转换公司债券|维护(?:公司价值及股东权益|公司价值及股东权益所必需))",
    )
    # 正文中的用途比摘要表里勾选的监管类别更具体。
    if purpose and purpose.match["goal"] in {"减少注册资本", "减少公司注册资本"}:
        purpose = _find(pages, r"(?P<goal>注销并减少(?:公司)?注册资本)") or purpose
    if purpose:
        raw = purpose.match["goal"]
        value = raw.replace("公司注册资本", "注册资本")
        _fact(notice, "purpose", purpose, value, "说明", raw)


def _adjust_buyback(notice: _Notice, pages: Pages) -> None:
    effective = _date_from(_find(
        pages, rf"(?:回购)?价格上限调整生效日期[:：]?(?P<stamp>{_DATE})",
    ))
    cap = _find(
        pages, rf"(?:调整后(?:的)?回购(?:股份)?价格上限[:：]?(?:为|不超过)?|(?:由不超过)?{_NUMBER}元/股"
        rf"(?:\(含\))?调整为不超过)(?P<number>{_NUMBER})元/股",
    )
    _number(notice, "price_cap", cap, "元/股", effective_on=effective)


def _execution_figures(
    notice: _Notice, context: Pages, table_pages: Pages, as_of: date | None,
    target: dict[str, Fact] | None = None,
) -> None:
    numeric_patterns = {
        "purchased_shares": (rf"(?:累计(?:已)?回购(?:公司)?股份|实际回购(?:公司)?股份|实际回购股数|"
                             rf"累计已回购股数|首次[^。]{{0,80}}?回购(?:公司)?股份)(?P<number>{_NUMBER})"
                             rf"(?P<unit>{_SHARES})", "股"),
        "paid_amount": (rf"(?:已支付的总金额|支付的总金额|使用资金总额|累计已回购金额|实际回购金额|"
                        rf"累计支付(?:的)?总金额|支付的金额)(?:为|[:：])?(?:人民币)?"
                        rf"(?P<number>{_NUMBER})(?P<unit>{_MONEY})", "元"),
        "share_ratio_pct": (rf"(?:占(?:公司)?总股本的(?:比例为)?|(?:累计已|实际)回购股数占总(?:股本比例)?)"
                            rf"(?P<number>{_NUMBER})%", "%"),
        "price_min": (rf"(?:回购最低价格|最低价(?:格)?为?)(?P<number>{_NUMBER})元/股", "元/股"),
        "price_max": (rf"(?:回购最高价格|最高价(?:格)?为?)(?P<number>{_NUMBER})元/股", "元/股"),
    }
    for key, (pattern, unit) in numeric_patterns.items():
        hit = _find(context, pattern)
        if hit is None and key in {"price_min", "price_max"}:
            interval = _find(table_pages, rf"实际回购价格区间(?P<min>{_NUMBER})元/股[~～至-](?P<max>{_NUMBER})元/股")
            _number(notice, key, interval, unit, "min" if key == "price_min" else "max", as_of=as_of, target=target)
        else:
            _number(notice, key, hit, unit, unit_name="unit" if unit in {"股", "元"} else None, as_of=as_of, target=target)
    fee = _find(context, r"(?P<fee>不含交易费用|不含交易手续费|含交易费用|含交易手续费)")
    if fee:
        _fact(notice, "transaction_fee_basis", fee, fee.match["fee"], "说明", as_of=as_of, target=target)


def _buyback_execution(notice: _Notice, pages: Pages) -> None:
    closing = (r"(?:本次)?(?:回购股份实施完成|已完成(?:本次)?股份回购|"
               r"回购(?:已)?实施完毕|完成了?(?:本次)?股份回购|回购股份方案已实施完毕)")
    close_at = _find(pages, rf"(?P<stamp>{_DATE})[,，]?(?:公司|本公司)?{closing}") if notice.role == "result" else None
    close = close_at
    if close is None and notice.role == "result":
        close = _find(pages, rf"(?:截至本公告披露日[,，]?)?(?:公司|本公司){closing}(?=[。:,，])")
    cumulative = _find(
        pages, rf"截至(?P<stamp>{_DATE})(?:,|，)?(?:公司|本公司)?(?:通过集中竞价(?:交易)?方式)?"
        r"(?:已经?|合计)?累计(?:已)?回购[^。]{0,300}",
    )
    first_execution = _find(
        pages, rf"(?P<stamp>{_DATE})(?:,|，)?(?:公司|本公司)?首次(?:实施|通过[^。]{{0,45}}?)回购[^。]{{0,240}}",
    )
    expiry = _find(pages, r"公司(?:董事会|股东会|股东大会)?(?:审议通过[^。]{0,50}?|决定|同意)(?:提前)?终止(?:实施)?"
                   r"(?:本次)?(?:回购|股份回购)")
    if notice.role == "termination" and expiry:
        _stage(notice, "terminated", expiry, _date_from(_find(
            pages, rf"(?P<stamp>{_DATE})[^。]{{0,70}}?(?:决定|同意)(?:提前)?终止(?:实施)?"
            r"(?:本次)?(?:回购|股份回购)",
        )))
    elif notice.role == "result" and close:
        _stage(notice, "completed", close, _date_from(close_at))
    elif notice.role in {"progress", "first_execution"}:
        trigger = cumulative or first_execution
        if trigger:
            _stage(notice, "in_progress", trigger, _date_from(trigger))
    table = _find(pages[:1], r"(?:累计已回购股数|实际回购股数)[^。]{1,160}")
    context = [(table.page, table.match[0])] if table else []
    clock = close_at or (None if close else cumulative or first_execution)
    as_of = _date_from(clock)
    if close:
        page_text = dict(pages)[close.page]
        context = [(close.page, page_text[close.match.start():].split("。", 1)[0])]
    elif cumulative or first_execution:
        trigger = cumulative or first_execution
        if trigger:
            context = [(trigger.page, trigger.match[0])]
    _execution_figures(notice, context, pages[:1], as_of)
    if notice.role in {"progress", "result"}:
        monthly = _find(
            pages, r"(?P<month>20\d{2}年\d{1,2}月)(?:份|期间|内)?[,，]"
            r"(?:公司|本公司)(?:本月|当月)?累计回购[^。]{1,290}",
        )
        if monthly and (last_day := _date(monthly.match["month"] + "末")):
            period = last_day.isoformat()[:7]
            month_facts: dict[str, Fact] = {}
            _execution_figures(notice, [(monthly.page, monthly.match[0])], [], last_day, month_facts)
            for fact in month_facts.values():
                fact["period"] = period
            if month_facts:
                notice.monthly_facts[period] = month_facts
    _date_fact(notice, "progress_through", clock, as_of)
    if notice.stage is None and Decimal(str(notice.facts.get("purchased_shares", {}).get("value", 0))) > 0:
        if table and notice.role == "progress":
            _stage(notice, "in_progress", table)
    planned_cancel = _find(
        pages, r"(?:预计公司将于|公司将于|拟于)(?P<stamp>" + _DATE + r")"
        r"[^。]{0,100}?注销本次(?:所)?回购的股份|本次(?:所)?回购的股份[^。]{0,45}?将全部用于注销",
    )
    if planned_cancel:
        _fact(notice, "disposal_status", planned_cancel, "拟注销", "说明")
        if "stamp" in planned_cancel.match.groupdict() and planned_cancel.match["stamp"]:
            scheduled = _date_from(planned_cancel)
            if scheduled:
                notice.facts["disposal_status"]["scheduled_on"] = scheduled.isoformat()


def _buyback(document: EventDocument, pages: Pages, title: str) -> _Notice | None:
    cancel = _find(
        pages, r"《[^》]{0,60}?回购[^》]{0,35}?(?:结果|完成)[^》]{0,40}?公告》"
        rf"\((?:公告)?编号[:：]?(?P<link>(?:临)?20\d{{2}}-\d{{2,4}})\)"
        rf"[^。]{{0,40}}?累计回购(?:公司)?股份(?P<shares>{_NUMBER})股[^。]{{0,110}}?完成注销",
    )
    if cancel and re.search(r"(?:年度|季度|半年度)报告|注销", title):
        notice = _notice(document, pages, "disposal")
        notice.references = {cancel.match["link"]}
        _fact(notice, "disposal_status", cancel, "已完成注销", "说明")
        notice.facts["disposal_status"]["shares"] = int(cancel.match["shares"].replace(",", ""))
        return notice
    if re.search(r"股东(?:大会|会).*决议", title):
        approved = _find(pages, rf"议案名称[:：]?《{_BUYBACK_PLAN}》.{{0,95}}?审议结果[:：]?通过")
        if not approved:
            return None
        notice = _notice(document, pages, "approval")
        notice.approval = _date_from(_find(
            pages, rf"股东(?:大会|会)召开(?:的时间|时间)[:：]?(?P<stamp>{_DATE})",
        ))
        _plan_terms(notice, pages)
        _stage(notice, "authorized", approved, notice.approval)
        return notice
    if not ("回购" in title and "股份" in title) or re.search(
        r"限制性股票|股权激励|员工持股计划|股东增持|实际控制人增持|回购注销", title,
    ):
        return None
    if re.search(r"更正|修订", title) or ("调整" in title and re.search(r"上限|金额", title)):
        role = "adjustment"
    elif "终止" in title:
        role = "termination"
    elif re.search(r"结果|实施完成|回购完成", title):
        role = "result"
    elif re.search(r"进展|首次回购", title):
        role = "first_execution" if "首次" in title else "progress"
    elif "报告书" in title:
        role = "report_book"
    elif re.search(r"回购.*股份.*方案|股份.*回购.*方案", title):
        role = "plan"
    else:
        return None
    notice = _notice(document, pages, role)
    notice.anchor = _date_from(_find(
        pages, rf"回购方案首次披露日(?:期)?[:：]?(?P<stamp>{_DATE})",
    ))
    if role == "plan":
        notice.anchor = notice.anchor or document.article.disclosure_date
    elif notice.anchor is None:
        notice.anchor = _date_from(_find(
            pages, rf"(?P<stamp>{_DATE})[^。]{{0,80}}?首次披露了?(?:回购|股份回购)",
        ))
    approval = _find(
        pages, rf"(?P<stamp>{_DATE})(?:,|，)?(?:公司)?召开[^。]{{0,65}}?股东(?:大会|会)"
        r"[^。]{0,55}?审议通过了?[^。]{0,30}?回购",
    )
    notice.approval = _date_from(approval)
    if role == "adjustment":
        _adjust_buyback(notice, pages)
    elif role == "plan":
        _plan_terms(notice, pages)
        stage_hit = _find(pages, r"本次回购(?:公司)?股份方案尚需提交[^。]{0,45}?审议")
        stage_hit = stage_hit or _find(pages, re.escape(title.removeprefix(document.article.code)))
        stage_hit = stage_hit or _find(pages[:1], _ANNOUNCEMENT)
        if stage_hit:
            _stage(notice, "plan_announced", stage_hit)
    else:
        _plan_terms(notice, pages)
        if role in {"result", "progress", "first_execution", "termination"}:
            _buyback_execution(notice, pages)
        if approval and notice.stage is None:
            _stage(notice, "authorized", approval, notice.approval)
    return notice

def _period(title: str) -> str | None:
    special = re.search(r"(20\d{2})年(?:度)?(?:第[一二三四五六七八九十百0-9]+[次期批])?特别(?:现金)?分红", title)
    if special:
        return f"{special[1]}SPECIAL"
    match = re.search(
        r"(20\d{2})年(?:(中期|上半年|半年度)|(?:度)?(?=分红|权益分派|年度|利润分配|现金股利))",
        title,
    )
    if match is None:
        return None
    return f"{match[1]}{'H1' if match[2] else 'FY'}"


def _special_batch(title: str) -> str | None:
    match = re.search(r"(第[一二三四五六七八九十百0-9]+[次期批])特别(?:现金)?分红|特别(?:现金)?分红(第[一二三四五六七八九十百0-9]+[次期批])", title)
    return (match[1] or match[2]) if match else None


def _dividend_amounts(notice: _Notice, pages: Pages) -> None:
    pattern = (
        rf"(?:A股)?每(?P<ten>10)?股(?:派发|分派|分配)?(?:现金)?"
        rf"(?:股利|股息|红利|分红)(?:为|[:：])?(?:人民币)?"
        rf"(?P<number>{_NUMBER})元(?P<tax>\((?:含税|税前)[^)]{{0,40}}\))"
    )
    payments = []
    for page, text in pages:
        for match in re.finditer(pattern, text):
            left = text[max(text.rfind("。", 0, match.start()) + 1, match.start() - 70):match.start()]
            if re.search(r"折算|参考价|扣税后", left):
                continue
            shares = re.findall(r"[AHB]股", left + match[0])
            if shares and shares[-1] in {"H股", "B股"}:
                continue
            payments.append(_Hit(page, match))
    payment = next((hit for hit in payments if hit.match[0].startswith("A股")), None)
    payment = payment or (payments[0] if payments else None)
    if payment:
        ten = bool(payment.match["ten"])
        observed = "dividend_per_10_shares" if ten else "dividend_per_share"
        derived = "dividend_per_share" if ten else "dividend_per_10_shares"
        observed_unit, derived_unit = ("元/10股", "元/股") if ten else ("元/股", "元/10股")
        _number(notice, observed, payment, observed_unit)
        raw = payment.match["number"]
        amount = Decimal(raw.replace(",", ""))
        _fact(notice, derived, payment, format(amount / 10 if ten else amount * 10, "f"), derived_unit,
              raw, observed_unit)
        notice.facts[derived]["evidence"]["method"] = "公告每10股现金分红除以10" if ten else "公告每股现金分红乘以10"
        _fact(notice, "dividend_tax_basis", payment, "含税", "说明", payment.match["tax"])
    if notice.role not in {"implementation", "distributed", "adjustment"}:
        return
    count = _find(
        pages, rf"(?:后的股本|实际参与(?:现金分红派息|分红|分配)的(?:A股股本|股份数量|总股本)(?:为|[:：]?)|"
        rf"以公司现有总股本(?:扣除|剔除)[^。]{{0,50}}?后的)(?P<number>{_NUMBER})股(?:为基数|[,，。]|实际)",
    )
    _number(notice, "eligible_shares", count, "股")
    total = _find(
        pages, rf"(?:股\*{_NUMBER}元/股=|(?:A股实际派发的现金分红总额|实际派发的现金分红总额|"
        rf"派发现金红利总额)(?:共计|为|[:：]?)|实际派发现金红利(?:共计|总计|金额为))"
        rf"(?:人民币)?(?P<number>{_NUMBER})元",
    )
    _number(notice, "dividend_total", total, "元")
    schedule_labels = {
        "record_date": r"股权登记日",
        "ex_date": r"(?:除权除息日|除息日)(?:及(?:现金)?红利发放日)?",
        "payable_date": r"(?:现金红利发放日|红利发放日|现金股息支付日|现金红利派发日)",
    }
    for key, label in schedule_labels.items():
        _date_fact(notice, key, _find(pages, rf"{label}[：:]?(?:为)?[：:]?(?P<stamp>{_DATE})"))


def _dividend(document: EventDocument, pages: Pages, title: str) -> _Notice | None:
    if not re.search(r"分红|权益分派|利润分配|派息|派发|股东(?:会|大会).*决议", title):
        return None
    if re.search(r"^[^A]*[HB]股", title) and "A股" not in title:
        return None
    period = _period(title)
    if re.search(r"股东(?:大会|会).*决议", title):
        approval = _find(
            pages, r"议案名称[:：]?《(?P<proposal>20\d{2}年(?:度|中期|半年度)?"
            r"(?:第[一二三四五六七八九十百0-9]+[次期批])?(?:特别(?:现金)?)?(?:分红|利润分配)[^》]{0,40})》"
            r".{0,95}?审议结果[:：]?通过",
        )
        if not approval:
            return None
        notice = _notice(document, pages, "approval")
        notice.period = _period(approval.match["proposal"])
        notice.batch = _special_batch(approval.match["proposal"])
        notice.approval = _date_from(_find(
            pages, rf"股东(?:大会|会)召开(?:的时间|时间)[:：]?(?P<stamp>{_DATE})",
        ))
        _stage(notice, "authorized", approval, notice.approval)
        return notice if notice.period else None
    if re.search(r"派发完成|完成派发|发放完成|派发完毕|发放结果", title):
        role = "distributed"
    elif re.search(r"终止|取消", title):
        role = "termination"
    elif re.search(r"更正|修订|调整", title):
        role = "adjustment"
    elif "实施" in title and not re.search(r"实施预告|尚未实施|暂缓实施", title):
        role = "implementation"
    elif re.search(r"方案|预案", title):
        role = "plan"
    else:
        return None
    notice = _notice(document, pages, role)
    notice.period = period
    notice.batch = _special_batch(title)
    corrected = _find(pages, r"(?:更正|修订|调整)后[:：]")
    if role == "adjustment" and corrected:
        pages = [
            (page, text[corrected.match.end():] if page == corrected.page else text)
            for page, text in pages if page >= corrected.page
        ]
    _dividend_amounts(notice, pages)
    if role == "distributed":
        confirmed = _find(pages, rf"(?P<stamp>{_DATE})?[^。]{{0,30}}?(?:已(?:全部)?完成(?:现金红利|股息)派发|"
                           r"(?:现金红利|股息)已(?:全部)?派发(?:完成|完毕)|(?:现金红利|股息)已全部发放)")
        if confirmed:
            _stage(notice, "distributed", confirmed,
                   _date_from(confirmed) if confirmed.match["stamp"] else None)
    elif role == "termination":
        decision = _find(pages, r"(?:决定|审议通过|同意)[^。]{0,45}?(?:终止|取消)[^。]{0,30}?(?:利润分配|派息|分红)")
        if decision:
            _stage(notice, "terminated", decision)
    elif role == "implementation" and notice.facts.get("record_date") and notice.facts.get("payable_date"):
        schedule = _find(pages, rf"股权登记日[：:]?(?:为)?[：:]?(?P<stamp>{_DATE})")
        if schedule:
            _stage(notice, "implementation_announced", schedule)
    elif role == "plan" and notice.facts.get("dividend_per_10_shares"):
        board = _find(pages, rf"(?:公司)?于(?P<stamp>{_DATE})召开[^。]{{0,50}}?(?:董事会|股东会|股东大会)"
                      r"[^。]{0,85}?审议通过了?《(?![^》]{0,60}?授权)[^。]{0,45}?"
                      r"(?:分红|利润分配)[^。]{0,30}?[>》]")
        unneeded = _find(pages, r"(?:无需提交股东(?:大会|会)审议|"
                         r"已获股东(?:大会|会)审议通过|经股东(?:大会|会)审议通过)")
        if board and (unneeded or re.search(r"股东(?:大会|会)", board.match[0].split("审议通过", 1)[0])):
            _stage(notice, "authorized", board, _date_from(board))
        else:
            original = _find(pages, r"每(?:10)?股(?:派发|分派|分配)?(?:现金)?(?:股息|红利|分红|股利)")
            if original:
                _stage(notice, "plan_announced", original)
    if notice.stage is None and not notice.facts:
        return None
    return notice


def _identifiers(notice: _Notice) -> set[str]:
    identifiers = {notice.document.article.upstream_id}
    if notice.identifier:
        identifiers.add(notice.identifier)
    return identifiers


def _matching_approval(notice: _Notice, plan: _Notice) -> bool:
    keys = {"price_cap", "planned_amount_max", "planned_amount_min"}.intersection(notice.facts, plan.facts)
    return bool(keys) and all(
        Decimal(str(notice.facts[key]["value"])) == Decimal(str(plan.facts[key]["value"])) for key in keys
    )


def _buyback_batch(groups: dict[date, list[_Notice]], notice: _Notice) -> date | None:
    when = notice.document.article.disclosure_date
    found = [
        anchor for anchor, members in groups.items()
        if anchor <= when and notice.references.intersection(
            identifier for member in members for identifier in _identifiers(member)
        )
    ]
    if len(found) == 1:
        return found[0]
    if notice.role == "approval" and not found and notice.approval:
        found = [anchor for anchor, members in groups.items() if anchor <= notice.approval and any(
            member.approval == notice.approval for member in members
        )]
        if not found:
            # 决议公告未重录首次披露日时，用相同经审议条款定位唯一方案。
            found = [
                anchor for anchor, members in groups.items() if anchor <= notice.approval
                and any(member.role == "plan" and _matching_approval(notice, member) for member in members)
                and all(member.approval in {None, notice.approval} for member in members)
            ]
        if len(found) == 1:
            return found[0]
    return None


def _buyback_groups(notices: list[_Notice]) -> list[tuple[str, list[_Notice]]]:
    grouped: dict[date, list[_Notice]] = defaultdict(list)
    for notice in notices:
        if notice.anchor:
            grouped[notice.anchor].append(notice)
    for notice in notices:
        if notice.anchor is None:
            anchor = _buyback_batch(grouped, notice)
            if anchor:
                grouped[anchor].append(notice)
    return [(anchor.isoformat(), group) for anchor, group in grouped.items()]


def _special_groups(period: str, notices: list[_Notice]) -> dict[str, list[_Notice]]:
    grouped: dict[str, list[_Notice]] = defaultdict(list)
    pending = []
    for notice in notices:
        if notice.batch or notice.role == "plan":
            article = notice.document.article
            anchor = notice.batch or notice.identifier or article.upstream_id
            grouped[f"{period}:{anchor}"].append(notice)
        else:
            pending.append(notice)
    for notice in pending:
        matched = [
            group for group in grouped.values()
            if any(notice.references & _identifiers(other) for other in group)
        ]
        if len(matched) == 1:
            matched[0].append(notice)
        elif notice.role in {"implementation", "distributed"} and notice.stage and not matched:
            # 实施公告自身可以证实一批，缺少关联凭据时保持独立候选。
            identifier = notice.identifier or notice.document.article.upstream_id
            grouped[f"{period}:{identifier}"].append(notice)
    return grouped


def _dividend_groups(notices: list[_Notice]) -> list[tuple[str, list[_Notice]]]:
    grouped: dict[str, list[_Notice]] = defaultdict(list)
    for notice in notices:
        if notice.period:
            grouped[notice.period].append(notice)
    for special in [period for period in grouped if period.endswith("SPECIAL")]:
        grouped.update(_special_groups(special, grouped.pop(special)))
    for notice in notices:
        if not notice.period:
            bound = [
                period for period, group in grouped.items()
                if any(notice.references & _identifiers(member) for member in group)
            ]
            if len(bound) == 1:
                grouped[bound[0]].append(notice)
    return list(grouped.items())


def _publication(notice: _Notice) -> date:
    return notice.document.article.disclosure_date


def _resolved_values(entries: list[tuple[_Notice, Fact]]) -> list[Fact]:
    if len(entries) == 1:
        return [entries[0][1]]
    exact = [_beijing(notice.document.article.published_at) for notice, _ in entries]
    if all(timestamp is not None for timestamp in exact) and len(set(exact)) > 1:
        latest = max(stamp for stamp in exact if stamp is not None)
        entries = [entry for entry, stamp in zip(entries, exact, strict=True) if stamp == latest]
    if len(entries) > 1:
        revisions = [
            (notice, fact) for notice, fact in entries
            if notice.role == "adjustment"
            and all(notice is other or notice.references & _identifiers(other) for other, _ in entries)
        ]
        if len(revisions) == 1:
            return [revisions[0][1]]
    unique: dict[tuple[Any, str], Fact] = {}
    for _, fact in entries:
        value = fact["value"]
        unit = fact["unit"]
        comparable = Decimal(str(value)) if unit in {"元", "元/股", "元/10股", "%", "股"} else value
        unique.setdefault((comparable, unit), fact)
    return list(unique.values())


def _fact_versions(
    members: list[_Notice], key: str, cutoff: date, snapshot: date | None,
) -> tuple[list[tuple[_Notice, Fact]], list[Fact]]:
    entries = [(item, item.facts[key]) for item in members if key in item.facts]
    if key in _SNAPSHOT_FIELDS:
        completed_without_day = [
            item for item in members if item.stage == "completed" and item.stage_date is None
        ]
        if completed_without_day:
            entries = [(item, fact) for item, fact in entries if item in completed_without_day]
        elif snapshot:
            entries = [(item, fact) for item, fact in entries if fact.get("as_of") == snapshot.isoformat()]
        entries = [
            (item, fact) for item, fact in entries
            if not fact.get("as_of") or date.fromisoformat(fact["as_of"]) <= cutoff
        ]
    if key == "disposal_status" and any(fact["value"] == "已完成注销" for _, fact in entries):
        entries = [(item, fact) for item, fact in entries if fact["value"] == "已完成注销"]
    if key == "price_cap":
        adjustments = [(item, fact) for item, fact in entries if item.role == "adjustment"]
        baseline = [(item, fact) for item, fact in entries if item.role == "plan"]
        if adjustments:
            # 报告书和进展公告里的重录不能覆盖独立调整公告的生效约束。
            original = baseline or [
                (item, fact) for item, fact in entries
                if item.role not in {"adjustment"} and _publication(item) < min(
                    _publication(change) for change, _ in adjustments
                )
            ]
            entries = original + adjustments
    pending = [
        fact for _, fact in entries if fact.get("effective_on") and date.fromisoformat(fact["effective_on"]) > cutoff
    ]
    live = [(item, fact) for item, fact in entries if fact not in pending]
    if not live:
        return live, pending
    latest = max(_publication(item) for item, _ in live)
    return [(item, fact) for item, fact in live if _publication(item) == latest], pending


def _expired_buyback(
    deadline: Fact | None, members: list[_Notice], cutoff: date, stage: str | None,
) -> bool:
    if not deadline or stage not in {"authorized", "in_progress"}:
        return False
    if deadline["unit"] == "日期":
        return date.fromisoformat(deadline["value"]) < cutoff
    interval = re.search(r"审议通过[^。]{0,30}?之日起(\d+)个月内", deadline["value"])
    approval = next((member.approval for member in members if member.approval), None)
    if interval is None or approval is None:
        return False
    year, month = divmod(approval.month - 1 + int(interval[1]), 12)
    year += approval.year
    month += 1
    nominal_end = date(year, month, min(approval.day, monthrange(year, month)[1]))
    return nominal_end < cutoff


def _event(event_type: EventType, label: str, members: list[_Notice], cutoff: date) -> dict[str, Any] | None:
    stage_items = [
        member for member in members
        if member.stage and (not member.stage_date or member.stage_date <= cutoff)
    ]
    if not stage_items:
        return None
    stage_items.sort(key=lambda item: (
        _STAGES.get(item.stage or "", 0), item.stage_date or date.min, _publication(item),
        item.role == "approval",
    ), reverse=True)
    stage_notice: _Notice | None = stage_items[0]
    stage_conflicts = []
    all_notices = members
    first = min(members, key=_publication)
    article = first.document.article
    symbol = article.code.split(".", 1)[0]
    terminal = [item for item in stage_items if _STAGES.get(item.stage or "", 0) == 4]
    if terminal:
        latest = max(_publication(item) for item in terminal)
        same_day = [item for item in terminal if _publication(item) == latest]
        versions = _resolved_values([
            (item, {"value": item.stage, "unit": "说明", "stage_date": item.stage_date.isoformat() if item.stage_date else None,
                    "evidence": item.stage_evidence})
            for item in same_day
        ])
        if len(versions) == 1:
            stage_notice = next(item for item in same_day if item.stage_evidence is versions[0]["evidence"])
            members = [item for item in members if item not in same_day or item.stage == stage_notice.stage]
        else:
            stage_conflicts = versions
            # 两个相反的终态同时可见时，保留先前能确认的阶段和各自原文。
            stage_notice = next((item for item in stage_items if item not in terminal), None)
            members = [item for item in members if item not in same_day]
    snapshot_dates = [
        date.fromisoformat(item.facts["progress_through"]["value"])
        for item in members if "progress_through" in item.facts
        and date.fromisoformat(item.facts["progress_through"]["value"]) <= cutoff
    ]
    snapshot = max(snapshot_dates, default=None)
    facts: dict[str, Fact] = {}
    conflicts: dict[str, list[Fact]] = {}
    upcoming: dict[str, list[Fact]] = {}
    for key in sorted({name for member in members for name in member.facts}):
        versions, pending = _fact_versions(members, key, cutoff, snapshot)
        if pending:
            upcoming[key] = pending
        if versions:
            choices = _resolved_values(versions)
            if len(choices) == 1:
                facts[key] = choices[0]
            else:
                conflicts[key] = choices
    monthly: dict[str, dict[str, Fact]] = {}
    monthly_conflicts: dict[str, dict[str, list[Fact]]] = {}
    for period in sorted({name for member in members for name in member.monthly_facts}):
        versions = [member for member in members if period in member.monthly_facts]
        latest = max(_publication(member) for member in versions)
        versions = [member for member in versions if _publication(member) == latest]
        for key in sorted({name for member in versions for name in member.monthly_facts[period]}):
            same_field = [
                (member, member.monthly_facts[period][key]) for member in versions if key in member.monthly_facts[period]
            ]
            choices = _resolved_values(same_field)
            if len(choices) == 1:
                monthly.setdefault(period, {})[key] = choices[0]
            else:
                monthly_conflicts.setdefault(period, {})[key] = choices
    gaps = [f"{EVENT_FIELD_NAMES[key]}的同日公告存在冲突，无法确认适用值" for key in conflicts]
    if stage_conflicts:
        gaps.append("同日公告对事项终态的陈述相冲突，尚不能确认最终阶段。")
    stage = stage_notice.stage if stage_notice else None
    if _expired_buyback(facts.get("buyback_deadline"), members, cutoff, stage):
        gaps.append("公告列明的回购期限已过，尚未核到本批次结果或终止公告。")
    return {
        "event_ref": f"{symbol}:{event_type}:{label}",
        "period": None if event_type == "buyback" else label.split(":", 1)[0],
        "title": article.title,
        "first_disclosed_date": label if event_type == "buyback" else _publication(first).isoformat(),
        "latest_disclosed_date": max(_publication(item) for item in all_notices).isoformat(),
        "stage": stage,
        "stage_date": stage_notice.stage_date.isoformat() if stage_notice and stage_notice.stage_date else None,
        "stage_evidence": stage_notice.stage_evidence if stage_notice else None,
        "facts": facts,
        "gaps": gaps,
        "conflicts": conflicts,
        "stage_conflicts": stage_conflicts,
        "upcoming_facts": upcoming,
        "monthly_snapshots": monthly,
        "monthly_conflicts": monthly_conflicts,
        "announcement_ids": sorted({identifier for item in all_notices for identifier in _identifiers(item)}),
    }


def collect_events(event_type: EventType, documents: Sequence[EventDocument], cutoff: datetime) -> list[dict[str, Any]]:
    """将同证券的可见公告解析为分批事项，并快照化截止日适用的事实。"""
    local_cutoff = cutoff.astimezone(BEIJING) if cutoff.tzinfo else cutoff.replace(tzinfo=BEIJING)
    cutoff_day = local_cutoff.date()
    notices = []
    for document in documents:
        article = document.article
        published = _beijing(article.published_at)
        if article.disclosure_date > cutoff_day or (published and published > local_cutoff) or not document.pages:
            continue
        pages = [(number, _compact(page)) for number, page in enumerate(document.pages, 1) if page]
        title = _compact(article.title)
        parsed = _buyback(document, pages, title) if event_type == "buyback" else _dividend(document, pages, title)
        if parsed:
            notices.append(parsed)
    groups = _buyback_groups(notices) if event_type == "buyback" else _dividend_groups(notices)
    events = [event for label, members in groups if (event := _event(event_type, label, members, cutoff_day))]
    return sorted(events, key=lambda item: (item["first_disclosed_date"], item["latest_disclosed_date"]), reverse=True)
