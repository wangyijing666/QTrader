"""将普通聊天的回购和分红问题绑定到公告事项并据实答复。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re
from typing import Any
from urllib.parse import urlsplit

from client.services.company_event_contract import EVENT_FIELD_NAMES, STAGE_NAMES
from client.services.market_quote_time import BEIJING

_DATE = re.compile(r"(?<!\d)(?:(?P<year>20\d{2})\s*[-年]\s*)?(?P<month>\d{1,2})\s*[-月]\s*(?P<day>\d{1,2})\s*日?(?!\d)")
_CLOCK = re.compile(r"^\s*(?:当[日天]\s*)?(?P<part>上午|下午|晚上)?\s*(?P<hour>[01]?\d|2[0-3])"
                    r"\s*(?:[：:]\s*(?P<minutes>[0-5]\d)|(?:点|时)(?:\s*(?P<minute>[0-5]?\d)\s*分?)?)(?!\d)")
_FIRST = re.compile(r"^\s*(?:(?:首次|首度|最早|首批)\s*)?(?:披露|发布|公布)\s*(?:的?\s*(?:那|这|一|第)\s*(?:一)?轮|的?\s*(?:那|这)次|的?\s*回购)")
_CUTOFF = re.compile(r"(?:截至|截止(?:到)?|回到|按(?:照)?|以|改成|改到|换成|换到|站在)\s*$")
_CURRENT = re.compile(r"现在|目前|今天|今日|最新|(?:最近|刚发)的?公告|最近一轮")
_NEW_ROUND = {"latest_round": r"(?:最近|新|最新)(?:的)?一轮|最近(?:的)?一次|最新批次",
              "latest_disclosure": r"(?:最新|最近)(?:的)?(?:公告|披露)|刚发(?:的)?公告",
              "active": r"(?:正在|当前在)(?:执行|实施|进行)(?:的)?(?:回购|分红|派息)"}
_PERSONAL_CREDIT = re.compile(r"到账|入账|(?:(?:我(?:的)?|本人).{0,25}(?:到了|收到了|发到|进账))")
_STATUS = re.compile(r"开始[了买]?[吗没]|买完|做完|完成|结束|终止|取消|进展|进度|哪一步|什么阶段|实施了吗")
_DATE_ONLY = re.compile(r"^\s*(?:那[么，,]?\s*)?(?:(?:截至|截止到?|回到|按照?|以|换成|换到|改成|改到)\s*)?"
                        r"(?:[0-9年月日时分点：:+ T-]+|现在|目前|今天|今日|昨天|前天)"
                        r"(?:全天|当[时日天]|能看到的公告|的公告)?(?:[看查]?[看下]?)?[呢吗么？?。！!，,\s]*$")
_CANDIDATE_ANNOUNCEMENT = re.compile(r"(?:公告(?:编号|号|ID)?|编号)\s*[：:#]?\s*(\d{10}|(?:临[-\s]*)?20\d{2}-\d{2,4})", re.I)
_OFFICIAL_SOURCES = {"static.cninfo.com.cn", "disc.static.szse.cn", "www.szse.cn", "www.sse.com.cn",
                     "static.sse.com.cn", "file.finance.sina.com.cn"}


class UnsupportedCompanyEvent(ValueError):
    """首版工具无权处理的市场或事项。"""


@dataclass(frozen=True)
class ChatCompanyEvent:
    """一次事项查询以及普通聊天需要继承的展示范围。"""

    arguments: dict[str, Any]
    label: str
    as_of: date
    stage_only: bool = False
    personal_credit: bool = False

    def binding(self, raw: dict[str, Any]) -> dict[str, Any]:
        """只把用户选择和工具确认的批次保存到已有会话引用。"""
        scope = {**self.arguments}
        if ref := raw.get("event_ref"):
            selector = {"event_ref": ref}
            if self.arguments["event_type"] == "buyback" and raw.get("first_disclosed_date"):
                selector["first_disclosed_on"] = raw["first_disclosed_date"]
            if raw.get("period"):
                selector["period"] = raw["period"]
            scope["selector"] = selector
        return {**scope, "label": self.label, "stage_only": self.stage_only,
                "personal_credit": self.personal_credit}


def _parse_day(stamp: re.Match[str], year: int) -> date:
    """解析用户提供的年月日，省略年份时取上一问或本地年份。"""
    try:
        return date(int(stamp["year"] or year), int(stamp["month"]), int(stamp["day"]))
    except ValueError as exc:
        raise ValueError("请核对所问的年月日。") from exc


def _dates(text: str, reference: date, current: date) -> tuple[str | None, str | None]:
    """分别读取回看截止和回购方案首次披露日。"""
    stamps = list(_DATE.finditer(text))
    first, visible = None, []
    for match in stamps:
        if _FIRST.match(text[match.end():]) or re.search(r"(?:首次|首度)披露(?:日|日期)?(?:为|是|[：:])?\s*$", text[:match.start()]):
            first = _parse_day(match, reference.year).isoformat()
        else:
            visible.append(match)
    anchored = [match for match in visible if _CUTOFF.search(text[:match.start()])]
    if len(anchored or visible) > 1:
        raise ValueError("请为这项查询指定一个公告公开截止时间。")
    if not visible:
        relative = re.search(r"前天|昨天|昨日", text)
        if relative:
            return (current - timedelta(days=2 if relative[0] == "前天" else 1)).isoformat(), first
        if "前一天" in text:
            return (reference - timedelta(days=1)).isoformat(), first
        return None, first
    selected = (anchored or visible)[0]
    day = _parse_day(selected, reference.year)
    if re.search(r"同日(?:首次)?(?:披露|发布|公布)(?:的)?(?:那|这|一)(?:一)?轮", text):
        first = day.isoformat()
    after = text[selected.end():]
    if clock := _CLOCK.match(after):
        hour, minute = int(clock["hour"]), int(clock["minutes"] or clock["minute"] or 0)
        if clock["part"] in {"下午", "晚上"} and hour < 12:
            hour += 12
        moment = datetime.combine(day, time(hour, minute), BEIJING)
        if re.match(r"^\s*(?:以前|之前|前)", after[clock.end():]):
            moment -= timedelta(microseconds=1)
        return moment.isoformat(), first
    if market_time := re.match(r"^\s*(?P<when>收盘|开盘)(?P<before>之前|以前|前|时)?", after):
        hr, minute = (9, 30) if market_time["when"] == "开盘" else (15, 0)
        moment = datetime.combine(day, time(hr, minute), BEIJING)
        if market_time["before"] in {"之前", "以前", "前"}:
            moment -= timedelta(microseconds=1)
        return moment.isoformat(), first
    if re.match(r"^\s*(?:盘中|盘前|盘后)", after):
        raise ValueError("请补充要回看的盘中具体时刻，例如 15 点。")
    return day.isoformat(), first


def _period(text: str, year: int) -> str | None:
    """从提问中读取明确的年度、中期或特别现金分配批次。"""
    if compact := re.search(r"(?<!\d)(20\d{2})\s*(H1|FY|SPECIAL)\b", text, re.I):
        return "".join(compact.groups()).upper()
    token = re.search(r"(?:(20\d{2})\s*年?\s*|(今年|去年|上年度)\s*)?"
                      r"(中期|半年|上半年|半年度|年度|年报|年末|年终|特别)", text)
    if not token:
        return None
    target_year = int(token[1]) if token[1] else year - (token[2] in {"去年", "上年度"})
    suffix = "SPECIAL" if token[3] == "特别" else "H1" if token[3] in {"中期", "半年", "上半年", "半年度"} else "FY"
    return f"{target_year}{suffix}"


def _field_names(text: str, event_type: str) -> list[str]:
    """只根据本轮原话选择事实字段和必要口径。"""
    names = []
    if event_type == "buyback":
        if re.search(r"(?:计划|准备|拟|打算|预算).{0,12}(?:钱|金额|资金)|回购(?:预算|计划资金|金额区间)|公告方案", text):
            names.extend(("planned_amount_min", "planned_amount_max", "price_cap", "purpose"))
            if re.search(r"开始[了买]?[吗没]|买了没|有没有买|买了吗", text):
                names.append("paid_amount")
        if re.search(r"价.{0,4}上限|最高(?:回购)?限价|回购限价", text):
            names.append("price_cap")
        if re.search(r"期限|截止回购|回购(?:到|截至|几个月|多久)", text):
            names.append("buyback_deadline")
        if re.search(r"用途|拿来干[嘛吗]|怎么处理|如何处理", text):
            names.extend(("purpose", "disposal_status"))
        if re.search(r"买了多少(?!钱)|买[回来进了到的过购]{0,3}多少股|股数|几股", text):
            names.extend(("purchased_shares", "share_ratio_pct", "paid_amount", "transaction_fee_basis", "progress_through"))
        if re.search(r"金额|实际.{0,8}(?:花|用|支付)|花了多少|花了多少钱|支付|交易费用", text) and not (
            re.search(r"(?:计划|准备|拟|打算|预算).{0,12}(?:钱|金额|资金)|回购(?:预算|计划资金|金额区间)", text)
            and not re.search(r"实际|已经花|付了|花了", text)
        ):
            names.extend(("paid_amount", "transaction_fee_basis", "progress_through"))
        if re.search(r"占(?:总)?股本|回购比例", text):
            names.append("share_ratio_pct")
        if re.search(r"成交(?:价|价格)|(?:最低|最高)回购价|(?:多少钱|什么价格)买", text):
            names.extend(("price_min", "price_max"))
        if re.search(r"注销|股份处理", text):
            names.extend(("disposal_status", "purchased_shares"))
    else:
        if re.search(r"每\s*(?:10|十)\s*股", text):
            names.extend(("dividend_per_10_shares", "dividend_tax_basis"))
        if re.search(r"每\s*(?:1\s*)?股|一股", text):
            names.extend(("dividend_per_share", "dividend_tax_basis"))
        if re.search(r"(?:能)?分多少|派多少|分红比例", text) and not names:
            names.extend(("dividend_per_10_shares", "dividend_tax_basis"))
        if "登记" in text:
            names.append("record_date")
        if re.search(r"除权|除息", text):
            names.append("ex_date")
        if _PERSONAL_CREDIT.search(text) or re.search(r"哪天发|几号发|何时发|什么时候发|哪(?:一)?天派|派息日|发放日|(?:什么时间|哪天|几号)到账|(?:分红|红利).{0,8}发了[吗没]|发了[吗没]|派发[了没]", text):
            names.append("payable_date")
        if re.search(r"分红总额|一共分|合计分|总共分|分红总金额", text):
            names.append("dividend_total")
        if re.search(r"参与(?:分派|派息|分红)|分派基数|派息股数", text):
            names.append("eligible_shares")
    return list(dict.fromkeys(names))


def _activity_month(text: str, day: date, previous: str | None) -> str | None:
    """保留用户单列的回购月份，累计查询清除该范围。"""
    if re.search(r"累计|整轮合计|全程合计|总共|一共", text):
        return None
    month = re.search(r"(?<!\d)(?:(20\d{2})\s*年\s*)?(\d{1,2})\s*月(?:份)?"
                      r"(?=\s*(?:单月|当月|那个月|(?:的)?(?:回购|买了|花了|支付)))", text)
    if month:
        year, number = int(month[1] or day.year), int(month[2])
        if not 1 <= number <= 12:
            raise ValueError("请核对要单列统计的回购月份。")
        return f"{year}-{number:02d}"
    if re.search(r"上个月|上一月", text):
        return (day.replace(day=1) - timedelta(days=1)).isoformat()[:7]
    if re.search(r"本月|这个月", text):
        return day.isoformat()[:7]
    if re.search(r"单月|当月", text):
        return previous or day.isoformat()[:7]
    return previous


def event_request(text: str, symbols: dict[str, str], history: list[dict[str, Any]],
                  now: datetime, *, local_only: bool = False) -> ChatCompanyEvent:
    """用证券候选和已确认事项补齐本轮未改动的条件。"""
    if re.search(r"H\s*股|港股|限制性股票回购|股东增减持|(?:高管|股东)(?:的)?减持|送转股", text, re.I):
        raise UnsupportedCompanyEvent("这里可以查沪深 A 股集中竞价回购和现金分红。")
    kinds = [kind for kind, pattern in (("buyback", r"回购"), ("cash_dividend", r"现金分红|分红|派息|派现|分配方案"))
             if re.search(pattern, text)]
    if len(kinds) > 1:
        raise ValueError("请分别确认要查的回购和现金分红事项。")
    codes = set(symbols.values())
    if len(codes) > 1:
        raise ValueError("请为这项查询指定一家上市公司。")
    symbol = next(iter(codes), None)
    event_type = kinds[0] if kinds else None
    eligible = [row for row in history if (not symbol or row["symbol"] == symbol)
                and (not event_type or row["event_type"] == event_type)]
    previous = eligible[-1] if eligible else {}
    symbol = symbol or previous.get("symbol")
    event_type = event_type or previous.get("event_type")
    if not symbol or not event_type:
        raise ValueError("请告诉我公司名称或股票代码，以及想查回购还是现金分红。")
    if not re.fullmatch(r"\d{6}\.(SH|SZ)", symbol):
        raise UnsupportedCompanyEvent("这里可以查沪深上市公司的 A 股回购和现金分红。")

    current_day = now.astimezone(BEIJING).date()
    past_cutoff = previous.get("known_at")
    reference_day = date.fromisoformat(past_cutoff[:10]) if past_cutoff else current_day
    cutoff, first = _dates(text, reference_day, current_day)
    new_selector: dict[str, str] = {}
    if first and event_type == "buyback":
        new_selector["first_disclosed_on"] = first
    if match := _CANDIDATE_ANNOUNCEMENT.search(text):
        new_selector["announcement_id"] = match[1]
    if event_type == "cash_dividend":
        year = date.fromisoformat(cutoff[:10]).year if cutoff else (
            current_day.year if _CURRENT.search(text) else reference_day.year
        )
        if period := _period(text, year):
            if period != (previous.get("selector") or {}).get("period"):
                new_selector["period"] = period
    if recency := next((name for name, pattern in _NEW_ROUND.items() if re.search(pattern, text)), None):
        new_selector["recency"] = recency
    selector = new_selector or previous.get("selector") or {}
    if not cutoff and not (_CURRENT.search(text) or new_selector):
        cutoff = past_cutoff

    fields = _field_names(text, event_type)
    stage_only = not fields and bool(_STATUS.search(text))
    personal_credit = event_type == "cash_dividend" and bool(_PERSONAL_CREDIT.search(text))
    if not (fields or stage_only or personal_credit) and previous and (
        _DATE_ONLY.fullmatch(text) or re.search(r"(?:上个月|上一月|本月|这个月)(?:呢|的呢)", text)
    ):
        fields = previous.get("fields") or []
        stage_only = previous.get("stage_only", False)
        personal_credit = previous.get("personal_credit", False)

    found_names = [name for name, code in symbols.items() if code == symbol and name in text
                   and not re.match(r"\d", name)]
    label = max(found_names, key=len, default=previous.get("label") or symbol)
    arguments: dict[str, Any] = {"symbol": symbol, "event_type": event_type}
    if selector:
        arguments["selector"] = selector
    if cutoff:
        arguments["known_at"] = cutoff
    if fields:
        arguments["fields"] = fields
    as_of = min(date.fromisoformat(cutoff[:10]), current_day) if cutoff else current_day
    if event_type == "buyback":
        previous_month = None if new_selector else previous.get("activity_month")
        if month := _activity_month(text, as_of, previous_month):
            arguments["activity_month"] = month
    if local_only or (previous.get("local_only") and not re.search(r"允许联网|可以联网|联网查", text)):
        arguments["local_only"] = True
    return ChatCompanyEvent(arguments, label, as_of, stage_only, personal_credit)


def event_options(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """从实际查到的事项批次生成可点选的公开标识。"""
    options = []
    for event in raw.get("candidates") or []:
        if reference := event.get("event_ref"):
            anchor = event.get("first_disclosed_date")
            title = event.get("title") or "上市公司事项"
            label = " · ".join(str(value) for value in (anchor, event.get("period"), title) if value)
            options.append({"label": label, "command": reference, "title": title,
                            "first_disclosed_date": anchor, "period": event.get("period")})
    return options


def event_choice(selection: dict[str, Any], reply: str, now: datetime) -> ChatCompanyEvent | None:
    """只接受会话签发的候选，保留原问题未改动的查询条件。"""
    text = reply.strip().rstrip("。！？!?")
    day = now.astimezone(BEIJING).date()
    stamp = _DATE.fullmatch(text)
    try:
        typed_date = _parse_day(stamp, day.year).isoformat() if stamp else None
    except ValueError:
        typed_date = None
    candidates = [option for option in selection["choices"]
                  if text in {option["command"], option["label"], option["title"], option.get("period")}
                  or (typed_date and typed_date == option.get("first_disclosed_date"))]
    if len(candidates) != 1:
        return None
    chosen = candidates[0]
    scope = selection["scope"]
    arguments = {name: scope[name] for name in ("symbol", "event_type", "known_at", "fields", "activity_month", "local_only")
                 if name in scope}
    selector = {"event_ref": chosen["command"]}
    if arguments["event_type"] == "buyback" and chosen.get("first_disclosed_date"):
        selector["first_disclosed_on"] = chosen["first_disclosed_date"]
    if chosen.get("period"):
        selector["period"] = chosen["period"]
    arguments["selector"] = selector
    if cutoff := arguments.get("known_at"):
        day = min(day, date.fromisoformat(cutoff[:10]))
    return ChatCompanyEvent(arguments, scope["label"], day, scope["stage_only"], scope["personal_credit"])


def _evidence_links(value: Any) -> str:
    """附正式原文链接、页码及该版本的公开日。"""
    links = []
    for evidence in value if isinstance(value, list) else [value]:
        if not isinstance(evidence, dict):
            continue
        url = str(evidence.get("url") or "").split("#", 1)[0]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in _OFFICIAL_SOURCES:
            continue
        page = evidence.get("page")
        publication = evidence.get("disclosure_date")
        caption = f"公告原文第 {page} 页" if isinstance(page, int) and page > 0 else "公告原文"
        if publication:
            caption += f"（{publication} 披露）"
        suffix = f"#page={page}" if isinstance(page, int) and page > 0 else ""
        links.append(f"[{caption}]({url}{suffix})")
    return " · ".join(dict.fromkeys(links))


def _short_value(key: str, fact: dict[str, Any]) -> str:
    """保留原始数值精度并按常用形式呈现日期和单位。"""
    value = str(fact["value"])
    unit = fact.get("unit") or ""
    if key in {"planned_amount_min", "planned_amount_max"} and fact.get("raw_unit") in {"亿元", "万元"}:
        value, unit = fact.get("raw_value") or value, fact["raw_unit"]
    if unit in {"日期", "说明"}:
        unit = ""
    if re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        value = f"{Decimal(value):,f}"
    if unit == "%":
        return f"{value}{unit}"
    return f"{value} {unit}".strip()


def _coverage_text(coverage: Any, cutoff: date) -> str:
    """在缺证时说明目录实际查询的窗口。"""
    windows = []
    for row in coverage if isinstance(coverage, list) else [coverage]:
        if not isinstance(row, dict):
            continue
        start = row.get("start_date") or row.get("start") or row.get("from")
        end = row.get("end_date") or row.get("end") or row.get("to") or row.get("through")
        if start and end:
            through = str(row.get("through") or end)[:10]
            end = min(end, through, cutoff.isoformat())
            if start <= end:
                windows.append(f"{start} 至 {end}")
    return "、".join(dict.fromkeys(windows))


def _fact_text(name: str, key: str, fact: dict[str, Any], *, upcoming: bool = False) -> str:
    """按字段交付数值、业务日期和该版公告。"""
    details = []
    if effective := fact.get("effective_on"):
        details.append(f"{'计划于 ' if upcoming else ''}{effective} 生效")
    if as_of := fact.get("as_of"):
        details.append(f"统计截至 {as_of}")
    note = f"（{'，'.join(details)}）" if details else ""
    source = _evidence_links(fact.get("evidence"))
    return f"- {name} {_short_value(key, fact)}{note}" + (f"。{source}" if source else "")


def event_text(request: ChatCompanyEvent, raw: dict[str, Any]) -> str:
    """按可见证据交付阶段、所问字段以及尚未确认的部分。"""
    kind = "回购" if request.arguments["event_type"] == "buyback" else "现金分红"
    selector = request.arguments.get("selector") or {}
    period = raw.get("period") or selector.get("period")
    if period and re.fullmatch(r"\d{4}(H1|FY|SPECIAL)", period):
        label = {"H1": "中期", "FY": "年度", "SPECIAL": "特别"}[period[4:]]
        kind = f"{period[:4]} 年{label}{kind}"
    name = f"{request.label}（{request.arguments['symbol']}）" if request.label != request.arguments["symbol"] else request.label
    title = f"**{name} A 股{kind}**"
    parts = [title]
    if cutoff := request.arguments.get("known_at"):
        display = datetime.fromisoformat(cutoff).strftime("%Y-%m-%d %H:%M:%S").removesuffix(":00") if "T" in cutoff else cutoff
        parts.append(f"公开资料截止 {display}（北京时间）。")
    month = raw.get("activity_month") or request.arguments.get("activity_month")
    if month:
        parts.append(f"单月统计范围为 {month} 当月。")
    if raw.get("status") == "ambiguous":
        parts.append("有多批事项符合条件，可以按以下公告确认所问批次。")
        for item in raw.get("candidates") or []:
            first = item.get("first_disclosed_date") or item.get("latest_disclosed_date")
            details = "，".join(str(v) for v in (item.get("period"), f"{first} 披露" if first else None) if v)
            parts.append(f"- {item.get('title') or kind}" + (f"（{details}）" if details else ""))
        parts.append("请告诉我所指批次的披露日期、分红期间或公告编号。")
        return "\n\n".join(parts)
    if stage := raw.get("stage_label"):
        day = raw.get("stage_date")
        origin = _evidence_links(raw.get("stage_evidence"))
        parts.append(" ".join(filter(None, (f"**{stage}**" + (f"（事项日期 {day}）" if day else ""), origin))))
    if stage_conflicts := raw.get("stage_conflicts"):
        rows = []
        for item in stage_conflicts:
            label = STAGE_NAMES.get(item.get("value"), "待核验的阶段")
            if item.get("stage_date"):
                label += f"（事项日期 {item['stage_date']}）"
            source = _evidence_links(item.get("evidence"))
            rows.append(" ".join(filter(None, (label, source))))
        parts.append("同日公告对阶段的描述存在冲突。 " + "；".join(rows))
    facts = raw.get("facts") or {}
    wanted = request.arguments.get("fields")
    if request.stage_only:
        wanted = ["progress_through"] if raw.get("stage") == "in_progress" else []
    conflicts = raw.get("conflicts") or {}
    upcoming = raw.get("upcoming_facts") or {}
    month_fields = {"purchased_shares": "当月回购股数", "paid_amount": "当月支付金额",
                    "share_ratio_pct": "当月回购占总股本比例"}
    rows = []
    for key in wanted if wanted is not None else facts | conflicts | upcoming:
        if key not in EVENT_FIELD_NAMES:
            continue
        name = month_fields.get(key, EVENT_FIELD_NAMES[key]) if month else EVENT_FIELD_NAMES[key]
        if (fact := facts.get(key)) and fact.get("value") is not None:
            rows.append(_fact_text(name, key, fact))
        if versions := conflicts.get(key):
            proof = _evidence_links([fact.get("evidence") for fact in versions])
            rows.append(f"- {name}的同日公告存在冲突。" + (f" {proof}" if proof else ""))
        rows.extend(_fact_text(name, key, fact, upcoming=True) for fact in upcoming.get(key, []))
    if rows:
        parts.append("\n".join(rows))
    if raw.get("status") == "unavailable":
        if scope := _coverage_text(raw.get("coverage"), request.as_of):
            parts.append(f"目录查询区间 {scope}。")
    gaps = [gap for gap in raw.get("gaps") or [] if isinstance(gap, str)]
    if gaps:
        parts.append(" ".join(gaps))
    if request.personal_credit:
        pay_day = (facts.get("payable_date") or {}).get("value")
        if pay_day and str(pay_day) < request.as_of.isoformat():
            parts.append("公告安排的派息日已过。个人实际入账需核对券商资金流水。")
        else:
            parts.append("个人实际入账需核对券商资金流水。")
    return "\n\n".join(parts)
