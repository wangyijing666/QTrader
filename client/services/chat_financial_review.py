"""把财报解读问题送到现有个股指标入口，并展示同版报告回执。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from client.services.chat_fact_summary import external_text

if TYPE_CHECKING:
    from client.services.chat_analysis import ReportReviewPlan


_REPORT_DATE = r"(?:(20\d{2})\s*[年-])?\s*(\d{1,2})\s*[月-]\s*(\d{1,2})日?"
_REPORT_CUTOFF = re.compile(rf"(?:截至|截止(?:到)?)\s*{_REPORT_DATE}")
_REPORT_VISIBLE_AT = re.compile(
    rf"(?:以|站在)?\s*{_REPORT_DATE}\s*(?:当时|那时|当日|当天|之前|以前|前)?\s*"
    r"(?:能看到|能查到|可见|已公开|已披露|已发布)(?:的?(?:公开)?(?:资料|信息|财报|报告|公告))?(?:为准)?"
)
_SINGLE_QUARTER = re.compile(
    r"(?:第?([二四]|(?<!\d)[24])\s*季(?:度)?|Q([24])(?![0-9a-z]))(\s*报(?:告)?)?",
    re.IGNORECASE,
)
_REPORT_YEAR = re.compile(
    r"(20\d{2}|前年|去年|今年|本年)\s*(?:年\s*)?(?:的\s*)?"
    r"(?:年报|年度报告|半(?:年|年度)报|第?[一二三四1-4]\s*季|Q[1-4]|财报)",
    re.IGNORECASE,
)
_REVIEW_FIELDS = {
    "revenue": r"(?:营收|营业(?:总)?收入)(?!占比)",
    "parent_net_profit": r"(?:归母(?:净利润|净利|利润)|归属于(?:上市公司|母公司)(?:普通)?股东的净利润)(?![率润])",
    "operating_cashflow": r"经营(?:活动)?(?:产生的)?(?:净)?现金(?:净)?流",
}
_OTHER_REVIEW_FIELDS = re.compile(
    r"扣(?:除非经常性损益|非)(?:后的?|的)?(?:归母)?(?:净利(?:润)?|利润)|"
    r"(?:合并|母公司)(?:单体)?净利润(?:率)?|净利润率|净利率|"
    r"ROE|ROA|EPS|每股收益|每股经营现金流|(?:净资产|总资产)收益率|毛利率|营业利润率|"
    r"资产负债率|(?:营收|营业(?:总)?收入)占比|营业利润|营业成本|(?:投资|筹资)(?:活动)?现金流",
    re.IGNORECASE,
)
_QUARTER_END = {"Q2": "-06-30", "Q4": "-12-31"}
_PERIOD_MONTHS = {"03-31": "1 至 3 月", "06-30": "4 至 6 月单季",
                  "09-30": "7 至 9 月单季", "12-31": "10 至 12 月单季"}
_DERIVATION_TEXT = {"disclosed_quarter": "单季原文", "cumulative_difference": "累计相减"}


def requested_single_quarter(question: str, plan: ReportReviewPlan | None = None) -> str | None:
    """从原问确认二、四季度单季，保留明确限定的累计口径。"""
    if re.search(r"全年累计|上半年累计|年初(?:到|至)", question):
        return None
    explicit_single = bool(re.search(r"单季|本季度|当季度", question))
    mentions = tuple(_SINGLE_QUARTER.finditer(question))
    if mentions:
        quarters = {"Q2" if (match[1] or match[2]) in {"二", "2"} else "Q4"
                    for match in mentions if not match[3] or explicit_single}
        return next(iter(quarters)) if len(quarters) == 1 else None
    if plan and plan.basis == "quarter":
        return _planned_split_quarter(plan)
    return None


def _planned_split_quarter(plan: ReportReviewPlan) -> str | None:
    """从路由计划识别待拆分的二、四季度。"""
    if plan.report_type:
        return plan.report_type if plan.report_type in _QUARTER_END else None
    return next((kind for kind, ending in _QUARTER_END.items() if (plan.report_period or "").endswith(ending)), None)


def _review_scope(question: str) -> str:
    """保留需要交付的指标，忽略用户明确排除的部分。"""
    return re.sub(r"(?:不要|不查|不看|不用|不需要|无需)[^，,。！？；;]+", "", question)


def requested_review_fields(question: str) -> list[str]:
    """识别问题明确点名的单季解读指标。"""
    scope = _OTHER_REVIEW_FIELDS.sub("", _review_scope(question))
    return [key for key, pattern in _REVIEW_FIELDS.items() if re.search(pattern, scope)]


def unsupported_single_quarter_fields(question: str) -> list[str]:
    """识别不能用三个正式单季指标替代的不同会计口径与字段。"""
    scope = _review_scope(question)
    fields = _OTHER_REVIEW_FIELDS.findall(scope)
    unspecified = re.sub(_REVIEW_FIELDS["parent_net_profit"], "", _OTHER_REVIEW_FIELDS.sub("", scope))
    if "净利润" in unspecified:
        fields.append("净利润")
    return list(dict.fromkeys(fields))


def _report_year(question: str, today: date) -> int | None:
    """从财报期间短语取年份，避免把可见截止日期当成报告期。"""
    if not (match := _REPORT_YEAR.search(question)):
        return None
    relative = {"前年": -2, "去年": -1, "今年": 0, "本年": 0}
    year = match[1]
    return int(year) if year.isdigit() else today.year + relative[year]


def is_report_time_constraint(text: str) -> bool:
    """识别仅指定公开截止的短语，保留点名资料来源的限制。"""
    phrase = text.strip(" ，。；")
    return bool(_REPORT_CUTOFF.fullmatch(phrase) or _REPORT_VISIBLE_AT.fullmatch(phrase))


def report_review_arguments(plan: ReportReviewPlan, codes: list[str], question: str,
                            today: date, *, local_only: bool, previous_question: str = "") -> dict[str, Any]:
    """分别保留用户所问报告期与历史可见截止。"""
    quarter = requested_single_quarter(question, plan)
    report_type = quarter or plan.report_type
    report_period = plan.report_period
    if quarter:
        report_year = _report_year(question, today) or _report_year(previous_question, today)
        if not report_year and report_period:
            report_year = int(report_period[:4])
        report_period = f"{report_year}{_QUARTER_END[quarter]}" if report_year else None
    window: dict[str, Any] = {"mode": "latest"}
    if report_period:
        window = {"mode": "report_period", "end_date": report_period}
    if report_type:
        if not report_period:
            window = {"mode": "last_n_reports", "n": 1}
        window["report_type"] = report_type
    group: dict[str, Any] = {"symbols": codes, "metrics": ["report_review"], "time": window}
    if plan.dimension:
        group["report_dimension"] = plan.dimension
    basis = plan.basis
    if quarter:
        basis = "quarter"
    elif basis == "quarter" and _planned_split_quarter(plan):
        basis = None
    if basis:
        group["report_basis"] = basis
    if basis == "quarter" and report_type in _QUARTER_END and (fields := requested_review_fields(question)):
        group["report_metrics"] = fields
    if plan.report_scope:
        group["report_scope"] = plan.report_scope
    cutoff = _visible_cutoff(question, today)
    if cutoff is None and previous_question and not re.search(r"现在|如今|目前|按最新(?:披露|版本|资料)", question):
        cutoff = _visible_cutoff(previous_question, today)
    if cutoff or plan.known_at:
        group["known_at"] = cutoff or plan.known_at
    return {"requests": [group], **({"local_only": True} if local_only else {})}


def _visible_cutoff(question: str, today: date) -> str | None:
    """保留用户明确给出的披露截止日或北京时间。"""
    from client.services.chat_analysis import requested_cutoff

    clause = re.sub(r"\s+(?=[年月日])|(?<=[年月日])\s+", "", question)
    cutoff = requested_cutoff(clause, today)
    explicit = _REPORT_CUTOFF.search(clause) or _REPORT_VISIBLE_AT.search(clause)
    if cutoff:
        return cutoff.isoformat()
    return date(int(explicit[1] or today.year), int(explicit[2]), int(explicit[3])).isoformat() if explicit else None


def _report_link(url: Any, page: int | None = None, label: str | None = None) -> str:
    """只把核验结果里的正式原文地址作为引用。"""
    if not isinstance(url, str) or re.search(r"[\s<>()]", url):
        return ""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        return ""
    if page:
        caption = f"{external_text(label)}第 {page} 页" if label else f"原文第 {page} 页"
        return f"[{caption}]({url.split('#', 1)[0]}#page={page})"
    return f"[财报原文]({url})"


def _money(value: str, *, signed: bool = False, yuan: bool = False) -> str:
    """默认按亿元显示金额，明确指定元时保留原始精度。"""
    amount = Decimal(value)
    if yuan:
        exact = format(amount, "f")
        return f"{exact.rstrip('0').rstrip('.') if '.' in exact else exact} 元"
    amount /= Decimal(100000000)
    return f"{amount:+,.2f} 亿元" if signed else f"{amount:,.2f} 亿元"


def report_review_text(result: dict[str, Any], *, question: str = "", known_at: str | None = None) -> str:
    """用确定取到的报表值、来源和缺口回应用户。"""
    from client.services.stock_indicator_report_review import METRIC_NAMES

    if result.get("error"):
        return "未能核对财报查询参数，请检查报告期或可见截止。"
    yuan = bool(re.search(r"(?:多少|单位[是为]?|用|按|以)\s*元(?![/每])", question))
    blocks: list[str] = []
    for row in result.get("results") or ():
        value = row.get("value")
        visible_at = ""
        if known_at:
            verified = row.get("known_at") or known_at
            verified = verified[:10] if len(known_at) == 10 else verified.replace("T", " ").split("+", 1)[0]
            visible_at = f"资料可见截止为 {verified}。"
        if not isinstance(value, dict):
            link = _report_link(row.get("evidence_ref"))
            blocks.append(" ".join(filter(None, (row.get("symbol"), external_text(row.get("report_period") or ""),
                                                 external_text(row.get("reason") or "未核到财报解读依据。"), visible_at, link))))
            continue
        report = value["report"]
        origin = value["original_url"]
        as_of = (report.get("published_at") or report["date"]).replace("T", " ").split("+", 1)[0]
        parts = [f"**{external_text(report['title'])}** · 报告期末 {report['report_period']} · 披露于 {as_of} "
                 f"{_report_link(origin)}"]
        end_month = report["report_period"][5:]
        if value.get("report_basis") == "quarter" or end_month in {"03-31", "09-30"}:
            period = ("1 至 9 月累计" if end_month == "09-30" and value.get("report_basis") != "quarter"
                      else _PERIOD_MONTHS[end_month])
            parts.append(f"统计期间为 {report['report_period'][:4]} 年 {period}。")
        if visible_at:
            parts.append(visible_at)
        if reasons := value["explanations"]:
            parts.append("\n".join(f"- 公司披露，{external_text(item['text'])}。 {_report_link(origin, item['page'])}"
                                   for item in reasons))
        if metrics := value["metrics"]:
            table = ["| 合并口径 | 本期 | 上年同期 | 同比 | 依据 |", "| --- | ---: | ---: | ---: | --- |"]
            for key, item in metrics.items():
                yoy = f"{Decimal(item['yoy_pct']):+,.2f}%" if item["yoy_pct"] is not None else "口径待核"
                prior = _money(item["prior"], yuan=yuan) if item.get("prior") is not None else "未核到原值"
                if item.get("prior") is None and item["yoy_pct"] is not None:
                    yoy += "（原文）"
                if evidence := item.get("evidence"):
                    refs = " ".join(dict.fromkeys(filter(None, (
                        _report_link(ref.get("url"), ref.get("page"), ref.get("label")) for ref in evidence
                    ))))
                else:
                    refs = _report_link(origin, item["page"])
                    if (prior_page := item.get("prior_page")) and prior_page != item["page"]:
                        refs += " " + _report_link(origin, prior_page)
                if derivation := _DERIVATION_TEXT.get(item.get("derivation", "")):
                    refs = f"{derivation} {refs}".rstrip()
                table.append(f"| {METRIC_NAMES[key]} | {_money(item['current'], yuan=yuan)} | {prior} | {yoy} | {refs} |")
            parts.append("\n".join(table))
        if segment := value.get("segments"):
            changes = segment.get("revenue_changes") or []
            if changes:
                ref = segment.get("reference_revenue") or {}
                total = ref.get("revenue_change_amount") or {}
                aligned = (
                    (company := metrics.get("revenue")) is not None
                    and (ref.get("revenue") or {}).get("status") == "ok"
                    and (ref.get("prior_revenue") or {}).get("status") == "ok"
                    and Decimal(ref["revenue"]["value"]) == Decimal(company["current"])
                    and Decimal(ref["prior_revenue"]["value"]) == Decimal(company["prior"])
                )
                label = ("分部披露总额与合并营收口径对齐，以下为已核验的分项收入变化。"
                         if aligned and total.get("status") == "ok"
                         else "以下分项可按原表查看，分部范围与公司整体的增量关系仍待核对。")
                details = "，".join(f"{external_text(item['item'])} {_money(item['value'], signed=True)}" for item in changes)
                pages = sorted({ref["page"] for item in changes for ref in item.get("evidence", [])
                                if ref.get("page") and ref.get("url") == origin})
                refs = " ".join(_report_link(origin, page) for page in pages)
                parts.append((label + "\n\n" + details + "。 " + refs).rstrip())
        if gaps := value.get("gaps"):
            parts.append("**证据缺口**\n\n" + "\n".join(f"- {external_text(item)}" for item in gaps))
        blocks.append("\n\n".join(parts))
    return "\n\n".join(blocks) or "没有取得可核实的定期报告。"
