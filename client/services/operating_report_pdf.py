"""读取定期报告中的分产品、行业、地区及销售渠道经营表。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from hashlib import sha256
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx
from pypdfium2 import PdfDocument, PdfiumError

from client.services.market_disclosure_sources import disclosure_pdf
from client.services.market_read_budget import (
    MarketReadError,
    check_public_rate_limit,
    read_public_capability,
    require_public_ready,
)

_ISSUERS = {
    "600519.SH": "贵州茅台酒股份有限公司",
    "000858.SZ": "宜宾五粮液股份有限公司",
    "300750.SZ": "宁德时代新能源科技股份有限公司",
    "300014.SZ": "惠州亿纬锂能股份有限公司",
    "920088.BJ": "新疆科力新技术发展股份有限公司",
}
_PDF_LOCK = Lock()
_BSE_PATHS = {
    "www.bse.cn": re.compile(r"/disclosure/\d{4}/\d{4}-\d{2}-\d{2}/[a-f0-9]{32}\.pdf", re.I),
    "dataclouds.cninfo.com.cn": re.compile(r"/sjother2/bse_onmarket/\d{4}/\d{8}/[a-f0-9]{32}\.pdf", re.I),
}
_UNITS = {"元": 1, "千元": 1000, "万元": 10000, "亿元": 100000000}
_UNIT = re.compile(r"单位[：:](?:人民币)?(亿元|万元|千元|元)(?:币种[：:]人民币)?$")
_DEFAULT_UNIT = re.compile(r"金额单位(?:为|[:：])人民币(亿元|万元|千元|元)")
_PARENT_NOTES = re.compile(r"^[一二三四五六七八九十]+[、.．]母公司财务报表(?:主要)?项目注释$")
_HEADING_PREFIX = re.compile(r"^(?:[（(]\d+[）)]\.?|\d+[、.．）)])\s*")
_HEADER = re.compile(r"^(?:[（(]\d+[）)]\.?|\d+[、.．）)]|[一二三四五六七八九十]+、|[（(][一二三四五六七八九十]+[）)])")
_GROUPS = {
    "分行业": "industry", "分业务": "industry", "按行业分类": "industry",
    "分产品": "product", "产品分类": "product", "分产品或服务": "product", "商品类型": "product",
    "按产品类型分类": "product", "按商品类型分类": "product", "按产品或服务分类": "product",
    "分地区": "region", "分区域": "region", "按经营地区分类": "region", "按地区分类": "region",
    "分销售模式": "channel", "销售模式": "channel", "按销售渠道分类": "channel", "按销售模式分类": "channel",
}
_COMPOSITION_FIELDS = ("revenue", "revenue_share_pct", "prior_revenue", "prior_share_pct", "revenue_yoy_pct")
_MARGIN_FIELDS = ("revenue", "cost", "gross_margin_pct", "revenue_yoy_pct", "cost_yoy_pct", "gross_margin_yoy_pp")
_AUDIT_FIELDS = ("revenue", "cost", "prior_revenue", "prior_cost")
_TOTAL_FIELDS = ("revenue", "prior_revenue")
_MONEY_FIELDS = frozenset(_AUDIT_FIELDS)
_SOURCE_FIELDS = {
    "revenue": "营业收入", "cost": "营业成本", "prior_revenue": "上年同期营业收入",
    "prior_cost": "上年同期营业成本", "gross_margin_pct": "毛利率", "revenue_share_pct": "占营业收入比重",
    "prior_share_pct": "上年同期占营业收入比重", "revenue_yoy_pct": "营业收入同比增减",
    "cost_yoy_pct": "营业成本同比增减", "gross_margin_yoy_pp": "毛利率同比增减",
}
_NUMBER = r"[+\-−－]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_CELL = re.compile(rf"(?:{_NUMBER}%?|—+|–+|-+|不适用)")
_ROW_START = re.compile(rf"^(.{{1,48}}?)\s+(?=(?:{_NUMBER}|—+|–+|-+|不适用)%?(?:\s|$))")
_SHORT_TEXT = re.compile(r"^[\u3400-\u9fff、及或/]{1,18}$")
_UNCHANGED_SCOPE = re.compile(
    r"(公司主营业务数据统计口径在报告期发生调整的情况下[，,]公司最近1年按报告期末口径调整后的主营业务数据)"
    r"□适用[\uf052\u2611\u2612]不适用"
)
_UNCHANGED_ACCOUNTS = re.compile(
    r"(公司是否需追溯调整或重述以前年度会计数据)□是[\uf052\u2611\u2612]否"
)
_WRAP_EXCLUDE = frozenset({
    "本期", "上期", "项次", "项目", "合同分类", "本报告期", "上年同期", "合计", "金额",
    "营业收入", "营业成本", "毛利率", "占营业收入比重", "同比增减", "同期增减", "年同期增减",
    "年增减", "分点", "其中", "业务类型", "收入", "成本", "变动原因", "营业收入比",
    "营业收入比上", "营业成本比", "营业成本比上", "毛利率比上年", "毛利率比上",
})


class OperatingReportReadError(ValueError):
    """正式原文未能读取时保留各候选地址的实际读数回执。"""

    def __init__(self, reason: str, attempts: list[dict[str, Any]]) -> None:
        super().__init__(reason)
        self.delivery_attempts = attempts


@dataclass
class _Section:
    """同一原表的维度、原始单位及分项。"""

    mode: str
    scope: str
    title: str
    unit: str | None
    dimension: str | None = None
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    totals: dict[str | None, dict[str, Any]] = field(default_factory=dict)
    parent: str | None = None
    fragment: str = ""
    note_head: list[str] = field(default_factory=list)

    def start_dimension(self, dimension: str) -> None:
        self.dimension = dimension
        self.parent = None
        self.fragment = ""


def _compact(value: str) -> str:
    return "".join(value.split())


def _document_identity(pages: list[str], filing: dict[str, Any], *, require_admitted_issuer: bool = True) -> None:
    symbol = filing["symbol"]
    issued_by = _ISSUERS.get(symbol)
    if require_admitted_issuer and (not issued_by or issued_by not in _compact("\n".join(pages[:3]))):
        raise ValueError("定期报告发行人及所属市场未核实")
    front = "\n".join(pages[:12])
    codes = re.findall(r"(?:股\s*票|公\s*司|证\s*券)\s*代\s*码\s*[:：]?\s*([0-9]{6})(?!\d)", front)
    early = _compact(front)
    is_audit = filing.get("document_kind") == "audit"
    if (codes or not is_audit) and symbol[:6] not in codes:
        raise ValueError("定期报告证券代码不匹配")
    period = date.fromisoformat(str(filing["report_period"]))
    titles = {(3, 31): ("第一季度报告", "一季度报告", "一季报"),
              (6, 30): ("半年度报告",), (9, 30): ("第三季度报告", "三季度报告", "三季报"),
              (12, 31): ("年度报告",)}
    kinds = titles.get((period.month, period.day), ())
    if not kinds or (require_admitted_issuer and period.month not in {6, 12}):
        raise ValueError("定期报告期末日期无效")
    cover = "\n".join(_compact(page) for page in pages[:2])
    first_lines = {_compact(line) for line in pages[0].splitlines()}
    if is_audit:
        stamp = f"{period.year}年{period.month}月{period.day}日"
        if (period.month != 12 or not cover.startswith("审计报告")
                or f"{stamp}的合并" not in early):
            raise ValueError("审计报告的类型或报告期未核实")
    elif not any(re.search(fr"{period.year}年?{kind}", cover)
                 or {str(period.year), kind} <= first_lines for kind in kinds):
        raise ValueError("定期报告的类型或报告期不匹配")


def _heading(line: str, unit: str | None, default_unit: str | None) -> _Section | None:
    title = re.sub(r"(?<=[^\x00-\x7f])\s+(?=[^\x00-\x7f])", "", line.strip())
    compact = _HEADING_PREFIX.sub("", _compact(title))
    main = re.fullmatch(r"主营业务分(行业|产品|地区|销售模式)情况", compact)
    if main:
        dimension = _GROUPS["分" + main[1]]
        return _Section("main_margin", "main_business", title, unit, dimension)
    if compact == "营业收入构成":
        return _Section("composition", "consolidated_operating_revenue", title, None)
    if compact.startswith("不同模式、不同产品的营业收入、营业成本、毛利率情况"):
        return _Section("detail", "main_business", title, None)
    if (compact.startswith(("占公司营业收入", "占比10%以上的产品或服务情况"))
            and "10%以上" in compact and ("情况" in compact or "销售模式" in compact)):
        return _Section("margin", "consolidated_operating_revenue", title, None)
    if compact.rstrip("：:") == "主营业务收入、主营业务成本的分解信息":
        return _Section("audit", "main_business", title, default_unit)
    if compact.rstrip("：:") == "营业收入、营业成本的分解信息":
        return _Section("note", "consolidated_operating_revenue", title, None)
    if compact in {"营业收入和营业成本情况", "营业收入、营业成本", "营业收入和营业成本"}:
        return _Section("accounts", "consolidated_operating_revenue", title, default_unit)
    if compact == "主要财务数据同比变动情况":
        return _Section("finance", "consolidated_operating_revenue", title, None)
    return None


def _raw(value: str, name: str, section: _Section, page: int) -> dict[str, Any]:
    unit = section.unit if name in _MONEY_FIELDS else ("百分点" if name == "gross_margin_yoy_pp" else "%")
    return {
        "value": value,
        "unit": unit,
        "page": page,
        "table": section.title,
        "source_field": _SOURCE_FIELDS[name],
    }


def _row_values(line: str, section: _Section, page: int) -> dict[str, Any] | None:
    match = _ROW_START.search(line)
    if not match or not section.unit:
        return None
    label = _compact(match[1])
    text = line[match.end():]
    text = re.split(r"[（(]注", text, maxsplit=1)[0].strip()
    change = re.search(rf"(增加|减少)\s*({_NUMBER})\s*个百(?:分点)?\s*$", text)
    if change:
        text = text[:change.start()] + ("-" if change[1] == "减少" else "") + change[2]
    values = text.split()
    fields: tuple[str, ...]
    if section.mode == "finance":
        if label != "营业收入" or len(values) < 2:
            return None
        fields = _TOTAL_FIELDS
        values = values[:2]
    elif section.mode == "composition":
        fields = _COMPOSITION_FIELDS
    elif section.mode in {"main_margin", "margin", "detail"}:
        fields = _MARGIN_FIELDS
    elif section.mode == "note":
        fields = _AUDIT_FIELDS[:2]
    else:
        fields = _AUDIT_FIELDS[:2] if len(values) == 2 and section.mode == "audit" else _AUDIT_FIELDS
    if len(values) != len(fields) or any(not _CELL.fullmatch(cell) for cell in values):
        return None
    row: dict[str, Any] = {"item": label, "page": page, "raw_fields": {}}
    for name, value in zip(fields, values):
        if name in _MONEY_FIELDS and value.endswith("%"):
            return None
        original = change.group(0) if change and name == "gross_margin_yoy_pp" else value
        provenance = _raw(original, name, section, page)
        row["raw_fields"][name] = provenance
        if re.fullmatch(_NUMBER + "%?", value):
            number = Decimal(value.rstrip("%").replace(",", "").replace("−", "-").replace("－", "-"))
            provenance["precision"] = max(0, -int(number.as_tuple().exponent))
            if name in _MONEY_FIELDS:
                number *= _UNITS[section.unit]
            row[name] = format(number, "f")
    return row


def _collect(sections: list[_Section], pages: list[str]) -> None:
    current = None
    default_unit = None
    for page, text in enumerate(pages, 1):
        last_unit = None
        text = re.sub(r"(?<=个百)[ \t]*[\r\n]+\s*分点", "分点", text)
        for line in (line.strip() for line in text.splitlines() if line.strip()):
            compact = _compact(line)
            if _PARENT_NOTES.fullmatch(compact):
                return
            match = _DEFAULT_UNIT.search(compact)
            if match:
                default_unit = match[1]
            heading = _heading(line, last_unit, default_unit)
            if heading:
                current = heading
                sections.append(heading)
                continue
            unit = _UNIT.fullmatch(compact)
            if unit:
                last_unit = unit[1]
                if current:
                    current.unit = last_unit
                continue
            if current is None:
                continue
            dimension = _GROUPS.get(compact.rstrip(":："))
            if dimension:
                current.start_dimension(dimension)
                continue
            joined = current.fragment and re.match(rf"{_NUMBER}%?(?:\s|$)", line)
            row = _row_values(f"{current.fragment} {line}" if joined else line, current, page)
            if row is not None:
                if joined:
                    current.fragment = ""
                _accept_row(current, row)
                continue
            stripped = _HEADING_PREFIX.sub("", compact)
            if (_HEADER.match(compact) and stripped not in {"营业收入整体情况", "营业收入及营业成本整体情况"}
                    and (current.rows or current.totals or current.mode == "finance")):
                current = None
                continue
            if "年度报告全文" in compact or "半年度报告全文" in compact or compact.isdigit():
                continue
            if current.mode == "note" and current.dimension is None:
                current.note_head.append(compact)
            current.fragment = current.fragment + compact if (
                current.dimension and _SHORT_TEXT.fullmatch(compact) and compact not in _WRAP_EXCLUDE
            ) else ""


def _accept_row(section: _Section, row: dict[str, Any]) -> None:
    item = row["item"]
    fragment, section.fragment = section.fragment, ""
    if section.mode in {"accounts", "finance"}:
        if item in {"营业收入", "主营业务", "合计"} and "revenue" in row:
            section.totals[{"主营业务": "main_business"}.get(item, "consolidated_operating_revenue")] = row
        return
    if item in {"合计", "营业收入合计"}:
        if "revenue" in row:
            section.totals[None] = row
        return
    if item.endswith("分类合计") and section.dimension:
        if "revenue" in row:
            section.totals[section.dimension] = row
        return
    if not section.dimension:
        return
    rows = section.rows.setdefault(section.dimension, [])
    if item.startswith(("其中：", "其中:")) and rows:
        parent = rows[-1]
        parent["is_subtotal"] = True
        section.parent = parent["item"]
        item = item[3:]
    elif fragment:
        item = fragment + item
    elif section.parent and section.unit:
        parent = next(entry for entry in rows if entry["item"] == section.parent)
        children = [entry for entry in rows if entry.get("parent") == section.parent]
        if _balances(children, parent, _UNITS[section.unit]):
            section.parent = None
    row["item"] = item
    row["parent"] = section.parent
    rows.append(row)


def _balances(rows: list[dict[str, Any]], total: dict[str, Any] | None, scale: int) -> bool:
    if not total or not total.get("revenue") or not rows or any(row.get("revenue") is None for row in rows):
        return False
    level = [Decimal(row["revenue"]) for row in rows]
    tolerance = sum(Decimal(scale).scaleb(-row["raw_fields"]["revenue"]["precision"])
                    for row in [total, *rows]) / 2
    return bool(level) and abs(sum(level) - Decimal(total["revenue"])) <= tolerance


def _with_details(base: list[dict[str, Any]], supplements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只在报告金额相同且原名唯一对应时补入另一张原表的字段或子项。"""
    result = []
    for original in base:
        matches = [candidate for candidate in supplements
                   if original.get("revenue") is not None and candidate.get("revenue") == original["revenue"]
                   and candidate["item"].removesuffix("产品") == original["item"].removesuffix("产品")]
        if len(matches) != 1:
            result.append(original)
            continue
        detail = matches[0]
        result.append({
            **detail, **original,
            "item": (detail["item"] if detail.get("is_subtotal") and not original.get("is_subtotal")
                     else original["item"]),
            "raw_fields": {**detail["raw_fields"], **original["raw_fields"]},
        })
        if detail.get("is_subtotal") and not original.get("is_subtotal"):
            children = [row for row in supplements if row.get("parent") == detail["item"]]
            if _balances(children, detail, 1):
                result.extend(children)
    return result


def _tables(sections: list[_Section]) -> list[dict[str, Any]]:
    references: dict[str | None, dict[str, Any]] = {}
    for section in sections:
        if section.mode in {"accounts", "finance"}:
            for scope, row in section.totals.items():
                references.setdefault(scope, row)
    candidates: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    priority = {"main_margin": 0, "composition": 1, "audit": 2, "note": 3, "detail": 4, "margin": 5}
    for section in sections:
        if section.mode not in priority or not section.unit:
            continue
        if section.mode == "note" and "合计" not in section.note_head:
            continue
        for dimension, items in section.rows.items():
            if not items:
                continue
            scope = section.scope
            rank = priority[section.mode]
            total = section.totals.get(dimension) or section.totals.get(None)
            reference = references.get(scope)
            if section.mode == "main_margin":
                total = reference
            if section.mode == "margin" and not total:
                total = reference
                if not total:
                    scope = "reported"
            if (section.mode == "note" and total and reference
                    and total["revenue"] == reference["revenue"] and reference.get("prior_revenue")):
                total = {**total, "prior_revenue": reference["prior_revenue"],
                         "raw_fields": {**total["raw_fields"], "prior_revenue": reference["raw_fields"]["prior_revenue"]}}
            scale = _UNITS[section.unit]
            if section.mode == "composition":
                for supplemental_mode in ("detail", "margin"):
                    for supplement in sections:
                        if supplement.mode == supplemental_mode:
                            items = _with_details(items, supplement.rows.get(dimension, []))
            top_level = [row for row in items if not row.get("parent")]
            complete = _balances(top_level, total, scale) and all(
                _balances([child for child in items if child.get("parent") == row["item"]], row, scale)
                for row in items if row.get("is_subtotal")
            )
            if section.mode in {"main_margin", "note"} and not complete:
                continue
            table = {
                "dimension": dimension, "scope": scope, "page": items[0]["page"], "table": section.title,
                "complete": complete, "amount_scale": scale, "rows": items,
                "total_revenue": total["revenue"] if total else None,
                "prior_total_revenue": total.get("prior_revenue") if total else None,
                "raw_fields": {
                    name: total["raw_fields"][field_name]
                    for name, field_name in (("total_revenue", "revenue"), ("prior_total_revenue", "prior_revenue"))
                    if total and field_name in total["raw_fields"]
                },
            }
            key = (dimension, scope)
            if key not in candidates or rank < candidates[key][0]:
                candidates[key] = rank, table
    chosen = sorted(candidates.values(), key=lambda entry: entry[0])
    primary = set()
    for _, table in chosen:
        dimension = table["dimension"]
        table["primary"] = dimension not in primary
        primary.add(dimension)
    return [table for _, table in chosen]


def parse_operating_pages(pages: list[str], filing: dict[str, Any]) -> list[dict[str, Any]]:
    """先核实发行人及报告期，再抽取能定位原始金额和分母的正式表。"""
    _document_identity(pages, filing)
    sections: list[_Section] = []
    _collect(sections, pages)
    return _tables(sections)


def _page_texts(raw: bytes) -> list[str]:
    """在同进程内串行使用 PDFium，释放页句柄后再解析普通文本。"""
    pages = []
    with _PDF_LOCK, PdfDocument(raw) as document:
        for page in document:
            text_page = page.get_textpage()
            try:
                pages.append(text_page.get_text_bounded())
            finally:
                text_page.close()
                page.close()
    return pages


def _prior_comparability(pages: list[str]) -> dict[str, Any] | None:
    """只记录原文明确勾选无需重述主营业务口径的证据。"""
    scope = None
    accounting: dict[str, Any] = {}
    for page, text in enumerate(pages, 1):
        compact = _compact(text)
        if scope is None and (match := _UNCHANGED_SCOPE.search(compact)):
            scope = {"page": page, "text": f"{match[1]}（勾选“不适用”）", "status": "unchanged"}
        if not accounting and (match := _UNCHANGED_ACCOUNTS.search(compact)):
            accounting = {"accounting_page": page, "accounting_text": f"{match[1]}（勾选“否”）"}
        if scope and accounting:
            break
    return {**scope, **accounting} if scope else None


def _bse_pdf(url: str, source: str) -> bytes:
    def download() -> bytes:
        require_public_ready(source)
        try:
            with httpx.stream("GET", url, timeout=6.0, follow_redirects=False) as response:
                check_public_rate_limit(source, response.status_code, response.headers.get("Retry-After", ""))
                response.raise_for_status()
                content = bytearray()
                for chunk in response.iter_bytes(65536):
                    if not content and not chunk.startswith(b"%PDF-"):
                        raise MarketReadError("disclosure_pdf_invalid")
                    content.extend(chunk)
                    if len(content) > 25 * 1024 * 1024:
                        raise MarketReadError("disclosure_pdf_too_large")
                if not content:
                    raise MarketReadError("disclosure_pdf_unavailable")
                return bytes(content)
        except httpx.HTTPError as error:
            raise MarketReadError("source_unavailable") from error

    return read_public_capability(source, "disclosure_pdf", download)


def _read_document(url: str, symbol: str) -> bytes:
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or parsed.port not in {None, 443}
            or parsed.fragment):
        raise MarketReadError("disclosure_pdf_host_invalid", attempted=False)
    pattern = _BSE_PATHS.get(hostname)
    if pattern is None:
        return disclosure_pdf(url)
    if not symbol.endswith(".BJ") or parsed.query or not pattern.fullmatch(parsed.path):
        raise MarketReadError("disclosure_pdf_host_invalid", attempted=False)
    source = "bse" if hostname == "www.bse.cn" else hostname
    return _bse_pdf(url, source)


def read_operating_pdf(filing: dict[str, Any]) -> dict[str, Any]:
    """读取正式版本及目录已核实的同版镜像，返回原表、币种和 PDF 指纹。"""
    primary_url = filing["url"]
    mirrors = [mirror.get("url") if isinstance(mirror, dict) else mirror for mirror in filing.get("mirrors") or []]
    attempts: list[dict[str, Any]] = []
    for url in dict.fromkeys([primary_url, *(url for url in mirrors if isinstance(url, str) and url)]):
        started = monotonic()
        try:
            raw = _read_document(url, filing["symbol"])
            pages = _page_texts(raw)
            tables = parse_operating_pages(pages, filing)
            if not tables:
                raise ValueError("原文没有可核实的目标经营表")
        except (MarketReadError, ValueError, PdfiumError, OSError) as error:
            attempts.append({
                "url": url, "status": "unavailable", "reason": str(error),
                "attempted": getattr(error, "attempted", True), "elapsed_ms": round((monotonic() - started) * 1000),
            })
            continue
        attempts.append({
            "url": url, "status": "ok", "attempted": True, "elapsed_ms": round((monotonic() - started) * 1000),
            "coverage": sorted({table["dimension"] for table in tables}),
        })
        return {
            "document_hash": sha256(raw).hexdigest(),
            "document_url": url,
            "delivery_attempts": attempts,
            "currency": "CNY",
            "tables": tables,
            "prior_comparability": _prior_comparability(pages),
        }
    raise OperatingReportReadError("定期报告原文未核实", attempts)
