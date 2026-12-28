"""在同版正式财报内读取同比数据、公司说明及按需请求的分部贡献。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import re
from typing import TYPE_CHECKING, Any, Literal
from unicodedata import normalize

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdfium2 import PdfiumError
from pymysql import MySQLError

from client.services.market_read_budget import MarketReadError
from client.services.operating_indicator_contract import Dimension
from client.services.operating_indicator_sources import (
    OperatingSources, _discover_mirrors, _read_archived_report, _save_evidence, select_filings,
)
from client.services.operating_report_pdf import _document_identity, _read_document

if TYPE_CHECKING:
    from client.services.stock_indicators import IndicatorGroup

METRIC_NAMES = {"revenue": "营业收入", "parent_net_profit": "归母净利润", "operating_cashflow": "经营活动现金流量净额"}
_LABELS = {"营业收入": "revenue", "归属于上市公司股东的净利润": "parent_net_profit",
           "归属于母公司股东的净利润": "parent_net_profit", "经营活动产生的现金流量净额": "operating_cashflow"}
_LABEL = re.compile(r"^(" + "|".join(_LABELS) + r")(?:\s*\((?:人民币)?(亿元|万元|千元|元)\))?(?=\s|[+\-\d]|$)")
_NUMBER = re.compile(r"[+\-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?")
_SCALE = {"元": 1, "千元": 1000, "万元": 10000, "亿元": 100000000}
_REPORT_UNIT = re.compile(r"^(?:单位|金额单位)\s*:\s*(?:人民币)?(亿元|万元|千元|元)(?=\s|[,;]|币种|$)")
_FOREIGN_BASIS = re.compile(r"币种\s*:\s*(?!(?:人民币|CNY))\S+|"
                            r"(?:单位|金额单位)\s*:\s*(?:[亿万千]?(?:美元|港元|港币|日元|欧元|韩元)|USD|HKD|JPY|EUR)",
                            re.IGNORECASE)
_PERIODS = {"Q1": "03-31", "Q2": "06-30", "Q3": "09-30", "Q4": "12-31"}
_SECTION = re.compile(r"^第[一二三四五六七八九十]+节")
_CAUSE = re.compile(r"主要(?:是|系|由于|原因)|原因(?:是|为|系)|由于|所致|带动|导致")


def _normalized(text: str) -> str:
    """统一报告文本的全半角、负号和中文间空白，保留列之间的空白。"""
    return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", normalize("NFKC", text)).replace("−", "-").strip()


def _columns(tail: str, scale: int) -> tuple[Decimal, Decimal, Decimal | None] | None:
    """验证本期、上期和披露的涨跌百分比，无法验证列边界时保留缺口。"""
    numbers, percent, _ = tail.partition("%")
    if not percent:
        return None
    matches = _NUMBER.findall(numbers)
    if len(matches) != 3:
        return None
    current, prior, reported = (Decimal(number.replace(",", "")) for number in matches)
    yoy = None
    if prior > 0:
        verified = (current / prior - 1) * 100
        if abs(verified - reported) > Decimal("0.011"):
            return None
        yoy = reported
    return current * scale, prior * scale, yoy


def extract_review(pages: list[str], period: date) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """从合并口径的主要会计指标表取数，从管理层讨论摘取有指向的说明。"""
    metrics: dict[str, Any] = {}
    explanations: dict[str, dict[str, Any]] = {}
    management = False
    summary_end = 0
    unit: str | None = None
    for page, text in enumerate(pages, 1):
        raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
        lines = [_normalized(line) for line in raw_lines]
        summary_start = next((i for i, line in enumerate(lines) if re.search(r"主要会计数据(?:和|及)财务指标$", line)), None)
        if summary_start is not None:
            header = "".join("".join(line.split()) for line in lines[summary_start + 1:summary_start + 13])
            annual = f"{period.year}年" in header and f"{period.year - 1}年" in header
            interim = "本报告期" in header and "上年同期" in header
            if (annual or interim) and "增减" in header and "调整后" not in header:
                summary_end = page + 1
                unit = None
        table_reason = any("变动原因" in line for line in lines)
        for index, line in enumerate(lines):
            if _SECTION.match(line) and not re.search(r"\.{2,}|…{2,}", line):
                management = "管理层讨论与分析" in line or "经营情况讨论与分析" in line
            if page <= summary_end and (summary_start is None or index > summary_start):
                if _FOREIGN_BASIS.search(line):
                    summary_end = 0
                    metrics.clear()
                    explanations.clear()
                    continue
                if unit_match := _REPORT_UNIT.match(line):
                    unit = unit_match[1]
                label_line = line
                if index + 1 < len(lines):
                    pieces = re.split(r"\s+(?=[+\-]?\d)", line, maxsplit=1)
                    if len(pieces) == 2 and pieces[0] + lines[index + 1] in _LABELS:
                        label_line = pieces[0] + lines[index + 1] + " " + pieces[1]
                if (match := _LABEL.match(label_line)) and _LABELS[match[1]] not in metrics:
                    unit = match[2] or unit
                    if unit and (columns := _columns(label_line[match.end():], _SCALE[unit])) is not None:
                        current, prior, yoy = columns
                        metrics[_LABELS[match[1]]] = {
                            "current": format(current, "f"), "prior": format(prior, "f"), "unit": "元",
                            "change": format(current - prior, "f"), "yoy_pct": str(yoy) if yoy is not None else None,
                            "page": page, "label": match[1], "source_unit": unit,
                        }
                        if len(metrics) == len(METRIC_NAMES):
                            summary_end = 0
            if management:
                # 正文段落须明确点名指标与变动，表格说明须来自“变动原因”列。
                normalized_subject = re.sub(r"^(?:(?:20\d{2}\s*年|报告期内|本年)\s*[,，]?\s*)?公司", "", line)
                for name, metric in _LABELS.items():
                    if metric in explanations or metric not in metrics or not normalized_subject.startswith(name):
                        continue
                    tail = normalized_subject[len(name):].lstrip()
                    literal = raw_lines[index]
                    if re.match(r"同比|较上年|比上年", tail) and _CAUSE.search(tail):
                        fragment = literal
                    elif table_reason and "%" in tail and _CAUSE.search(statement := tail.partition("%")[2]):
                        fragment = name + "：" + statement.strip()
                    else:
                        continue
                    fragment = re.split(r"[；;。]", fragment, maxsplit=1)[0].strip()
                    if fragment:
                        explanations[metric] = {"metric": metric, "page": page, "text": fragment[:220]}
    return metrics, list(explanations.values())


ReviewBasis = Literal["cumulative", "quarter"]
_QUARTER_CELL = re.compile(r"不适用|—+|–+|--+|" + _NUMBER.pattern + r"%?")
_QUARTER_SECTION = re.compile(r"^\([一二三四五六七八九十]+\)|^[一二三四五六七八九十]+、")
_QUARTER_UNIT = re.compile(r"(?:金额)?单位\s*:\s*(?:人民币)?(亿元|万元|千元|元)(?!/股)")
_DETACHED_UNIT = re.compile(r"\((?:人民币)?(?:亿元|万元|千元|元)\)")
_RESTATED_COMPARATIVE = re.compile(r"(?:上年同期|上期发生额|20\d{2}年度?)\s*\((?:经重述|重述后|调整后)\)")


def _quarter_row(lines: list[str], index: int) -> tuple[re.Match[str], str, int] | None:
    """识别统计表的完整或换行指标名，保留后续数字及说明列。"""
    row = lines[index].strip()
    if match := _LABEL.match(row):
        tail = row[match.end():]
        if match[2] is None and index + 1 < len(lines):
            unit = lines[index + 1].strip()
            if _DETACHED_UNIT.fullmatch(unit) and (with_unit := _LABEL.match(match[1] + unit)):
                return with_unit, tail, 2
        return match, tail, 1
    split = re.split(r"\s{2,}", row, maxsplit=1)
    if len(split) != 2 or index + 1 >= len(lines):
        return None
    prefix, remainder = split
    second = lines[index + 1].strip()
    for label in _LABELS:
        if label.startswith(prefix) and prefix != label and second.startswith(label[len(prefix):]):
            combined = prefix + second
            if match := _LABEL.match(combined):
                return match, f"{remainder} {combined[match.end():]}", 2
    return None


def _quarter_summary(pages: list[list[str]], month: int) -> dict[ReviewBasis, dict[str, Any]]:
    """按季报主要指标表的列序识别统计期间，跳过空值和其他财务口径。"""
    values: dict[ReviewBasis, dict[str, Any]] = {"cumulative": {}, "quarter": {}}
    summary_open = False
    unit: str | None = None
    header = ""
    for page, lines in enumerate(pages, 1):
        for index, raw in enumerate(lines):
            line = "".join(raw.split())
            if re.search(r"主要会计数据(?:和|及|、)财务指标$", line):
                summary_open = True
                continue
            if not summary_open:
                continue
            if _QUARTER_SECTION.match(line) or "本报告期末" in line:
                return values
            if _FOREIGN_BASIS.search(raw):
                return {"cumulative": {}, "quarter": {}}
            if match := _QUARTER_UNIT.search(raw):
                unit = match[1]
            if (row := _quarter_row(lines, index)) is None:
                header = (header + line)[-240:]
                continue
            if "本报告期" not in header or (month == 9 and "年初至报告期末" not in header):
                continue
            name, tail, _ = row
            scale_name = name[2] or unit
            if not scale_name:
                continue
            metric = _LABELS[name[1]]
            scale = _SCALE[scale_name]
            common = {"unit": "元", "source_unit": scale_name, "page": page, "label": name[1]}
            if month == 3:
                if columns := _columns(tail, scale):
                    current, prior, yoy = columns
                    values["quarter"][metric] = values["cumulative"][metric] = {
                        **common, "current": str(current), "prior": str(prior), "change": str(current - prior),
                        "yoy_pct": str(yoy) if yoy is not None else None,
                    }
                continue
            cells = _QUARTER_CELL.findall(tail)
            if len(cells) != 4 or _QUARTER_CELL.sub("", tail).strip():
                continue
            for metrics, amount, rate in ((values["quarter"], cells[0], cells[1]), (values["cumulative"], cells[2], cells[3])):
                if not _NUMBER.fullmatch(amount):
                    continue
                current = Decimal(amount.replace(",", "")) * scale
                yoy = rate.rstrip("%")
                metrics[metric] = {**common, "current": str(current), "prior": None, "change": None,
                                   "yoy_pct": yoy if _NUMBER.fullmatch(yoy) else None}
    return values


def _quarter_explanations(pages: list[list[str]], values: dict[ReviewBasis, dict[str, Any]],
                          period: date, basis: ReviewBasis) -> list[dict[str, Any]]:
    """仅引用季报变动原因表中能够核对指标、同比和统计期间的说明。"""
    explanations: dict[str, dict[str, Any]] = {}
    section_open = False
    reason_column = False
    table_period: ReviewBasis | None = None
    for page, lines in enumerate(pages, 1):
        for index, raw in enumerate(lines):
            line = "".join(raw.split())
            if re.search(r"主要会计数据(?:和|及|、)?财务指标发生变动.*原因", line):
                section_open = True
                reason_column = False
                continue
            if not section_open:
                continue
            if _QUARTER_SECTION.match(line):
                return list(explanations.values())
            if re.search(r"主要原因|变动原因|重大变化说明", line):
                reason_column = True
                table_period = "cumulative" if re.search(r"年初至|1[-—至]9月|前三季度", line) else None
                if period.month == 9 and "本报告期" in line and table_period is None:
                    table_period = "quarter"
                continue
            if not reason_column or (row := _quarter_row(lines, index)) is None:
                continue
            name, tail, consumed = row
            metric = _LABELS[name[1]]
            item = values[basis].get(metric)
            if not item or metric in explanations or item["yoy_pct"] is None:
                continue
            rate = Decimal(item["yoy_pct"])
            rate_pattern = _NUMBER.pattern + r"\s*%" if "%" in tail else _NUMBER.pattern
            hit = next((match for match in re.finditer(rate_pattern, tail)
                        if Decimal(match[0].strip().rstrip("%").replace(",", "")) == rate), None)
            if not hit or (table_period is not None and period.month == 9 and table_period != basis):
                continue
            if period.month == 9 and table_period is None:
                another = values["quarter" if basis == "cumulative" else "cumulative"].get(metric, {})
                if another.get("yoy_pct") is not None and Decimal(another["yoy_pct"]) == rate:
                    continue
            # 数值列在前，跨行表格也可能将首句排在披露同比之前。
            prefix = tail[:hit.start()].strip()
            description = (prefix if re.search(r"[\u3400-\u9fff]", prefix) else "") + tail[hit.end():].strip()
            following = lines[index + consumed] if index + consumed < len(lines) else ""
            if description and not description.endswith(("。", "；", ";")) and re.fullmatch(r"\s{16,}[\u3400-\u9fff、，。（）]{4,40}", following):
                description += following.strip()
            if len(re.findall(r"[\u3400-\u9fff]", description)) >= 4:
                explanations[metric] = {"metric": metric, "page": page, "text": f"{name[1]}：{description.rstrip('。；;')}"[:220]}
    return list(explanations.values())


def extract_quarter_review(pages: list[str], period: date, basis: ReviewBasis) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """用季报同版原文交付季度或累计口径及其可核验的变动说明。"""
    from client.services.stock_indicator_statements import statement_values

    lines = [[normalize("NFKC", line).replace("−", "-") for line in page.splitlines() if line.strip()]
             for page in pages]
    values = _quarter_summary(lines, period.month)
    if period.month == 9 and basis == "cumulative":
        summary = values[basis]
        for metric, statement in statement_values(pages, period.isoformat(), quarterly_flows=True).items():
            if metric not in METRIC_NAMES:
                continue
            current, prior = Decimal(statement["current"]), Decimal(statement["prior"])
            reported = summary.get(metric)
            if reported and Decimal(reported["current"]) != current:
                continue
            derived = (current / prior - 1) * 100 if prior > 0 else None
            if reported and reported["yoy_pct"] is not None and derived is not None:
                if abs(derived - Decimal(reported["yoy_pct"])) > Decimal("0.011"):
                    continue
            summary[metric] = {**(reported or statement), "prior": str(prior), "change": str(current - prior),
                               "prior_page": statement["page"],
                               "yoy_pct": reported["yoy_pct"] if reported else
                               (format(derived, ".2f") if derived is not None else None)}
    return values[basis], _quarter_explanations(lines, values, period, basis)


def _split_quarter_reasons(pages: list[str], period: date) -> list[dict[str, Any]]:
    """只引用句首明确标明所问单季的指标变动原因。"""
    name = "第二季度" if period.month == 6 else "第四季度"
    prefix = re.compile(rf"^(?:{period.year}年)?{name}(?:内)?\s*[,，:]\s*(?:公司)?")
    reasons: dict[str, dict[str, Any]] = {}
    for page, text in enumerate(pages, 1):
        for raw in text.splitlines():
            line = _normalized(raw)
            clause = prefix.sub("", line)
            if clause == line:
                continue
            for label, key in _LABELS.items():
                tail = clause.removeprefix(label)
                if (key not in reasons and tail != clause and re.match(r"同比|较上年同期|比上年同期", tail)
                        and _CAUSE.search(tail)):
                    sentence = re.split(r"[。；;]", line, maxsplit=1)[0]
                    reasons[key] = {"metric": key, "page": page, "text": sentence[:220]}
    return list(reasons.values())


def _segments(raw: bytes, filing: dict[str, Any], dimension: Dimension, url: str, digest: str) -> dict[str, Any]:
    """把同一份 PDF 交给 Spec 128 已核验的分部表解析及收入增量计算。"""
    from client.services.operating_indicator_contract import OperatingGroup
    from client.services.operating_indicator_math import build_result
    from client.services.operating_indicators import _ADMITTED
    from client.services.operating_report_pdf import _page_texts, _prior_comparability, parse_operating_pages

    if dimension not in _ADMITTED.get((filing["symbol"], filing["report_period"]), set()):
        return {"reason": "该公司、报告期及分部维度尚未核验。"}
    pages = _page_texts(raw)
    tables = parse_operating_pages(pages, filing)
    group = OperatingGroup(symbol=filing["symbol"], report_period=filing["report_period"],
                           dimension=dimension, include_total=True, metrics=["revenue_change_amount"])
    data = build_result(group, 0, filing, {"tables": tables, "currency": "CNY",
                                          "prior_comparability": _prior_comparability(pages),
                                          "original_url": url, "document_hash": digest})
    return {key: data[key] for key in ("reference_revenue", "revenue_changes", "status", "reason") if key in data}


def _load_review(filing: dict[str, Any], *, cutoff: datetime, local_only: bool,
                 dimension: Dimension | None, basis: ReviewBasis = "cumulative") -> dict[str, Any]:
    """使用同版同统计期间的缓存，或解析对应正式原文。"""
    period = date.fromisoformat(filing["report_period"])
    quarterly = period.month in {3, 9}
    split_quarter = basis == "quarter" and period.month in {6, 12}
    schema = 6 if split_quarter else 4 if quarterly else 2
    kind = ("rev_quarter" if basis == "quarter" and period.month != 3 else
            f"rev_{dimension}" if dimension else "review")
    try:
        archived = _read_archived_report(filing, cutoff if local_only else None, kind=kind)
    except (MySQLError, ValueError):
        if local_only:
            raise
        archived = None
    if archived and (archived.get("evidence_schema") == schema or
                     (local_only and quarterly and archived.get("evidence_schema") == 3)):
        return archived
    if local_only:
        raise MarketReadError("financial_review_not_archived")
    reason = "financial_review_original_unavailable"
    mirrors = filing.get("mirrors") or []
    searched_mirrors = bool(mirrors)
    urls = list(dict.fromkeys([filing["url"], *mirrors]))
    attempted: list[dict[str, Any]] = []
    for url in urls:
        try:
            raw = _read_document(url, filing["symbol"])
            reader = PdfReader(BytesIO(raw))
            pages = [reader.pages[index].extract_text(extraction_mode="layout") for index in range(min(len(reader.pages), 60))]
            _document_identity(pages, filing, require_admitted_issuer=False)
        except (MarketReadError, PdfReadError, OSError, ValueError, IndexError) as exc:
            reason = exc.reason if isinstance(exc, MarketReadError) else "financial_review_document_invalid"
            attempted.append({"url": url, "status": "unavailable", "reason": reason})
            if url == urls[-1] and not searched_mirrors:
                searched_mirrors = True
                urls.extend(candidate for candidate in _discover_mirrors(filing, attempted) if candidate not in urls)
            continue
        if quarterly:
            metrics, explanations = extract_quarter_review(pages, period, basis)
        else:
            metrics, explanations = extract_review(pages, period)
        digest = sha256(raw).hexdigest()
        base = {"evidence_schema": schema, "document_hash": digest, "original_url": url, "metrics": metrics,
                "explanations": explanations, "gaps": []}
        if quarterly or split_quarter:
            base["comparative_restated"] = any(_RESTATED_COMPARATIVE.search(normalize("NFKC", page))
                                                for page in pages[:16])
        if split_quarter:
            from client.services.stock_indicator_single_quarter import extract_single_quarter_columns

            base["quarter_metrics"] = extract_single_quarter_columns(pages, period.month // 3)
            base["quarter_explanations"] = _split_quarter_reasons(pages, period)
        result = dict(base)
        if dimension:
            try:
                result["segments"] = _segments(raw, filing, dimension, url, digest)
            except (MarketReadError, PdfiumError, OSError, ValueError):
                result["segments"] = {"reason": "同版原文的所问分部数据尚未核验。"}
        try:
            archived_at = _save_evidence(filing, kind, result).isoformat()
            if dimension:
                _save_evidence(filing, "review", base)
            result["archived_at"] = archived_at
        except (MySQLError, ValueError):
            result["archive_unavailable"] = True
        return {**result, "attempts": [*attempted, {"url": url, "status": "ok"}]}
    raise MarketReadError(reason)


def _related_review(filing: dict[str, Any] | None, cutoff: datetime, local_only: bool,
                    basis: ReviewBasis) -> dict[str, Any] | None:
    """只读取截止前锁定的无冲突报告，配对证据缺失时由调用方说明。"""
    if filing is None or filing.get("conflict"):
        return None
    try:
        return _load_review(filing, cutoff=cutoff, local_only=local_only, dimension=None, basis=basis)
    except (MySQLError, MarketReadError, ValueError):
        return None


def _amount_difference(end: Mapping[str, Any], start: Mapping[str, Any],
                       column: Literal["current", "prior"]) -> Decimal | None:
    """只相减同金额单位并且已核实的累计原值。"""
    if (end.get("unit") == start.get("unit") == "元" and
            end.get(column) is not None and start.get(column) is not None):
        return Decimal(end[column]) - Decimal(start[column])
    return None


def _quarter_ref(filing: Mapping[str, Any], evidence: Mapping[str, Any],
                  row: Mapping[str, Any], label: str) -> dict[str, Any]:
    """定位原文列，并留下用于复算的未舍入输入。"""
    return {"url": evidence["original_url"], "page": row["page"], "label": label,
            "report_period": filing["report_period"], "report_version": filing.get("report_version"),
            "published_at": filing.get("published_at") or filing["date"],
            "document_hash": evidence.get("document_hash"), "current": row["current"], "prior": row.get("prior")}


def _read_split_quarter(filing: dict[str, Any], filings: dict[str, dict[str, Any]], evidence: dict[str, Any],
                        fields: Sequence[str], cutoff: datetime, local_only: bool) -> dict[str, Any]:
    """优先交付明确单季列，累计差额逐指标核对相邻报告和重述证据。"""
    from client.services.stock_indicator_quarter_revision import quarter_revision_evidence

    year = int(filing["report_period"][:4])
    suffix = filing["report_period"][5:]
    start_filing = filings.get(f"{year}-{'03-31' if suffix == '06-30' else '09-30'}")
    start_evidence = _related_review(start_filing, cutoff, local_only, "cumulative")
    end_metrics = evidence["metrics"]
    start_metrics = (start_evidence or {}).get("metrics", {})
    direct = evidence.get("quarter_metrics", {})
    comparable = (quarter_revision_evidence(filing, start_filing, end_metrics, start_metrics, cutoff,
                                            local_only=local_only)
                  if start_filing is not None and start_evidence is not None else {})
    prior_filing = filings.get(f"{year - 1}-{suffix}")
    prior_evidence = (_related_review(prior_filing, cutoff, local_only, "quarter")
                      if any(field in direct and field in comparable for field in fields) else None)
    prior_direct = (prior_evidence or {}).get("quarter_metrics", {})
    metrics: dict[str, Any] = {}
    gaps: list[str] = []
    for key in fields:
        end, start = end_metrics.get(key, {}), start_metrics.get(key, {})
        reported: dict[str, Any] | None = direct.get(key)
        paired = key in comparable and start_filing is not None and start_evidence is not None
        calculated = _amount_difference(end, start, "current") if paired else None
        if reported is None and calculated is None:
            if start_evidence is None:
                gaps.append(f"{METRIC_NAMES[key]}缺少截止时可用于配对的前一期报告。")
            elif not paired:
                gaps.append(f"{METRIC_NAMES[key]}两期累计值的更正口径未核实。")
            continue
        current = Decimal(reported["current"]) if reported else calculated
        assert current is not None
        prior = _amount_difference(end, start, "prior") if paired else None
        if reported and calculated is not None and current != calculated:
            prior = None
        source: dict[str, Any] = reported or end
        refs: list[dict[str, Any]] = []
        if reported:
            refs.append(_quarter_ref(filing, evidence, reported, "本期单季原文"))
        previous = prior_direct.get(key)
        if (prior is not None and previous and previous["unit"] == "元" and
                Decimal(previous["current"]) == prior and prior_filing is not None and prior_evidence is not None):
            refs.append(_quarter_ref(prior_filing, prior_evidence, previous, "上年同期单季原文"))
        elif prior is not None and (previous or evidence.get("comparative_restated") or
                                   (start_evidence or {}).get("comparative_restated")):
            prior = None
        if paired and (reported is None or (prior is not None and len(refs) == 1)):
            assert start_filing is not None and start_evidence is not None
            refs.extend((_quarter_ref(filing, evidence, end, "期末累计原值"),
                         _quarter_ref(start_filing, start_evidence, start, "前一期累计原值")))
            refs.extend(comparable[key])
        metrics[key] = {**source, "current": format(current, "f"),
                        "prior": format(prior, "f") if prior is not None else None,
                        "change": format(current - prior, "f") if prior is not None else None,
                        "yoy_pct": format((current / prior - 1) * 100, ".2f") if prior is not None and prior > 0 else None,
                        "derivation": "disclosed_quarter" if reported else "cumulative_difference", "evidence": refs}
    return {**evidence, "metrics": metrics, "explanations": evidence.get("quarter_explanations", []), "gaps": gaps}


def read_report_review(group: IndicatorGroup, symbol: str, cutoff: datetime, local_only: bool) -> dict[str, Any]:
    """按可见报告版本和所问统计期间，分项交付数字、说明及缺口。"""
    from client.services.stock_indicators import gap

    query = group.time
    details: dict[str, Any] = {"report_period": query.end_date, "known_at": cutoff.isoformat()}
    if query.mode not in {"latest", "report_period", "last_n_reports"} or query.n not in {None, 1}:
        return gap("财报解读一次按各证券核对一期财报。", "unsupported", **details)
    if group.report_scope not in {None, "合并", "合并报表", "consolidated"}:
        return gap("该报表范围暂缺可核实的解读依据。", "unsupported", **details)
    start = date.fromisoformat(query.end_date) if query.end_date else None
    basis = group.report_basis or "cumulative"
    fields = tuple(group.report_metrics or METRIC_NAMES)
    try:
        suffix = _PERIODS.get(query.report_type or "", "")
        requested = query.end_date[5:] if query.end_date else suffix
        keywords = (("季度报告",) if requested in {"03-31", "09-30"}
                    else ("年度报告",) if requested and basis != "quarter" else ("年度报告", "季度报告"))
        sources = OperatingSources()
        filings = select_filings(sources.list_filings(
            symbol, cutoff, local_only=local_only, historical=bool(group.known_at), start=start, keywords=keywords), cutoff)
        period = query.end_date or max((day for day in filings if day.endswith(suffix)), default=None)
        filing = filings.get(period or "")
        details["report_period"] = period
        if not filing or not period:
            return gap("截至所问时点未核到已公开的对应报告。", **details)
        if filing.get("conflict"):
            return gap("所问时点存在多个报告版本，披露先后尚未核验。", **details)
        quarterly = period[5:] in {"03-31", "09-30"}
        split_quarter = basis == "quarter" and not quarterly
        evidence = _load_review(filing, cutoff=cutoff, local_only=local_only,
                                dimension=None if quarterly or split_quarter else group.report_dimension, basis=basis)
        if split_quarter:
            evidence = _read_split_quarter(filing, filings, evidence, fields, cutoff, local_only)
    except (MySQLError, MarketReadError, ValueError):
        reason = "本地尚无该版本的原文解读证据。" if local_only else "对应版本的正式报告原文或目录暂未核验。"
        return gap(reason, **details)
    metrics = {key: evidence["metrics"][key] for key in fields if key in evidence["metrics"]}
    explanations = [item for item in evidence["explanations"] if item["metric"] in metrics]
    missing = [f"未核到{METRIC_NAMES[key]}的同口径数值。" for key in fields if key not in metrics]
    if period[5:] == "09-30" and basis == "quarter" and "operating_cashflow" in fields and "operating_cashflow" not in metrics:
        missing = [note for note in missing if "经营活动现金流量净额" not in note]
        missing.append("未核到单季经营活动现金流量净额。")
    missing_prior = [METRIC_NAMES[key] for key, item in metrics.items() if item.get("prior") is None]
    if missing_prior:
        missing.append("未核到上年同期原值：" + "、".join(missing_prior) + "。")
    if not explanations and not group.report_metrics:
        missing.append("报告中该统计期间的具体变动说明尚未核验。")
    if group.report_dimension:
        if quarterly or split_quarter:
            missing.append("该统计期间的分部营业收入增量尚未核验。")
        elif segment_reason := (evidence.get("segments") or {}).get("reason"):
            missing.append(segment_reason)
    gaps = [*evidence.get("gaps", []), *missing]
    if split_quarter and not metrics:
        return gap(" ".join(gaps), evidence_ref=evidence["original_url"], **details)
    result = {key: value for key, value in evidence.items() if key not in {"quarter_metrics", "quarter_explanations"}}
    return {"status": "partial" if gaps else "ok",
            "value": {**result, "metrics": metrics, "explanations": explanations, "gaps": gaps,
                      "report": filing, "report_basis": basis}, "reason": " ".join(gaps),
            "source": "正式定期报告", "evidence_ref": evidence["original_url"],
            "published_at": filing.get("published_at") or filing["date"], **details}
