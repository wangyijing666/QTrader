"""从正式 ETF 定期报告和产品文件读取带原文证据的结构化事实。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from typing import TYPE_CHECKING, Any
from unicodedata import normalize

from client.services.market_quote_time import BEIJING

if TYPE_CHECKING:
    from client.services.etf_disclosure_sources import EtfDocument

_ETF_NAME = re.compile(r"^([\w()（）·&+-]+?交易型开放式指数证券投资基金)(?!发起式|联接)")
_CODE = re.compile(r"(?:基金主代码|基金代码|交易代码|证券代码)[\s:：]*(\d{6})(?!\d)")
_DATE = r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
_REPORT_TITLE = re.compile(r"(\d{4})年(第[一二三四1234]季度|中期|半年度|年度)报告")
_HEADING = re.compile(r"^(?:§\s*(\d+)|(\d+(?:\.\d+)+))\s*(?=[\u3400-\u9fff])")
_NUMBER = r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?"
_WEIGHT = rf"(?:{_NUMBER}|-)%?"
_POSITION_START = re.compile(r"^(\d{1,4})\s+(\d{6}(?:\.(?:SH|SZ|BJ))?)\b")
_POSITION = re.compile(
    rf"^{_POSITION_START.pattern}\s+(.+?)\s+([\d,]+)\s+({_NUMBER})\s+({_WEIGHT})$"
)
_SECTOR_START = re.compile(r"^([A-Z]|合\s*计)(?:\s|$)")
_SECTOR = re.compile(rf"^([A-Z]|合\s*计)\s*(.*?)\s+({_NUMBER}|-)\s+({_WEIGHT})$")
_INDEX = {
    "上证科创板50成份指数": "000688",
    "中证科创创业人工智能指数": "932456",
}
_EXCHANGES = {"SH": "上海证券交易所", "SZ": "深圳证券交易所"}
_FEE_FIELDS = {"管理": "management_fee_pct", "托管": "custody_fee_pct"}


@dataclass(frozen=True)
class _Line:
    """带 PDF 页码的原文行。"""

    page: int
    text: str


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _lines(document: EtfDocument) -> list[_Line]:
    """按 PDF 的原有顺序保留原文行，不把页眉页脚当成表格内容。"""
    lines: list[_Line] = []
    for page_no, page in enumerate(document.pages, 1):
        for raw in page.splitlines():
            line = normalize("NFKC", raw).strip().replace("−", "-")
            if line and not re.fullmatch(r"第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+", line):
                if page_no == 1 or not _REPORT_TITLE.search(_compact(line)):
                    lines.append(_Line(page_no, line))
    return lines


def _evidence(document: EtfDocument, line: _Line, symbol: str, end: date | None = None) -> dict[str, Any]:
    article = document.article
    published_at = article.published_at
    if published_at:
        published_at = published_at.astimezone(BEIJING) if published_at.tzinfo else published_at.replace(tzinfo=BEIJING)
    return {
        "symbol": symbol, "title": article.title, "source": article.source,
        "url": document.evidence.get("url", article.url), "catalog_url": article.url,
        "announcement_id": article.upstream_id, "upstream_id": article.upstream_id,
        "report_end": end.isoformat() if end else None,
        "disclosure_date": article.disclosure_date.isoformat(),
        "published_at": published_at.isoformat() if published_at else None,
        "precision": "timestamp" if published_at else "date",
        "document_hash": document.document_hash, "text_sha256": document.text_sha256,
        "verification": document.verification, "revision": document.evidence.get("revision"),
        "page": line.page, "quote": line.text[:450], "read_at": document.read_at.isoformat(),
    }


def _fact(
    value: str, evidence: dict[str, Any], *, raw: str | None = None, unit: str | None = None,
    raw_unit: str | None = None,
) -> dict[str, Any]:
    return {"value": value, "raw_value": raw if raw is not None else value, "unit": unit,
            "raw_unit": raw_unit if raw_unit is not None else unit, "evidence": evidence}


def _decimal(value: str) -> str:
    return format(Decimal(value.replace(",", "")), "f")


def _day(match: re.Match[str]) -> date:
    return date(*(int(part) for part in match.groups()))


def _code_for(document: EtfDocument, symbol: str) -> tuple[str, str]:
    code, _, exchange = symbol.partition(".")
    if exchange not in _EXCHANGES or not re.fullmatch(r"\d{6}", code) or document.article.code not in {code, symbol}:
        raise ValueError("ETF 公告代码与查询标的不一致")
    return code, exchange


def _product_identity(
    document: EtfDocument, lines: list[_Line], symbol: str, end: date | None,
) -> tuple[str, _Line, _Line, str]:
    """要求目录名称与封面一致，并核对正式基金代码和报告期末。"""
    code, exchange = _code_for(document, symbol)
    title = _compact(document.article.title)
    match = _ETF_NAME.match(title)
    cover = _compact(document.pages[0]) if document.pages else ""
    if not match or match[1] not in cover or re.search(re.escape(match[1]) + r"(?:发起式)?联接", cover):
        raise ValueError("ETF 正文产品身份无法核对")
    name = match[1]
    first_date = re.search(_DATE, cover.split("基金管理人", 1)[0])
    report = _REPORT_TITLE.search(title)
    report_cover = _REPORT_TITLE.search(cover)
    if end is not None and (
        not report or not report_cover or report[0] != report_cover[0] or not first_date or _day(first_date) != end
    ):
        raise ValueError("ETF 报告封面和查询期末不一致")
    for at, line in enumerate(lines):
        if line.page > 12:
            break
        nearby = line.text
        if re.search(r"(?:基金主代码|基金代码|交易代码|证券代码)\s*[:：]?$", nearby):
            nearby += " " + (lines[at + 1].text if at + 1 < len(lines) else "")
        if any(hit[1] == code for hit in _CODE.finditer(nearby)):
            return name, _Line(1, name + (f" {report_cover[0]}" if report_cover else "")), _Line(line.page, nearby), exchange
    raise ValueError("ETF 正文没有对应的交易代码")


def _product(
    document: EtfDocument, lines: list[_Line], symbol: str, end: date | None,
) -> dict[str, Any]:
    name, cover, code_line, exchange = _product_identity(document, lines, symbol, end)
    code_evidence = _evidence(document, code_line, symbol, end)
    product = {
        "name": _fact(name, _evidence(document, cover, symbol, end)),
        "symbol": _fact(symbol, code_evidence, raw=symbol.split(".")[0]),
        "exchange": _fact(_EXCHANGES[exchange], code_evidence),
    }
    candidates = [line for line in lines if line.page <= 12]
    for at, line in enumerate(candidates):
        if not line.text.startswith("基金管理人"):
            continue
        nearby = _compact("".join(entry.text for entry in candidates[at:at + 3]))
        if manager := re.match(r"基金管理人:?(.+?(?:有限责任公司|有限公司|股份公司))", nearby):
            product["manager"] = _fact(
                manager[1], _evidence(document, _Line(line.page, manager[0]), symbol, end),
            )
            break
    index_line = None
    index_match = None
    for line in candidates:
        raw = _compact(line.text)
        # 定期报告常将唯一的标的指数列为基金的业绩比较基准。
        explicit = re.search(
            r"(?:(?:标的指数|跟踪指数)(?:为|是|:)|^本基金跟踪(?!(?:的|其|该|标的|目标)))"
            r"([^%,。;：:、]{2,80}?指数)(?=[，,。;（(]|$)", raw,
        )
        benchmark = re.fullmatch(
            r"(?:基金)?业绩比较基准:?([^%,。;：:、]{2,80}?指数)收益率(?:×100(?:\.0+)?%)?", raw,
        )
        if explicit or (benchmark and index_match is None):
            index_line, index_match = line, explicit or benchmark
        if explicit:
            break
    if index_line is not None and index_match is not None:
        index_name = index_match[1]
        index_evidence = _evidence(document, index_line, symbol, end)
        product["index_name"] = _fact(index_name, index_evidence)
        if index_code := _INDEX.get(index_name):
            official = {
                "source": "csindex", "title": f"{index_name}编制方案", "page": 1,
                "url": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/"
                       f"detail/files/zh_CN/{index_code}_Index_Methodology_cn.pdf#page=1",
            }
            product["index_code"] = _fact(index_code, {**index_evidence, "index_reference": official})
        elif direct := re.search(r"指数代码[:为](\d{6})(?!\d)", _compact(index_line.text)):
            product["index_code"] = _fact(direct[1], index_evidence)
    return product


def _tables(lines: list[_Line], chapter: str) -> list[tuple[str, _Line, list[_Line]]]:
    marks: list[tuple[int, str]] = []
    for at, line in enumerate(lines):
        if heading := _HEADING.match(line.text):
            marks.append((at, heading[1] or heading[2]))
    regions = []
    for at, (start, number) in enumerate(marks):
        if number == chapter or number.startswith(chapter + "."):
            stop = marks[at + 1][0] if at + 1 < len(marks) else len(lines)
            regions.append((number, lines[start], lines[start + 1:stop]))
    return regions


def _scope(heading: str) -> str:
    if "指数投资" in heading:
        return "index"
    return "active" if "积极投资" in heading else "all"


def _basis(header: str) -> str | None:
    return "fund_nav" if re.search(r"占(?:本)?基金资产净值(?:的)?比例(?:\(%\)|%)", header) else None


def _security(code: str) -> str | None:
    """用境内证券代码段确认上市市场，保留无法确认市场的原始代码。"""
    bare, _, stated = code.partition(".")
    exchange = (
        "SH" if bare.startswith(("60", "68")) else
        "SZ" if bare.startswith(("00", "30")) else
        "BJ" if bare.startswith(("43", "83", "87", "88", "92")) else ""
    )
    return f"{bare}.{exchange}" if exchange and stated in {"", exchange} else None


def _positions(
    document: EtfDocument, lines: list[_Line], symbol: str, end: date, chapter: str,
) -> list[dict[str, Any]]:
    tables = []
    for number, title, content in _tables(lines, chapter):
        heading = _compact(title.text + "".join(line.text for line in content[:2]))
        if "股票投" not in heading or "港股" in heading or "..." in heading:
            continue
        scope = _scope(heading)
        full = "所有股票" in heading or "全部股票" in heading
        limit = 5 if scope == "active" else 10
        first = next((at for at, line in enumerate(content) if _POSITION_START.match(line.text)), len(content))
        header = _compact("".join(line.text for line in content[:first]))
        explicit_empty = bool(re.search(r"本基金(?:本)?(?:报告)?期末未持有(?:任何)?股票|^注:?无[。.]?$", header))
        if not explicit_empty and ("股票代码" not in header or "股票名称" not in header):
            continue
        basis = _basis(header)
        rows: list[dict[str, Any]] = []
        ranks: list[int] = []
        for at, line in enumerate(content[first:], first):
            start = _POSITION_START.match(line.text)
            if not start:
                continue
            rank = int(start[1])
            if rank > limit:
                continue
            ranks.append(rank)
            text = line.text
            match = _POSITION.fullmatch(text)
            for tail in content[at + 1:at + 4]:
                if match or _POSITION_START.match(tail.text):
                    break
                text += " " + tail.text
                match = _POSITION.fullmatch(text)
            if match is None:
                continue
            _, code, name, quantity, amount, weight = match.groups()
            raw_weight = weight.removesuffix("%")
            rows.append({
                "rank": rank, "symbol": _security(code), "code": code, "name": name, "category": "股票",
                "shares": quantity.replace(",", ""), "market_value": _decimal(amount), "raw_market_value": amount,
                "market_value_unit": "元" if "公允价值(元)" in header or "人民币元" in header else None,
                "weight_pct": _decimal(raw_weight) if basis and raw_weight != "-" else None,
                "raw_weight": raw_weight, "weight_unit": "%" if "%" in header else None,
                "evidence": _evidence(document, _Line(line.page, text), symbol, end),
            })
        identities = {row["symbol"] for row in rows}
        amounts = [Decimal(row["market_value"]) for row in rows]
        ranks_complete = ranks == list(range(1, len(rows) + 1)) and (full or len(rows) == limit)
        complete = explicit_empty or bool(
            rows and ranks_complete and None not in identities and len(identities) == len(rows)
            and amounts == sorted(amounts, reverse=True)
        )
        weights = [Decimal(row["weight_pct"]) for row in rows if row["weight_pct"] is not None]
        label = {"all": "全基金股票前十大", "index": "指数投资前十大", "active": "积极投资前五大"}[scope]
        tables.append({
            "scope": scope, "scope_label": label, "basis": basis, "limit": limit, "complete": complete,
            "disclosure_range": "all_reported" if full else f"top{limit}", "section": number, "rows": rows,
            "weight_sum_pct": format(sum(weights, Decimal(0)), "f") if complete and basis and len(weights) == len(rows) else None,
            "pages": sorted({title.page, *(row["evidence"]["page"] for row in rows)}),
            "evidence": _evidence(document, title, symbol, end),
        })
    return tables


def _industries(
    document: EtfDocument, lines: list[_Line], symbol: str, end: date, chapter: str,
) -> list[dict[str, Any]]:
    tables = []
    for number, title, content in _tables(lines, chapter):
        heading = _compact(title.text + "".join(line.text for line in content[:2]))
        if "行业分类" not in heading or "境内股票" not in heading or "..." in heading:
            continue
        starts = [at for at, line in enumerate(content) if _SECTOR_START.match(line.text)]
        if not starts:
            continue
        header = _compact("".join(line.text for line in content[:starts[0]]))
        if "行业类别" not in header:
            continue
        basis = _basis(header)
        rows = []
        total = None
        for at, stop in zip(starts, starts[1:] + [len(content)]):
            text = content[at].text
            match = _SECTOR.fullmatch(text)
            for line in content[at + 1:stop]:
                if match:
                    break
                text += " " + line.text
                match = _SECTOR.fullmatch(text)
            if not match:
                continue
            code, name, amount, weight = match.groups()
            if amount == "-":
                continue
            raw_weight = weight.removesuffix("%")
            row = {
                "code": _compact(code), "name": _compact(name) if name else "合计",
                "market_value": _decimal(amount), "raw_market_value": amount,
                "market_value_unit": "元" if "公允价值(元)" in header else None,
                "weight_pct": _decimal(raw_weight) if basis and raw_weight != "-" else None,
                "raw_weight": raw_weight, "weight_unit": "%" if "%" in header else None,
                "evidence": _evidence(document, _Line(content[at].page, text), symbol, end),
            }
            if row["code"] == "合计":
                total = row
            else:
                rows.append(row)
        tables.append({
            "scope": _scope(heading), "universe": "境内股票", "basis": basis, "section": number,
            "rows": rows, "total": total, "evidence": _evidence(document, title, symbol, end),
        })
    return tables


def _net_assets(document: EtfDocument, lines: list[_Line], symbol: str, end: date) -> dict[str, Any] | None:
    parent_unit = None
    for number, _, content in _tables(lines, "3.1"):
        common_unit = next((line for line in content if re.fullmatch(r"(?:金额)?单位\s*:\s*人民币元", line.text)), None)
        if number == "3.1":
            parent_unit = common_unit
        unit = common_unit or parent_unit
        if not unit:
            continue
        for line in content:
            value = re.fullmatch(rf"(?:\d+\.\s*)?期末基金资产净值\s*[:：]?\s*({_NUMBER})", line.text)
            if value:
                evidence = {**_evidence(document, line, symbol, end), "unit_page": unit.page}
                return _fact(_decimal(value[1]), evidence, raw=value[1], unit="元", raw_unit="人民币元")
    return None


def parse_etf_report(document: EtfDocument, *, symbol: str, report_end: date) -> dict[str, Any]:
    """核实报告身份，解析可追溯的期末基金净资产和所选股票表。"""
    lines = _lines(document)
    product = _product(document, lines, symbol, report_end)
    title = _REPORT_TITLE.search(_compact(document.article.title))
    chapter = "5" if title and "季度" in title[2] else "7"
    return {
        "symbol": symbol, "report_end": report_end.isoformat(), "product": product,
        "net_assets": _net_assets(document, lines, symbol, report_end),
        "holding_lists": _positions(document, lines, symbol, report_end, f"{chapter}.3"),
        "industries": _industries(document, lines, symbol, report_end, f"{chapter}.2"),
    }


def parse_etf_product(document: EtfDocument, *, symbol: str, report_end: date | None = None) -> dict[str, Any]:
    """仅提取经正文核对的场内产品身份、管理人及标的指数。"""
    return _product(document, _lines(document), symbol, report_end)


def _fee_row(
    document: EtfDocument, symbol: str, line: _Line, fee_type: str, rate: str, target: dict[str, Any], *,
    previous: str | None = None,
) -> None:
    key = _FEE_FIELDS[fee_type]
    evidence = _evidence(document, line, symbol)
    target[key] = _fact(_decimal(rate), evidence, raw=f"{rate}%", unit="%/年")
    if previous is not None:
        target[f"previous_{key}"] = _fact(_decimal(previous), evidence, raw=f"{previous}%", unit="%/年")


def _adjustment(document: EtfDocument, lines: list[_Line], symbol: str, code: str) -> list[dict[str, Any]]:
    """同时核对调整公告内的适用基金、明确生效日和费率前后值。"""
    joined = "\n".join(line.text for line in lines)
    funds = re.search(r"基金(?:范围|名单)([\s\S]+?)(?:基金费率情况|费率调整情况|调整前)", joined)
    if not funds or not re.search(rf"(?<!\d){code}(?!\d)", funds[1]):
        return []
    effective_pattern = re.compile(rf"(?:自|从){_DATE}起(?:生效|施行|执行|实施|,?调低|,?调整)")
    for at, line in enumerate(lines):
        lead = _compact(line.text)
        snippet = lead + _compact("".join(entry.text for entry in lines[at + 1:at + 3]))
        effective = effective_pattern.search(snippet)
        if effective and effective.start() < len(lead):
            effective_on = _day(effective).isoformat()
            date_evidence = _evidence(document, _Line(line.page, effective[0]), symbol)
            break
    else:
        return []
    result: dict[str, Any] = {"kind": "adjustment", "effective_on": effective_on, "effective_on_evidence": date_evidence}
    for fee_type in _FEE_FIELDS:
        matches = []
        for line in lines:
            match = re.fullmatch(rf"{fee_type}费率?\s*({_NUMBER})\s*%\s+({_NUMBER})\s*%", line.text)
            if match:
                matches.append((line, match[1], match[2]))
        if len({(before, after) for _, before, after in matches}) == 1:
            line, before, after = matches[0]
            _fee_row(document, symbol, line, fee_type, after, result, previous=before)
    return [result] if any(field in result for field in _FEE_FIELDS.values()) else []


def parse_etf_fees(document: EtfDocument, *, symbol: str) -> list[dict[str, Any]]:
    """识别合同年费率和已明确生效日的调费条款，保留调整前后的原值。"""
    code, _ = _code_for(document, symbol)
    title = _compact(document.article.title)
    lines = _lines(document)
    if "费率" in title and ("公告" in title or "通知" in title):
        return _adjustment(document, lines, symbol, code)
    kind = "summary" if "产品资料概要" in title else "prospectus" if "招募说明书" in title else None
    if not kind:
        return []
    _product_identity(document, lines, symbol, None)
    result: dict[str, Any] = {"kind": kind, "effective_on": None}
    operating_fees = False
    annual_column = False
    for at, line in enumerate(lines):
        row = line.text
        if re.search(r"基金运作相关费用", row):
            operating_fees, annual_column = True, False
        elif re.match(r"^[一二三四五六七八九十]+、", row):
            operating_fees, annual_column = False, False
        if operating_fees and "费用类别" in row and "年费率" in row:
            annual_column = True
        if re.match(r"^(?:管理|托管)费", row) and not re.search(r"\d\s*%", row):
            row = " ".join(item.text for item in lines[at:at + 3])
        annual = r"(?:年费率\s*)?" if annual_column else r"年费率\s*"
        match = re.match(rf"^(管理|托管)费(?:率)?\s*{annual}({_NUMBER})\s*%", row)
        if kind == "prospectus" and not match:
            lead = _compact(line.text)
            snippet = lead + _compact("".join(entry.text for entry in lines[at + 1:at + 3]))
            match = re.search(
                rf"(管理|托管)费(?:率)?按(?:照)?前一日(?:的)?基金资产净值(?:的)?({_NUMBER})%(?:的)?年费率计提",
                snippet,
            )
            if match is None or match.start() >= len(lead):
                continue
            row = match[0]
        if match:
            _fee_row(document, symbol, _Line(line.page, row), match[1], match[2], result)
    return [result] if any(field in result for field in _FEE_FIELDS.values()) else []
