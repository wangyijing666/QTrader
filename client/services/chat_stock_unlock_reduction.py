"""从用户原话和已核会话引用中解析解禁、减持事实查询。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from typing import Any
from urllib.parse import urlsplit

from client.services.chat_company_event import (
    _CANDIDATE_ANNOUNCEMENT, _CLOCK, _CUTOFF, _DATE, _OFFICIAL_SOURCES, _coverage_text, _dates, _parse_day, _short_value,
)
from client.services.market_quote_time import BEIJING
from client.services.stock_unlock_reduction_contract import FIELD_GROUPS, FIELD_NAMES, STAGE_NAMES, TOOL
from client.services.tdx_file_parser import is_a_share

_UNLOCK = re.compile(r"解禁|上市流通|限售(?:股|期|安排)|锁定")
_REDUCTION = re.compile(r"减持|套现|成交|(?:打算|准备|计划|拟|实际|已经|最终|能|可以)(?:再)?卖|卖[了完]|卖的跟")
_HOLDER = re.compile(r"^([\u4e00-\u9fffA-Za-z· ]{2,50}?)(?=(?:这|那)(?:一)?(?:批|轮|次)|的(?:减持|解禁))")
_GENERIC_HOLDER = re.compile(r"今年|去年|这次|那次|当时|刚才|多少|以后|公告|之前|已经|想看|阶段|解禁|减持|结果|计划|告诉我|看一下|只查")
_OTHERS = re.compile(r"其他|其余|各个股东|所有股东|全部股东|股东名单|分别是谁")
_RESELECT = re.compile(r"(?:换|改)(?:到|成|看|查)?(?:另)?一(?:批|轮|次)|另一(?:批|轮|次)")
_NEW_ROUND = {
    "latest": r"(?:最近|最新)(?:的)?一(?:轮|批|次)|最新批次",
    "next": r"下一(?:轮|批|次)|接下来那批",
    "current": r"目前在|现在在|正在(?:实施|执行|进行)",
}
_CURRENT = re.compile(r"现在|目前|今天|今日|最新可见")
_PLAN = re.compile(r"打算|准备|拟卖|计划|能卖|可以卖|上限")
_STAGE = re.compile(r"进展|进度|阶段|哪一步|开始了[吗没]|(?:结束|完成|卖完)了?[吗没]|结果(?:出了|公布了|披露了)")
_SPAN = re.compile(r"\s*(?:至|到|~|～|—|–|－|-)\s*")
_OFFICIAL_HOSTS = _OFFICIAL_SOURCES | {"star.sse.com.cn", "reportdocs.static.szse.cn"}
_EXTRA_FIELD_NAMES = {
    "total_share_ratio": "占总股本比例", "total_shares": "总股本",
    "holder_count": "涉及股东数", "share_origin": "股份来源", "lock_months": "股份锁定期",
    "issued_shares": "原发行股数", "registration_date": "股份登记日", "plan_ratio": "计划上限占总股本比例",
    "plan_methods": "计划按方式上限", "actual_start": "已披露成交开始日", "actual_through": "实际成交统计截止",
    "actual_ratio": "实际成交占总股本比例", "price_min": "成交最低价", "price_max": "成交最高价",
    "remaining_shares": "本轮未执行额度", "holding_before": "减持前持股",
    "holding_after_ratio": "减持后持股占比", "related_listing_date": "相关上市流通日",
}


class UnsupportedStockUnlockReduction(ValueError):
    """所问证券不属于已支持的沪深 A 股。"""


@dataclass(frozen=True)
class ChatStockUnlockReduction:
    """一次查询的正式参数和已确认会话范围。"""

    arguments: dict[str, Any]
    label: str

    def binding(self, raw: dict[str, Any]) -> dict[str, Any]:
        """只保存工具确认的批次引用以及本轮参数。"""
        confirmed = {row["topic"]: row for row in raw.get("results", []) if row.get("event_ref")}
        selector = dict(self.arguments.get("selector") or {})
        if len(confirmed) == 1:
            selector["event_ref"] = next(iter(confirmed.values()))["event_ref"]
            for key in ("announcement_id", "first_disclosed_on", "recency"):
                selector.pop(key, None)
        aliases = [name for row in confirmed.values() for name in [row.get("holder"), *(row.get("aliases") or [])]
                   if isinstance(name, str) and name]
        return {**self.arguments, "selector": selector, "label": raw.get("name") or self.label,
                "aliases": aliases, "references": {topic: row["event_ref"] for topic, row in confirmed.items()},
                "stages": {topic: row.get("stage") for topic, row in confirmed.items()}}


def _split_period(text: str, topics: list[str]) -> tuple[str, tuple[re.Match[str], re.Match[str]] | None]:
    """暂取出明确的业务范围，使它不会被认成公开截止。"""
    dates = list(_DATE.finditer(text))
    for first, last in zip(dates, dates[1:]):
        if _SPAN.fullmatch(text[first.end():last.start()]):
            without = f"{text[:first.start()]} 所问期间 {text[last.end():]}"
            return without, (first, last)
    if topics == ["reduction"]:
        for stamp in dates:
            before, after = text[:stamp.start()], text[stamp.end():]
            if not _CUTOFF.search(before) and not _CLOCK.match(after) and re.match(
                r"\s*(?:当天|当日|那天)?\s*(?:实际|累计|已经)?\s*(?:卖了|减持了|成交了?)", after
            ):
                return f"{before} 所问期间 {after}", (stamp, stamp)
    return text, None


def _window(text: str, topics: list[str], day: date,
            span: tuple[re.Match[str], re.Match[str]] | None) -> dict[str, str] | None:
    """按问题指定的业务轴和自然期间确定起止。"""
    axis = "listing_date" if "unlock" in topics else "disclosed_on"
    if re.search(r"公告(?:发布时间|日期|区间)|披露区间|(?:期间|日期).{0,5}(?:公告|披露)", text):
        axis = "disclosed_on"
    elif topics == ["reduction"]:
        if re.search(r"实际|成交|这段.{0,8}卖|这段.{0,8}减持|卖了", text):
            axis = "trade_period"
        elif re.search(r"(?:计划|实施|减持)窗口|(?:可|能)执行|能卖的时间", text):
            axis = "plan_window"
    if span:
        first, last = span
        start = _parse_day(first, int(last["year"] or day.year))
        end = _parse_day(last, start.year)
    elif relative := re.search(r"下周|本周|上周|下个?月|本月|这个月|上个?月|今年|去年|明年", text):
        word = relative[0]
        if word.endswith("周"):
            start = day - timedelta(days=day.weekday()) + timedelta(weeks={"下周": 1, "本周": 0, "上周": -1}[word])
            end = start + timedelta(days=6)
        elif word.endswith("月"):
            offset = {"下个月": 1, "下月": 1, "本月": 0, "这个月": 0, "上个月": -1, "上月": -1}[word]
            year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
            next_year, next_month = divmod(year * 12 + month + 1, 12)
            start, end = date(year, month + 1, 1), date(next_year, next_month + 1, 1) - timedelta(days=1)
        else:
            year = day.year + {"去年": -1, "今年": 0, "明年": 1}[word]
            start, end = date(year, 1, 1), date(year, 12, 31)
    elif year_mark := re.search(r"(?<!\d)(20\d{2})\s*年(?!\s*\d{1,2}\s*月)", text):
        year = int(year_mark[1])
        start, end = date(year, 1, 1), date(year, 12, 31)
    else:
        return None
    if start > end:
        raise ValueError("请核对所问业务区间的开始和结束日期。")
    return {"axis": axis, "start": start.isoformat(), "end": end.isoformat()}


def _holder(text: str, label: str, previous: dict[str, Any]) -> str | None:
    """保留用户点名的主体，由公告正文核验其正式名称或曾用名。"""
    if re.search(r"(?:第一大|控股)股东|大股东", text):
        return "控股股东"
    known = [name for name in previous.get("aliases", []) if name in text]
    if known:
        return max(known, key=len)
    body = text.replace(label, "") if label else text
    for clause in re.split(r"[，,。？?！!；;]", body):
        clause = re.sub(r"^\s*(?:那(?:么)?\s*)?(?:(?:帮我|再|改|换)(?:看|查)(?:看|查)?|看看|想看|查查)?\s*", "", clause)
        match = _HOLDER.match(clause)
        if match and not _GENERIC_HOLDER.search(match[1]):
            return match[1].strip()
    return None


def _fields(text: str, topics: list[str], holder: str | None, stage: str | None) -> list[str]:
    """选择用户明问的字段，阶段、差额及股本分母按业务口径交付。"""
    fields = []
    if "unlock" in topics:
        if re.search(r"流通盘|占流通股|流通股本比例", text):
            fields.append("float_share_ratio")
        elif re.search(r"占(?:公司)?总股本|占比|比例", text):
            fields.append("total_share_ratio")
        if _OTHERS.search(text) or holder and holder != "控股股东" and re.search(r"哪|多少|几股|剩|限售", text):
            fields.append("holders")
        if not fields and len(topics) == 1:
            if re.search(r"什么时候|哪天|几号|哪日|流通日|日期|有解禁吗|有解禁么|解禁安排", text):
                fields.append("listing_date")
            if re.search(r"实际(?:可以|能|可)?(?:上市)?流通|有多少股(?:已经|实际)(?:上市)?流通", text):
                fields.append("listed_shares")
            elif re.search(r"多少|几股|数量|股数|解禁安排", text):
                fields.append("unlock_shares")
        if re.search(r"股份来源|哪来的股|什么股份", text):
            fields.append("share_origin")
        if re.search(r"几家股东|多少[名家](?:股东)?|几名股东", text):
            fields.append("holder_count")
    if "reduction" in topics:
        amount = re.search(r"卖了多少钱|卖(?:掉|出)了?多少钱|实际.{0,8}(?:金额|多少钱)|成交(?:总)?额|减持金额|套现多少", text)
        remainder = re.search(r"差多少.{0,5}上限|还剩多少|还(?:能|可)卖|未执行|剩下的还会卖", text)
        holding = re.search(r"(?:减持|卖)(?:了)?(?:之后|以后|后).{0,4}(?:持|有|剩)|还(?:持有|持股)|减持后持股", text)
        shares = re.search(r"(?:卖|减持)(?:掉|出)?了?多少(?!钱)|成交股数|实际股数", text)
        if amount:
            fields.append("actual_amount")
        if holding:
            fields.append("holdings_after")
        if remainder and not holding:
            fields.append("remaining_shares")
        by_method = re.search(r"分方式|按(?:什么)?方式|交易方式|减持方式|集中竞价|大宗交易|分开卖", text)
        if by_method:
            fields.append("actual_methods" if re.search(r"实际|卖了|成交", text) or
                          stage in {"completed", "in_progress", "terminated", "expired_pending"} else "plan_methods")
        if re.search(r"什么价格|成交价|最低价|最高价|股卖[的了]?", text):
            fields.extend(("price_min", "price_max"))
        if re.search(r"占总股本|减持比例", text):
            fields.append("plan_ratio" if _PLAN.search(text) and not shares else "actual_ratio")
        if re.search(r"首个交易日|第一个交易日|最早.{0,6}交易日", text):
            fields.extend(("plan_first_trade_day", "plan_window"))
        if shares and not amount and not by_method and (not _PLAN.search(text) or re.search(r"实际|卖了|已经|最终", text)):
            fields.append("actual_shares")
        if not fields and _PLAN.search(text) and len(topics) == 1:
            fields.append("plan")
        if not fields and _STAGE.search(text):
            fields.append("stage")
    return list(dict.fromkeys(fields))


def unlock_request(text: str, symbols: dict[str, str], history: list[dict[str, Any]], now: datetime,
                   *, local_only: bool = False) -> ChatStockUnlockReduction:
    """由宿主生成参数，历史、批次、主体、字段和本地约束各自续接。"""
    codes = set(symbols.values())
    if len(codes) > 1:
        raise ValueError("请指定要查询解禁或减持的一家上市公司。")
    latest = history[-1] if history else {}
    symbol = next(iter(codes), latest.get("symbol"))
    if not symbol:
        raise ValueError("请告诉我想查哪家公司的解禁或减持。")
    if not re.fullmatch(r"\d{6}\.(SH|SZ)", symbol) or not is_a_share(symbol[:6], symbol[-2:].lower()):
        raise UnsupportedStockUnlockReduction("目前支持沪深 A 股上市公司的解禁及股东减持公告。")
    previous = latest if symbol == latest.get("symbol") else {}
    topics = [key for key, pattern in (("unlock", _UNLOCK), ("reduction", _REDUCTION)) if pattern.search(text)]
    topics = topics or previous.get("topics")
    if not topics:
        raise ValueError("请说明要查股份解禁还是股东减持。")
    label = max((key for key in symbols if key in text and not key[0].isdigit()), key=len,
                default=previous.get("label") or symbol)

    today = now.astimezone(BEIJING).date()
    previous_cutoff = previous.get("known_at")
    reference = date.fromisoformat(previous_cutoff[:10]) if previous_cutoff else today
    cutoff_text, span = _split_period(text, topics)
    if previous_cutoff and not _DATE.search(cutoff_text) and not _CURRENT.search(cutoff_text):
        if same := re.search(r"(?:(?:那|这|同|当)[天日]|同一天)\s*(?=全天|收盘|开盘|上午|下午|\d)", cutoff_text):
            cutoff_text = f"{cutoff_text[:same.start()]}{reference.isoformat()} {cutoff_text[same.end():]}"
        elif re.fullmatch(r"\s*(?:那|按|改成|换成|\s)*全天(?:呢|吗|么)?[？?。！!\s]*", cutoff_text):
            cutoff_text = f"{reference.isoformat()} 全天"
    cutoff, first = _dates(cutoff_text, reference, today)
    basis = None
    if "unlock" in topics and re.search(r"流通盘|流通股本", text):
        if re.search(r"按(?:照)?当时|当时的流通", text):
            basis = "known_at"
        elif re.search(r"按(?:照)?现在|现在的流通", text):
            basis = "current"
    active_cutoff = cutoff or (None if _CURRENT.search(text) and not basis else previous_cutoff)
    day = min(today, date.fromisoformat(active_cutoff[:10])) if active_cutoff else today
    window = _window(text, topics, day, span)
    old_window = previous.get("window")
    old_selector = dict(previous.get("selector") or {})
    if len(topics) == 1 and (ref := previous.get("references", {}).get(topics[0])):
        old_selector["event_ref"] = ref
    holder = None if _OTHERS.search(text) else _holder(text, label, previous)
    announced = _CANDIDATE_ANNOUNCEMENT.search(text)
    recency = next((key for key, pattern in _NEW_ROUND.items() if re.search(pattern, text)), None)
    same_holder = holder in {old_selector.get("holder"), *previous.get("aliases", [])}
    switched = bool(first or announced or recency or _RESELECT.search(text) or
                    holder and not same_holder and "reduction" in topics or
                    window and old_window and window["axis"] != "trade_period" and window != old_window)
    selector = {} if switched or len(topics) > 1 and topics != previous.get("topics") else old_selector
    if topics != previous.get("topics") and not previous.get("references", {}).get(topics[0]):
        selector.pop("event_ref", None)
    if _OTHERS.search(text):
        selector.pop("holder", None)
    for key, value in (("holder", holder), ("first_disclosed_on", first),
                       ("announcement_id", announced[1] if announced else None), ("recency", recency),
                       ("float_basis", basis)):
        if value:
            selector[key] = value
    fields = _fields(text, topics, holder, previous.get("stages", {}).get("reduction"))
    if not fields and not switched and topics == previous.get("topics") and (cutoff or local_only or _CURRENT.search(text)):
        fields = previous.get("fields") or []
    arguments: dict[str, Any] = {"symbol": symbol, "topics": topics}
    if active_cutoff:
        arguments["known_at"] = active_cutoff
    if active_window := window or old_window:
        arguments["window"] = active_window
    if selector:
        arguments["selector"] = selector
    if fields:
        arguments["fields"] = fields
    if local_only or previous.get("local_only") and not re.search(r"(?:允许|可以|恢复)(?:再)?联网|联网上网|上网查", text):
        arguments["local_only"] = True
    return ChatStockUnlockReduction(arguments, label)


def unlock_options(raw: dict[str, Any]) -> list[dict[str, str]]:
    """用工具返回的真实批次和正式供选标识生成澄清卡。"""
    options = []
    for row in raw.get("candidates") or []:
        if not (ref := row.get("event_ref")):
            continue
        holder, first = row.get("holder") or "", row.get("first_disclosed_on") or ""
        title = row.get("title") or ""
        evidence = row.get("evidence") or []
        if isinstance(evidence, dict):
            evidence = [evidence]
        number = row.get("announcement_number") or row.get("announcement_no") or next(
            (item.get("announcement_number") or item.get("announcement_no") for item in evidence
             if item.get("announcement_number") or item.get("announcement_no")), "") or next(
            (item for item in row.get("announcement_ids", []) if re.fullmatch(r"20\d{2}-\d{2,4}", item)), "")
        label = " · ".join(dict.fromkeys(value for value in (holder, first, number, title) if value))
        options.append({"label": label or ("解禁批次" if row.get("topic") == "unlock" else "减持批次"),
                        "command": ref, "holder": holder, "date": first, "number": number, "title": title})
    return options


def unlock_choice(selection: dict[str, Any], reply: str, now: datetime) -> ChatStockUnlockReduction | None:
    """从原澄清卡中接受唯一候选并沿用已确认的查询条件。"""
    value = reply.strip().rstrip("。！？!?")
    scope: dict[str, Any] = selection["scope"]
    year = int(scope["known_at"][:4]) if scope.get("known_at") else now.astimezone(BEIJING).year
    try:
        day = _parse_day(stamp, year).isoformat() if (stamp := _DATE.fullmatch(value)) else ""
    except ValueError:
        return None
    choices = [option for option in selection["choices"]
               if value and (value in {option[key] for key in ("label", "command", "number", "title", "holder")}
                             or day and day == option["date"])]
    if len(choices) != 1:
        return None
    selector = {key: item for key, item in (scope.get("selector") or {}).items() if key in {"holder", "float_basis"}}
    selector["event_ref"] = choices[0]["command"]
    arguments = {key: scope[key] for key in ("symbol", "topics", "known_at", "window", "fields", "local_only")
                 if key in scope}
    arguments["selector"] = selector
    return ChatStockUnlockReduction(arguments, scope["label"])


def _official_links(value: Any) -> str:
    """展示已核公告的实际来源、公开日期和可定位的 PDF 页。"""
    links = []
    for evidence in value if isinstance(value, list) else [value]:
        if isinstance(evidence, list):
            if nested := _official_links(evidence):
                links.append(nested)
            continue
        if not isinstance(evidence, dict):
            continue
        url = str(evidence.get("url") or "").split("#", 1)[0]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in _OFFICIAL_HOSTS:
            continue
        page = evidence.get("page")
        marked = isinstance(page, int) and page > 0
        caption = f"公告原文第 {page} 页" if marked else "公告原文"
        if publication := evidence.get("disclosure_date") or evidence.get("published_on"):
            caption += f"（{publication} 披露）"
        links.append(f"[{caption}]({url}{f'#page={page}' if marked else ''})")
    return " · ".join(dict.fromkeys(links))


def _fact_line(key: str, fact: dict[str, Any]) -> list[str]:
    """展示对应字段的正式值及口径，股东明细逐项带原文位置。"""
    value = fact.get("value")
    if value is None:
        return []
    evidence = _official_links(fact.get("evidence"))
    label = _EXTRA_FIELD_NAMES.get(key) or FIELD_NAMES.get(key) or key
    if key == "holders" and isinstance(value, list):
        lines = []
        for holder in value:
            counts = []
            for field, caption in (("listed_shares", "本批可流通"), ("remaining_restricted_shares", "剩余限售")):
                if (shares := holder.get(field)) is not None:
                    counts.append(f"{caption} {_short_value(field, {'value': shares, 'unit': '股'})}")
            link = _official_links(holder.get("evidence")) or evidence
            lines.append(f"- {holder['name']} · " + " · ".join([*counts, *([link] if link else [])]))
        return lines
    if isinstance(value, dict):
        shown = "、".join(f"{method} {_short_value(key, {'value': shares, 'unit': '股'})}" for method, shares in value.items())
    else:
        shown = _short_value(key, fact)
    if key == "remaining_shares" and fact.get("basis") == "disclosed_gap":
        label = "计划上限与已披露成交的差额"
    if key == "remaining_shares" and (through := fact.get("through") or fact.get("as_of") or fact.get("actual_through")):
        label += f"（截至 {through}）"
    if key == "float_share_ratio" and (day := fact.get("basis_date") or fact.get("denominator_date")):
        label += f"（按 {day} 流通 A 股股本）"
        denominator = fact.get("denominator_evidence") or {}
        source = denominator.get("source")
        ref = urlsplit(str(denominator.get("evidence_ref") or ""))
        if source and ref.scheme == "https" and ref.hostname == "data.eastmoney.com":
            evidence = " · ".join(item for item in (evidence, f"[股本分母来源]({ref.geturl()})") if item)
        elif source:
            label += f"（股本来源 {source}）"
    return [f"- {label} **{shown}**" + (f" · {evidence}" if evidence else "")]


def _gap_messages(gaps: Any) -> list[str]:
    """保留证据缺口中可以直接交付的中文说明。"""
    messages = []
    for gap in gaps or []:
        value = (gap.get("message") or gap.get("detail")) if isinstance(gap, dict) else gap
        if isinstance(value, str) and re.search(r"[\u4e00-\u9fff]", value):
            messages.append(value)
    return messages


def unlock_text(request: ChatStockUnlockReduction, raw: dict[str, Any]) -> str:
    """按已核阶段、所问字段及原文页交付事实，证据不足时说明缺口。"""
    label = raw.get("name") or request.label
    known_at = raw.get("known_at") or request.arguments.get("known_at")
    header = f"**{label}（{request.arguments['symbol']}）**"
    if known_at:
        header += f" · 公告公开截止 {known_at.replace('T', ' ').removesuffix('+08:00')}"
    if raw.get("status") == "ambiguous":
        return f"{header}\n\n找到多批正式公告。你想查询哪一批解禁或减持？"
    parts = [header]
    gaps = _gap_messages(raw.get("gaps"))
    fields = request.arguments.get("fields") or []
    selected = {field for key in fields for field in FIELD_GROUPS.get(key, (key,))}
    for row in raw.get("results") or []:
        topic = "股份解禁" if row.get("topic") == "unlock" else "股东减持"
        stage = row.get("stage_label") or STAGE_NAMES.get(row.get("stage"), "公告事实待核")
        summary = [topic, row.get("holder"), stage]
        if first := row.get("first_disclosed_on"):
            summary.append(f"首次披露 {first}")
        if disclosed := row.get("disclosed_on"):
            if disclosed != row.get("first_disclosed_on"):
                summary.append(f"本次所用公告披露于 {disclosed}")
        parts.append(" · ".join(item for item in summary if item))
        facts = row.get("facts") or {}
        visible = set(selected)
        if row.get("stage") == "lockup":
            visible.update(("lock_months", "issued_shares", "share_origin"))
        if "float_share_ratio" in selected and (facts.get("float_share_ratio") or {}).get("value") is None:
            visible.add("total_share_ratio")
            if "total_share_ratio" not in facts:
                gaps.append("流通盘比例待核实适用基准日的流通 A 股股本。")
        if candidates := [
            line for key, fact in facts.items() if isinstance(fact, dict) and (not selected or key in visible)
            for line in _fact_line(key, fact)
        ]:
            parts.append("\n".join(candidates))
        elif evidence := _official_links(row.get("evidence")):
            parts.append(evidence)
        segments = row.get("segments") or []
        if segments and row.get("stage") != "completed" and (not selected or "actual_shares" in selected):
            lines = []
            for segment in segments:
                start, end = segment.get("start"), segment.get("end")
                shares = segment.get("shares")
                if start and end and shares is not None:
                    period = start if start == end else f"{start} 至 {end}"
                    value = _short_value("actual_shares", {"value": shares, "unit": "股"})
                    evidence = _official_links(segment.get("evidence"))
                    lines.append(f"- {period} 已披露成交 {value}" + (f" · {evidence}" if evidence else ""))
            if lines:
                parts.append("\n".join(lines))
        gaps.extend(_gap_messages(row.get("gaps")))
    if relation := raw.get("relationship"):
        body = " · ".join(item for item in (relation.get("holder"), relation.get("share_origin")) if item)
        evidence = _official_links(relation.get("evidence"))
        parts.append(f"两批公告确认同一股东和股份来源。{body}" + (f" · {evidence}" if evidence else ""))
    if not raw.get("results"):
        parts.append("所查范围内未发现匹配事项。" if raw.get("status") == "no_event" else "目前可核的资料不足以确认这项事实。")
        if known_at and (scope := _coverage_text(raw.get("coverage"), date.fromisoformat(known_at[:10]))):
            parts.append(f"已核目录区间 {scope}。")
    if not raw.get("results") and (notices := raw.get("notices")):
        rows = []
        for notice in notices[:4]:
            if title := notice.get("title"):
                link = _official_links(notice)
                rows.append(" · ".join(value for value in (notice.get("disclosure_date"), title, link) if value))
        if rows:
            parts.append("以下公告已核到目录记录，待核正文。\n" + "\n".join(f"- {row}" for row in rows))
    if not raw.get("results") and (leads := raw.get("leads")):
        rows = []
        for lead in leads[:4]:
            if (url := urlsplit(str(lead.get("url") or ""))).scheme == "https" and url.hostname == "data.eastmoney.com":
                subject = re.sub(r"[\[\]()<>\x00-\x1f]+", "", lead["name"])
                rows.append(f"- {lead['date']} · {subject} · [东方财富线索]({url.geturl()})")
        if rows:
            parts.append("第三方线索待正式公告核对。\n" + "\n".join(rows))
    if gaps:
        parts.append("\n".join(f"- {gap}" for gap in dict.fromkeys(gaps)))
    return "\n\n".join(parts)
