"""将普通聊天的 ETF 问法转换为正式披露查询，并按实际回执答复。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from client.services.data_source import normalize_stock_code
from client.services.etf_disclosure_sources import find_etf_products
from client.services.market_quote_time import BEIJING
from client.services.stock_mention import symbol_key

TOOL = "query_etf_holdings_comparison"
_FUND_CODE = re.compile(r"(?<![A-Z0-9.])(?:5\d|1[56])\d{4}(?:\.(?:SH|SZ))?(?![A-Z0-9.元块])", re.I)
_TOPIC = re.compile(r"ETF|科创\s*50|双创\s*AI|科创创业人工智能|场内(?:指数)?基金|联接基金", re.I)
_SHARED_TOPIC = re.compile(r"科创\s*50|双创\s*AI|科创创业人工智能|(?<=两只)[\u4e00-\u9fffA-Z0-9 ]{2,22}ETF", re.I)
_PAIR = re.compile(r"两只|两支|两笔|各自|分别|合在一起|重合|重复|重叠|共同持仓")
_COMPARE = re.compile(r"对比|比较|(?:有|啥|什么)?区别|差[异别]|怎么比|一样吗|相同吗")
_OVERLAP = re.compile(r"重合|重复|重叠|共同(?:持仓|持有|重仓|配置|股票|权重)|都持有")
_QUERY_PREFIX = re.compile(r"^(?:(?:麻烦你?|请|帮我|看看|看一下|查(?:一下|一查)?|给我|比较|对比|只给|只看|"
                           r"只查|已经买了|我(?:已经)?买了|我持有|手里有|再买|把|那就|那)\s*)+")
_QUERY_SUFFIX = re.compile(r"\s*(?:里面|都买了什么|买了(?:啥|什么|哪些)|投了(?:啥|什么|哪些)|有哪些|"
                           r"有什么|有啥|会不会|会否|怎么|相比|区别|重合吗|重复吗|"
                           r"的?(?:重仓股|持仓|行业配置|基金规模|托管费|管理费|费率)|跟踪哪个|跟的什么)")
_DATED = re.compile(
    r"(?<!\d)(?:(?P<year>20\d{2})\s*[-年/]\s*)?"
    r"(?P<month>\d{1,2})\s*[-月/]\s*(?P<day>\d{1,2})\s*日?(?!\d)"
)
_DAY_ONLY = re.compile(r"(?:截至|回到|按(?:照)?|以|换成|改成)\s*(?:(?P<day>\d{1,2})\s*[日号]|(?P<same>那天|同日|当天))")
_CLOCK = re.compile(
    r"^\s*(?:当[日天]\s*)?(?P<part>上午|下午|晚上)?\s*(?P<hour>[01]?\d|2[0-3])"
    r"\s*(?:[：:]\s*(?P<minutes>[0-5]\d)|(?:点|时)(?:\s*(?P<minute>[0-5]?\d)\s*分?)?)(?!\d)"
)
_REPORT = re.compile(
    r"(?:(?P<year>20\d{2})\s*年?\s*)?(?P<label>第?\s*[一二三四1234]\s*季度(?:报告)?|"
    r"[一二三四1234]季报|中期报告|半年度报告|半年报|中报|上半年|年度报告|年报)"
)
_AMOUNT = re.compile(
    r"(?P<arabic>-?\d[\d,]*(?:\.\d+)?)\s*(?:(?P<unit>万|亿)(?:元|块钱?)?|元|块钱?)"
    r"|(?P<chinese>-?[零〇一二两三四五六七八九十百千万亿]+)(?:元|块钱?)"
    r"|(?P<rounded>-?[零〇一二两三四五六七八九十百千][零〇一二两三四五六七八九十百千万亿]*[万亿]"
    r"[零〇一二两三四五六七八九十百千]*)"
)
_NUMBERS = dict(zip("零一二三四五六七八九两〇", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 2, 0], strict=True))
_UNITS = {"十": 10, "百": 100, "千": 1_000, "万": 10_000, "亿": 100_000_000}
_REPORT_NAMES = {"quarter": "季度报告", "semiannual": "中期报告", "annual": "年度报告"}
_SCOPE_NAMES = {"all": "全基金股票前十大", "index": "指数投资前十大", "active": "积极投资前五大"}
_DEFAULT_PAIR = ["product", "holdings", "scale", "fees", "overlap"]


@dataclass(frozen=True)
class EtfChatRequest:
    """宿主验证后的查询条件及按原话排列的产品候选。"""

    filters: dict[str, Any]
    slots: list[list[dict[str, str]]]
    investments: list[str]
    holdings_view: str = ""
    requested_end: str | None = None

    @property
    def arguments(self) -> dict[str, Any]:
        """仅将已经唯一选定的场内代码与可信参数传给 Action。"""
        if self.choices:
            raise ValueError("请先确认所问的场内 ETF。")
        symbols = [slot[0]["command"] for slot in self.slots]
        return {"symbols": symbols, **self.filters,
                **({"amounts": dict(zip(symbols, self.investments, strict=True))} if self.investments else {})}

    @property
    def choices(self) -> list[dict[str, str]]:
        """给出第一个尚未确认的场内产品选项。"""
        return next((slot for slot in self.slots if len(slot) > 1), [])

    def selection(self) -> dict[str, Any]:
        """保存本次澄清的条件与候选，点击后沿用原问题。"""
        return {"filters": self.filters, "slots": self.slots, "choices": self.choices,
                "investments": self.investments, "holdings_view": self.holdings_view,
                "requested_end": self.requested_end}

    def binding(self, raw: dict[str, Any]) -> dict[str, Any]:
        """保存真实公开截止与报告身份，金额追问才会冻结实际选中的报告。"""
        scope = {key: value for key, value in self.arguments.items()
                 if key not in {"report_end", "report_refs", "amounts"}}
        if self.requested_end:
            scope["report_end"] = self.requested_end
        if raw.get("known_at") and "known_at" not in scope:
            scope["known_at"] = raw["known_at"]
        results = raw.get("results") or []
        if labels := {item["symbol"]: [item.get("name"), str(item.get("manager") or "").split("基金")[0]]
                      for item in results if item.get("name") or item.get("manager")}:
            scope["product_labels"] = labels
        seen_ends = {item.get("report_end") for item in results}
        if len(results) == len(scope["symbols"]) and len(seen_ends) == 1 and None not in seen_ends:
            scope["used_report_end"] = next(iter(seen_ends))
            refs = {item["symbol"]: item["report_ref"] for item in results if item.get("report_ref")}
            if len(refs) == len(results):
                scope["used_report_refs"] = refs
        if self.holdings_view:
            scope["holdings_view"] = self.holdings_view
        return scope


def _code_slot(code: str) -> list[dict[str, str]]:
    """为已指明的场内交易代码构造一个确定选项。"""
    return [{"command": code, "label": code, "name": code, "manager": ""}]


def _product_slots(text: str, *, local_only: bool, cutoff: datetime | None = None) -> list[list[dict[str, str]]]:
    """以原话顺序拆开用户明确提及的产品。"""
    segments = re.split(r"[，,。？?；;、]|再(?:买|加)|和|与|跟(?!踪)|(?:换|改)成", text)
    theme = _SHARED_TOPIC.search(text)
    slots: list[list[dict[str, str]]] = []
    for segment in segments:
        segment = _QUERY_PREFIX.sub("", segment.strip())
        codes = [normalize_stock_code(match[0]) for match in _FUND_CODE.finditer(symbol_key(segment))]
        if codes:
            slots.extend(_code_slot(code) for code in dict.fromkeys(codes))
            continue
        if not _TOPIC.search(segment):
            if not theme or not re.fullmatch(r"[\u4e00-\u9fff]{2,7}", segment):
                continue
            segment += " " + theme[0]
        if re.search(r"联接基金|ETF\s*联接", segment, re.I):
            raise ValueError("请提供要查的场内 ETF 代码，或确认你指的是哪只场内 ETF。")
        query = _QUERY_SUFFIX.split(segment, maxsplit=1)[0].strip().rstrip("呢吗么呀吧")
        query = re.sub(r"(?:这两只|那两只|两只)\s*", "", query)
        if not query or re.fullmatch(r"ETF|(?:两只|这两只|那两只)\s*ETF", query, flags=re.I):
            continue
        products = find_etf_products(query, source_scope="local" if local_only else "auto", known_at=cutoff)
        choices = {}
        for item in products:
            manager = str(item.get("manager") or "").split("基金")[0]
            code = str(item["symbol"])
            name = str(item["name"])
            label = str(item.get("short_name") or name)
            if manager and manager not in label:
                label = f"{manager} {label}"
            choices[code] = {"label": f"{label}（{code}）", "command": code, "manager": manager, "name": name}
        if choices:
            slots.append(list(choices.values()))
    return slots


def _remove_confirmed(slots: list[list[dict[str, str]]]) -> list[list[dict[str, str]]]:
    """一个 ETF 只占一边，另一边的候选不再包含该代码。"""
    confirmed = [slot[0]["command"] for slot in slots if len(slot) == 1]
    if len(confirmed) != len(set(confirmed)):
        raise ValueError("比较需要两只不同的场内 ETF。")
    return [slot if len(slot) == 1 else [item for item in slot if item["command"] not in confirmed] for slot in slots]


def etf_choice(selection: dict[str, Any], reply: str) -> EtfChatRequest | None:
    """只接受该澄清卡正式列出的代码、发行人或产品全名。"""
    reply_key = symbol_key(reply.strip().strip("。！？.!?"))
    matches = [item for item in selection["choices"] if reply_key in {
        symbol_key(item["label"]), symbol_key(item["name"]), symbol_key(item["manager"]),
        item["command"], item["command"][:6],
    }]
    if len(matches) != 1:
        return None
    slots = list(selection["slots"])
    pending = next(i for i, slot in enumerate(slots) if len(slot) > 1)
    slots[pending] = matches
    return EtfChatRequest(selection["filters"], _remove_confirmed(slots), selection["investments"],
                          selection["holdings_view"], selection["requested_end"])


def _stamp(text: str, previous: dict[str, Any]) -> tuple[str | None, str | None]:
    """在原话中分离公开截止与报告期末，支持从盘中改为全天。"""
    reference = str(previous.get("known_at") or "")
    years = {int(item[:4]) for key in ("known_at", "report_end") if isinstance(item := previous.get(key), str)}
    years.update(int(match["year"]) for match in _DATED.finditer(text) if match["year"])
    if period := _REPORT.search(text):
        if period["year"]:
            years.add(int(period["year"]))
    cutoff: str | None = None
    report_end: str | None = None
    for match in _DATED.finditer(text):
        if not match["year"] and len(years) != 1:
            raise ValueError("请补充这次回看的年份。")
        year = int(match["year"]) if match["year"] else next(iter(years))
        day = date(year, int(match["month"]), int(match["day"]))
        suffix = text[match.end():]
        if re.search(r"(?:报告期末|期末|报告日期)(?:为|是|在)?\s*$", text[:match.start()]) or re.match(
            r"\s*(?:为)?(?:报告期末|期末|的(?:中期|年度|正式)?报告|那期报告)", suffix,
        ):
            if report_end:
                raise ValueError("请指定一个基金报告期末。")
            report_end = day.isoformat()
        elif cutoff:
            raise ValueError("请指定一个公告公开截止时间。")
        else:
            cutoff = _cutoff(day, suffix)
    if not cutoff and (short := _DAY_ONLY.search(text)):
        if not reference:
            raise ValueError("请补充回看的年份和月份。")
        day = date.fromisoformat(reference[:10])
        if short["day"]:
            day = day.replace(day=int(short["day"]))
        cutoff = _cutoff(day, text[short.end():])
    if not cutoff and reference and re.search(r"(?:按|换成|改成|看)\s*全天", text):
        cutoff = reference[:10]
    return cutoff, report_end


def _cutoff(day: date, suffix: str) -> str:
    """保留盘中分钟精度，全天只传日期以便领域工具按日处理。"""
    if iso := re.match(r"^T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})", suffix):
        return datetime.fromisoformat(day.isoformat() + iso[0]).isoformat()
    if clock := _CLOCK.match(suffix):
        hour, minute = int(clock["hour"]), int(clock["minutes"] or clock["minute"] or 0)
        if clock["part"] in {"下午", "晚上"} and hour < 12:
            hour += 12
        moment = datetime.combine(day, time(hour, minute), BEIJING)
        if re.match(r"\s*(?:以前|之前|前)", suffix[clock.end():]):
            moment -= timedelta(microseconds=1)
        return moment.isoformat()
    if boundary := re.match(r"\s*(?:当[天日])?\s*(开盘|收盘)(前|之前|以前|时)?", suffix):
        moment = datetime.combine(day, time(9, 30) if boundary[1] == "开盘" else time(15), BEIJING)
        if boundary[2] in {"前", "之前", "以前"}:
            moment -= timedelta(microseconds=1)
        return moment.isoformat()
    if re.match(r"\s*(?:盘中|盘前|盘后)", suffix):
        raise ValueError("请补充要回看的具体时刻，例如 15 点。")
    return day.isoformat()


def _period(text: str) -> tuple[str | None, str | None]:
    """解析报告类型，只有明确写出年份才固定报告期末。"""
    period = _REPORT.search(text)
    if not period:
        return None, None
    label, year = period["label"].replace(" ", ""), period["year"]
    if label in {"中期报告", "半年度报告", "半年报", "中报", "上半年"}:
        return (f"{year}-06-30" if year else None), "semiannual"
    if label in {"年度报告", "年报"}:
        return (f"{year}-12-31" if year else None), "annual"
    number = label.removeprefix("第")[0]
    quarter = int(number) if number.isdecimal() else _NUMBERS[number]
    return (f"{year}-{('03-31', '06-30', '09-30', '12-31')[quarter - 1]}" if year else None), "quarter"


def _fields(text: str, previous: dict[str, Any], *, pair: bool) -> tuple[list[str], str]:
    """只发用户所问字段，按需区分重仓和报告的积极投资表。"""
    fields: list[str] = []
    active = re.search(r"积极投资|主动投资", text)
    if re.search(r"跟踪|追踪|指数代码|基金经理人|基金管理人|产品(?:信息|资料)", text):
        fields.append("product")
    if re.search(r"持仓|重仓|成分股|前十大|前十|里面|都买了什么|哪些股票", text) or active:
        fields.append("holdings")
    if re.search(r"行业(?:配置|占比|分布)|(?:行业|行业里)(?:权重|比例)", text):
        fields.append("industries")
    if re.search(r"规模|资产净值", text):
        fields.append("scale")
    if re.search(r"费率|管理费|托管费", text):
        fields.append("fees")
    if _OVERLAP.search(text):
        fields.extend(("product", "overlap"))
    if pair and not fields and re.search(r"区别|差异|差别|异同", text):
        return list(_DEFAULT_PAIR), ""
    if not fields:
        return list(previous.get("fields") or (_DEFAULT_PAIR if pair else ["holdings"])), previous.get("holdings_view", "")
    return list(dict.fromkeys(fields)), "active" if active and not re.search(r"指数投资.{0,14}积极投资", text) else ""


def _amount_value(match: re.Match[str]) -> str:
    """将常见人民币数字写法转换为不含千位分隔的十进制元金额。"""
    if match["arabic"]:
        value = Decimal(match["arabic"].replace(",", "")) * _UNITS.get(match["unit"], 1)
    else:
        token = match["chinese"] or match["rounded"]
        total = section = digit = 0
        for char in token.lstrip("-"):
            if char in _NUMBERS:
                digit = _NUMBERS[char]
            elif char in "万亿":
                section = (section + digit or 1) * _UNITS[char]
                if char == "亿":
                    total *= _UNITS[char]
                total += section
                section = digit = 0
            else:
                section += (digit or 1) * _UNITS[char]
                digit = 0
        value = Decimal((total + section + digit) * (-1 if token.startswith("-") else 1))
    if value <= 0:
        raise ValueError("请输入两只 ETF 分别投入的正数金额。")
    return format(value, "f")


def etf_request(text: str, history: list[dict[str, Any]], now: datetime, *, local_only: bool = False) -> EtfChatRequest:
    """只用用户原话和会话确认记录生成单只查询或成对比较。"""
    previous = history[-1] if history else {}
    local_only = local_only or bool(previous.get("local_only") and not re.search(r"可以联网|允许联网|不限本地", text))
    cutoff, date_end = _stamp(text, previous)
    fresh = bool(re.search(r"现在|目前|今天|今日", text))
    if not cutoff and (relative := re.search(r"前天|昨天|昨日", text)):
        cutoff = (now.date() - timedelta(days=2 if relative[0] == "前天" else 1)).isoformat()
    known_at = cutoff or (previous.get("known_at") if not fresh else None)
    lookup_at = None
    if known_at:
        lookup_at = (datetime.combine(date.fromisoformat(known_at), time.max, BEIJING) if len(known_at) == 10
                     else datetime.fromisoformat(known_at))
    old_symbols = previous.get("symbols") or []
    change = re.search(r"(?:换|改)(?:成|为)", text) if len(old_symbols) == 2 else None
    term = text[change.end():] if change else ""
    replacing = bool(change and (_TOPIC.search(term) or _FUND_CODE.search(symbol_key(term))))
    slots = _product_slots(term if replacing else text, local_only=local_only, cutoff=lookup_at)
    named_pair = len(slots) == 2
    if replacing and len(slots) == 1 and change:
        left = text[:change.start()]
        names = previous.get("product_labels") or {}
        replaced = [code for code in old_symbols if code[:6] in left
                    or any(label and symbol_key(label) in symbol_key(left) for label in names.get(code, []))]
        if not replaced and re.search(r"第一只|前面那只|左边那只", left):
            replaced = old_symbols[:1]
        elif not replaced and re.search(r"第二只|后面那只|右边那只", left):
            replaced = old_symbols[1:]
        if len(replaced) != 1:
            raise ValueError("请指出上一次比较里的哪只 ETF 要替换。")
        replacement = slots[0]
        slots = [_code_slot(code) for code in old_symbols]
        slots[old_symbols.index(replaced[0])] = replacement
    elif not slots:
        if not old_symbols or _TOPIC.search(text) and not re.search(r"这[只两]|那[只两]|前面|上次|刚才", text):
            raise ValueError("请提供要查的场内 ETF 代码，或包含发行人的名称。")
        slots = [_code_slot(code) for code in old_symbols]
    elif len(slots) == 1 and (_PAIR.search(text) or _COMPARE.search(text)):
        if len(old_symbols) == 1 and old_symbols[0] != slots[0][0]["command"]:
            slots = [_code_slot(old_symbols[0]), slots[0]]
        elif len(slots[0]) > 1:
            slots = [slots[0], slots[0]]
        else:
            raise ValueError("请补充另一只要比较的场内 ETF。")
    if len(slots) > 2:
        raise ValueError("每项最多比较两只场内 ETF，请明确想比较哪两只。")
    slots = _remove_confirmed(slots)
    if not all(slots):
        raise ValueError("请提供另一只不同 ETF 的交易代码。")
    pair = len(slots) == 2
    end, kind = _period(text)
    selection = previous.get("report_selection", "common") if pair else "common"
    if pair and re.search(r"各自.{0,12}(?:最新|最近)|分别.{0,12}(?:最新|最近)", text):
        selection = "individual_latest"
    elif re.search(r"同一(?:时间|报告期|期末)|同(?:期|期末)|一致(?:的)?报告期", text):
        selection = "common"
    fields, view = _fields(text, previous, pair=pair)
    requested_end = date_end or end or (previous.get("report_end") if not kind else None)
    report_type = kind or (previous.get("report_type") if not date_end else None)
    filters: dict[str, Any] = {"fields": fields, "report_selection": selection}
    if known_at:
        filters["known_at"] = known_at
    if requested_end:
        filters["report_end"] = requested_end
    if report_type:
        filters["report_type"] = report_type
    if local_only:
        filters["local_only"] = True

    investments = [_amount_value(match) for match in _AMOUNT.finditer(text)]
    if investments:
        if pair and len(investments) == 1 and re.search(r"各|每只|每支", text):
            investments *= 2
        explicit_assignment = named_pair and len(_product_slots_from_amounts(text)) == 2 and all(len(slot) == 1 for slot in slots)
        if not pair or len(investments) != 2 or not (explicit_assignment or re.search(r"各|分别|每只|每支|第一只|第二只", text)):
            raise ValueError("请说明两只 ETF 各准备投入多少钱。")
        filters["fields"] = ["product", "overlap"]
        filters["report_selection"] = "common"
        if not cutoff and not fresh and not date_end and not end and not kind and previous.get("used_report_end"):
            same_pair = [slot[0]["command"] for slot in slots if len(slot) == 1] == old_symbols
            if same_pair:
                filters["report_end"] = previous["used_report_end"]
                if refs := previous.get("used_report_refs"):
                    filters["report_refs"] = refs
    return EtfChatRequest(filters, slots, investments, view, requested_end)


def _product_slots_from_amounts(text: str) -> list[str]:
    """找出各自紧随证券名称或代码的金额段，防止随意分配两笔资金。"""
    return [part for part in re.split(r"[，,；;、]", text)
            if _AMOUNT.search(part) and (_TOPIC.search(part) or _FUND_CODE.search(symbol_key(part)))]


def _evidences(value: Any) -> list[dict[str, Any]]:
    """统一接收单份原文和并列原文证据。"""
    return [value] if isinstance(value, dict) else [item for item in value or [] if isinstance(item, dict)]


def _links(values: Any) -> str:
    """按原文页码渲染正式来源，保留真实披露日。"""
    links: list[str] = []
    for evidence in _evidences(values):
        url = str(evidence.get("url") or "").split("#", 1)[0]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            continue
        page = evidence.get("page")
        label = f"原文第 {page} 页" if type(page) is int and page > 0 else "正式原文"
        if disclosed := evidence.get("disclosure_date") or evidence.get("disclosed_on") or evidence.get("date"):
            label += f"（{disclosed} 披露）"
        fragment = f"#page={page}" if type(page) is int and page > 0 else ""
        links.append(f"[{label}]({url}{fragment})")
    return " · ".join(dict.fromkeys(links))


def _number(value: Any, suffix: str = "") -> str:
    """显示实际十进制数值，缺值保留明确的展示标记。"""
    if value is None or value == "":
        return "缺证据"
    return f"{Decimal(str(value)):,.2f}{suffix}"


def _products_text(item: dict[str, Any], fields: list[str], view: str) -> list[str]:
    """从单只 ETF 回执呈现所问字段和其原文范围。"""
    lines = [f"**{item.get('name') or item['symbol']}（{item['symbol']}）**"]
    index = item.get("index") or {}
    if "product" in fields:
        values = []
        if exchange := item.get("exchange") or {"SH": "上交所", "SZ": "深交所"}.get(item["symbol"][-2:]):
            values.append(exchange)
        if item.get("manager"):
            values.append(str(item["manager"]))
        if index.get("name") or index.get("code"):
            values.append("跟踪 " + " ".join(filter(None, (index.get("name"), index.get("code")))))
        source = _links([*_evidences(item.get("product_evidence")), *_evidences(index.get("evidence"))])
        lines.append(" · ".join(filter(None, [*values, source])) or "未核到产品资料。")
    if item.get("report_end"):
        report = _REPORT_NAMES.get(item.get("report_type"), "")
        lines.append(f"报告期末 {item['report_end']}，{report} {_links(item.get('report_evidence'))}".rstrip("， "))
    for key in ("holdings", "active_holdings"):
        holdings = item.get(key) or {}
        show_rows = "holdings" in fields and (view != "active" or key == "active_holdings")
        if not holdings or not (show_rows or (key == "holdings" and "overlap" in fields)):
            continue
        rows = holdings.get("rows") or []
        if show_rows:
            label = holdings.get("scope_label") or _SCOPE_NAMES.get(holdings.get("scope"), "公开股票持仓")
            lines.extend(["", f"披露范围为**{label}**，表内占基金资产净值合计 "
                              f"**{_number(holdings.get('total_weight_pct'), '%')}**。"])
            if rows:
                lines.extend(["", "| 股票 | 证券代码 | 占基金净值 |", "| --- | --- | ---: |",
                              *(f"| {row['name']} | {row['symbol'] or row.get('code') or '缺证据'} | "
                                f"{_number(row.get('weight_pct'), '%')} |" for row in rows), ""])
        if source := _links([*_evidences(holdings.get("evidence")),
                             *(evidence for row in rows for evidence in _evidences(row.get("evidence")))]):
            lines.append(source)
    if view == "active" and not item.get("active_holdings"):
        lines.append("未核到报告中单列的积极投资持仓表。")
    if "industries" in fields:
        for table in item.get("industries") or []:
            scope = {"all": "全基金", "index": "指数投资", "active": "积极投资"}.get(table.get("scope"), "")
            lines.extend(["", f"{scope}{table.get('universe') or ''}行业分布 {_links(table.get('evidence'))}".rstrip(), ""])
            for industry in table.get("rows") or []:
                lines.append(f"- {industry['name']} {_number(industry.get('weight_pct'), '%')} "
                             f"{_links(industry.get('evidence'))}".rstrip())
    if "scale" in fields and (fact := (item.get("scale") or {}).get("net_assets")):
        lines.append(f"期末基金资产净值 **{_number(fact.get('value'), ' 元')}** {_links(fact.get('evidence'))}".rstrip())
    if "fees" in fields:
        fees = item.get("fees") or {}
        for key, title in (("management_fee_pct", "管理费年费率"), ("custody_fee_pct", "托管费年费率")):
            if fee := fees.get(key):
                lines.append(f"{title} **{_number(fee.get('value'), '%')}** {_links(fee.get('evidence'))}".rstrip())
        if effective := fees.get("effective_on"):
            lines.append(f"自 {effective} 生效。")
    return lines


def _comparison_text(request: EtfChatRequest, comparison: dict[str, Any]) -> list[str]:
    """先交付指数关系，再用披露表解释交集和金额适用范围。"""
    lines: list[str] = []
    if comparison.get("same_index") is True:
        lines.append("两只 ETF 跟踪**同一指数**。")
    elif comparison.get("same_index") is False:
        lines.append("两只 ETF 跟踪**不同指数**。")
    common = comparison.get("common") or []
    count = comparison.get("common_count")
    if "overlap" not in request.arguments["fields"] or (count is None and not common):
        return lines
    heading = f"按 **{comparison['report_end']}** 的披露表核对" if comparison.get("report_end") else "按披露表核对"
    lines.append(f"{heading}，共同股票 **{count} 只**。" if count is not None else f"{heading}，已核到以下共同股票。")
    for side in ("left", "right"):
        if scope := comparison.get("scope_" + side):
            caption = f"{comparison.get(side + '_symbol') or ''} 披露范围为**{_SCOPE_NAMES.get(scope, scope)}**"
            if (weight := comparison.get(side + "_weight_pct")) is not None:
                caption += f"，共同股票占其基金资产净值 **{_number(weight, '%')}**"
            lines.append(caption + "。")
    if comparison.get("common_weight_pct") is not None:
        lines.append(f"按所选披露表计算的共同权重为 **{_number(comparison['common_weight_pct'], '%')}**。")
    if common:
        left, right = request.arguments["symbols"]
        with_amount = comparison.get("estimated_total_yuan") is not None
        amount_column = " 估算间接持有 |" if with_amount else ""
        amount_separator = " ---: |" if with_amount else ""
        lines.extend(["", f"| 共同股票 | {left} 权重 | {right} 权重 |{amount_column}",
                      f"| --- | ---: | ---: |{amount_separator}"])
        for row in common:
            amount = f" {_number(row.get('estimated_yuan'), ' 元')} |" if with_amount else ""
            lines.append(f"| {row['name']} | {_number(row.get('left_weight_pct'), '%')} | "
                         f"{_number(row.get('right_weight_pct'), '%')} |{amount}")
        lines.append("")
    if comparison.get("estimated_total_yuan") is not None:
        amounts = "、".join(f"{code} {_number(value, ' 元')}" for code, value in request.arguments["amounts"].items())
        lines.append(f"投入 {amounts} 时，按上述报告期末的披露权重估算，共同股票的间接配置合计 "
                     f"**{_number(comparison['estimated_total_yuan'], ' 元')}**。")
    lines.append("完整组合的重合比例仍需两只基金同一期的全量持仓。")
    return lines


def etf_text(request: EtfChatRequest, raw: dict[str, Any]) -> str:
    """输出可核对的持仓范围、日期、表格和原文，逐项交付实际数据缺口。"""
    fields = request.arguments["fields"]
    comparison = raw.get("comparison") or {}
    lines = _comparison_text(request, comparison)
    results = raw.get("results") or []
    if len(results) == 2 and len({item.get("report_end") for item in results if item.get("report_end")}) == 2:
        lines.append("两只 ETF 各自最新报告的期末不同，可以先分别核对持仓。计算重合需使用共同报告期。")
    if known_at := raw.get("known_at") or request.arguments.get("known_at"):
        lines.append(f"公开资料截止 {str(known_at).replace('T', ' ')}。")
    for item in results:
        lines.extend(["", *_products_text(item, fields, request.holdings_view)])
    if not results:
        lines.append("这个截止时间前未核到足以回答所问内容的正式 ETF 文件。")
    coverage = raw.get("coverage") or []
    complete = {item["symbol"] for item in coverage if item.get("symbol") and item.get("complete")}
    incomplete = {(item["symbol"], item["from"], item["through"]) for item in coverage
                  if item.get("symbol") and item.get("from") and item.get("through") and item["symbol"] not in complete}
    if incomplete or raw.get("gaps"):
        lines.append("")
    for symbol, start, end in sorted(incomplete):
        lines.append(f"- {symbol} 公告目录在 {start} 至 {str(end)[:10]} 的覆盖尚未核齐。")
    for gap in raw.get("gaps") or []:
        text = gap if isinstance(gap, str) else gap.get("reason") or gap.get("message")
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines).strip()
