"""按正式披露的可见截止选择并比较 ETF 报告。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any
from unicodedata import normalize

from client.services.etf_disclosure_sources import (
    EtfDocument, EtfFiling, archive_etf_verified_document, filing_visible, find_etf_filings, find_etf_products,
    read_etf_filing,
)
from client.services.etf_holdings_contract import EtfField, EtfHoldingsInput, EtfReportType, EtfSelection
from client.services.etf_holdings_facts import parse_etf_fees, parse_etf_product, parse_etf_report
from client.services.market_quote_time import BEIJING

_REPORT_TYPES = {"annual": 0, "semiannual": 1, "quarter": 2}
_REPORT_FIELDS = frozenset({"holdings", "scale", "overlap", "industries"})
_PRODUCT_TYPES = frozenset({"fee_change", "product"})
_FEE_FIELDS = ("management_fee_pct", "custody_fee_pct")
_SECURITY = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)\Z")
_REPORT_KEYS = ("product", "net_assets", "holding_lists", "industries")
_DISPLAYABLE = {"holdings", "scale", "fees", "industries"}


@dataclass(frozen=True)
class SelectedReport:
    """保存本次所用报告的正式内容和仍待消解的版本冲突。"""

    filing: EtfFiling
    facts: dict[str, Any]
    evidence: dict[str, Any]
    ref: str | None
    conflicts: tuple[dict[str, Any], ...] = ()


def _now() -> datetime:
    return datetime.now(BEIJING)


def _same_values(value: Any) -> Any:
    """比较结构化业务数据，字段原文来源仍保留在最终采用的事实里。"""
    if isinstance(value, dict):
        return {key: _same_values(item) for key, item in value.items() if key not in {"evidence", "pages"}}
    if isinstance(value, (list, tuple)):
        return [_same_values(item) for item in value]
    return value


def _before(left: EtfFiling, right: EtfFiling) -> bool:
    """同日只有双方都具备可信公开时刻时才能断定先后。"""
    if left.disclosed_on != right.disclosed_on:
        return left.disclosed_on < right.disclosed_on
    return bool(left.published_at and right.published_at and left.published_at < right.published_at)


def _conflict_evidence(filing: EtfFiling, document: EtfDocument | None) -> dict[str, Any]:
    if document is not None:
        return document.evidence
    article = filing.article
    return {"source": article.source, "announcement_id": article.upstream_id, "url": article.url,
            "disclosure_date": article.disclosure_date.isoformat()}


def _parse_report(document: EtfDocument, symbol: str, end: date,
                  attempts: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        return parse_etf_report(document, symbol=symbol, report_end=end)
    except ValueError as error:
        attempts.append({"source": document.article.source, "kind": "report_fields", "status": "failed",
                         "reason": str(error), "symbol": symbol, "url": document.article.url})
        return {}


def _agreed_report(parsed: dict[str, Any], others: list[dict[str, Any]]) -> dict[str, Any]:
    """只采用跨公告原文取值一致的业务字段，分页信息沿用实际引用版本。"""
    agreed = {key: parsed[key] for key in _REPORT_KEYS if key in parsed and all(
        other and _same_values(other.get(key)) == _same_values(parsed[key]) for other in others
    )}
    if "product" not in agreed and parsed.get("product"):
        agreed["product"] = {key: value for key, value in parsed["product"].items() if all(
            _same_values(other.get("product", {}).get(key)) == _same_values(value) for other in others
        )}
    return agreed


def _read_parsed(filing: EtfFiling, symbol: str, end: date, options: dict[str, Any],
                 gaps: list[str], preferred: str | None) -> tuple[EtfFiling, EtfDocument | None, dict[str, Any]]:
    versions: list[EtfDocument] = []
    document = read_etf_filing(filing, **options, edition_candidates=versions, preferred_text_sha=preferred)
    if document is None:
        return filing, None, {}
    parsed = _parse_report(document, symbol, end, options["attempts"])
    if not versions or not parsed:
        return filing, document, parsed
    alternatives = [_parse_report(item, symbol, end, options["attempts"])
                    for item in versions if item.document_hash != document.document_hash]
    agreed = _agreed_report(parsed, alternatives)
    differences = [key for key in _REPORT_KEYS if parsed.get(key) != agreed.get(key)]
    verification = "field_partial" if differences else "field_match"
    evidence = {**document.evidence, "verification": verification, "checked_fields": list(agreed),
                "differing_fields": differences}
    receipt = {"source": document.article.source, "kind": "report_edition_fields", "status": verification,
               "symbol": symbol, "versions": [item.evidence for item in versions], "differing_fields": differences}
    options["attempts"].append(receipt)
    if differences:
        gaps.append(f"{symbol} 的 {end} 公告文件有待确认的字段，答复保留已核一致的部分。")
    reviewed = replace(document, evidence=evidence, verification=verification)
    if not differences and not archive_etf_verified_document(reviewed):
        options["attempts"].append({"source": "archive", "kind": "pdf_write", "status": "failed",
                                    "reason": "archive_unavailable", "symbol": symbol})
    return filing, reviewed, agreed


def _pick_report(rows: list[EtfFiling], *, symbol: str, end: date,
                 read: dict[str, Any], gaps: list[str], preferred: str | None) -> SelectedReport | None:
    """同一时点先选报告种类，再核对明确更正或日期无法排序的公告。"""
    kind = min(rows, key=lambda item: _REPORT_TYPES[item.kind]).kind
    editions = [row for row in rows if row.kind == kind]
    revisions = [row for row in editions if getattr(row, "revision", "original") != "original"
                 or re.search(r"更正后|修订后|更新后|修订稿", row.title)]
    editions = [row for row in editions if not any(_before(row, update) for update in revisions)]
    editions.sort(key=lambda row: (row.disclosed_on, row.published_at is not None,
                                   row.published_at.isoformat() if row.published_at else ""), reverse=True)
    options = [_read_parsed(row, symbol, end, read, gaps, preferred) for row in editions]
    chosen = next((option for option in options if option[2]), None)
    if chosen is None:
        label = {"quarter": "季报", "semiannual": "中期报告", "annual": "年报"}[kind]
        gaps.append(f"{symbol} 的 {end} {label}正文或所选版本暂未核实。")
        return None
    primary, document, parsed = chosen
    evidence = _conflict_evidence(primary, document)
    ref = document.text_sha256 if document is not None else None
    if len(options) == 1 or all(
        item is not None and item.text_sha256 == ref and candidate for _, item, candidate in options
    ):
        return SelectedReport(primary, parsed, evidence, ref)
    agreed = _agreed_report(parsed, [other for _, _, other in options])
    conflicts = tuple(_conflict_evidence(row, item) for row, item, _ in options)
    gaps.append(f"{symbol} 的 {end} 有待确认的公告版本，只列出各版能共同核实的字段。")
    return SelectedReport(primary, agreed, evidence, None, conflicts)


def _main_holdings(facts: dict[str, Any]) -> dict[str, Any] | None:
    tables = {table["scope"]: table for table in facts.get("holding_lists", ())}
    return tables.get("all") or tables.get("index")


def _usable(report: SelectedReport | None, fields: set[str]) -> bool:
    if report is None:
        return False
    data = report.facts
    return bool(("scale" not in fields or data.get("net_assets"))
                and (not fields.intersection({"holdings", "overlap"}) or _main_holdings(data))
                and ("industries" not in fields or data.get("industries")))


def _select_reports(request: EtfHoldingsInput, fields: set[str], grouped: dict[str, dict[date, list[EtfFiling]]],
                    read: dict[str, Any], gaps: list[str]) -> dict[str, SelectedReport | None]:
    """先从可见目录求共同期末，再有针对性地读取所需正文。"""
    resolved: dict[tuple[str, date], SelectedReport | None] = {}
    symbols = request.symbols

    def resolve(symbol: str, end: date | None) -> SelectedReport | None:
        if end is None or not (rows := grouped[symbol].get(end)):
            return None
        key = symbol, end
        if key not in resolved:
            resolved[key] = _pick_report(rows, symbol=symbol, end=end, read=read, gaps=gaps,
                                         preferred=(request.report_refs or {}).get(symbol))
        return resolved[key]

    if request.report_end:
        return {symbol: resolve(symbol, request.report_end) for symbol in symbols}
    newest = {symbol: max(grouped[symbol], default=None) for symbol in symbols}
    if len(symbols) == 2 and request.report_selection == "common":
        left, right = symbols
        common_days = sorted(grouped[left].keys() & grouped[right].keys(), reverse=True)
        for end in common_days:
            reports = {symbol: resolve(symbol, end) for symbol in symbols}
            if all(_usable(report, fields) for report in reports.values()):
                if newest[left] != end or newest[right] != end:
                    gaps.append(f"双方可对照的最近已核报告期末为 {end}，其他可见期末缺少同期可比原文。")
                return reports
        if not common_days:
            gaps.append("当前覆盖内未核到双方共同的可见报告期末。")
    return {symbol: resolve(symbol, newest[symbol]) for symbol in symbols}


def _agreed_fee_rates(choices: list[dict[str, Any]]) -> dict[str, Any]:
    """同组有效版本的年费率须能逐项对应。"""
    return {key: choices[0][key] for key in _FEE_FIELDS if choices[0].get(key) and all(
        item.get(key) and Decimal(item[key]["value"]) == Decimal(choices[0][key]["value"]) for item in choices
    )}


def _product_facts(rows: list[EtfFiling], *, symbol: str, want_fee: bool, want_index: bool,
                   read: dict[str, Any], gaps: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """利用有效的正式产品材料取证，费率调整以载明的生效日为准。"""
    product: dict[str, Any] = {}
    candidates: list[tuple[date, dict[str, Any]]] = []
    upcoming: list[dict[str, Any]] = []
    cutoff = read["known_at"].date()
    for row in sorted(rows, key=lambda item: item.disclosed_on, reverse=True):
        if row.kind == "product" and (product or not want_index) and (
            not want_fee or candidates and row.disclosed_on < max(day for day, _ in candidates)
        ):
            continue
        document = read_etf_filing(row, **read)
        if document is None:
            continue
        try:
            if want_index and not product and row.kind == "product":
                product = parse_etf_product(document, symbol=symbol)
            if not want_fee:
                if product:
                    break
                continue
            fees = parse_etf_fees(document, symbol=symbol)
        except ValueError as error:
            read["attempts"].append({"source": document.article.source, "kind": "product_fields",
                                     "status": "failed", "reason": str(error), "symbol": symbol,
                                     "url": document.article.url})
            continue
        for entry in fees:
            effective = entry.get("effective_on")
            applied = date.fromisoformat(effective) if effective else row.disclosed_on
            if applied > cutoff:
                upcoming.append(entry)
            elif any(entry.get(key) for key in _FEE_FIELDS):
                candidates.append((applied, entry))
    if not candidates:
        if not upcoming:
            return product, {}
        next_date = min(item["effective_on"] for item in upcoming)
        previous_rates = [{key: item.get("previous_" + key) for key in _FEE_FIELDS}
                          for item in upcoming if item["effective_on"] == next_date]
        return product, {**_agreed_fee_rates(previous_rates), "effective_on": None, "upcoming": upcoming}
    latest = max(day for day, _ in candidates)
    applicable = [item for day, item in candidates if day == latest]
    fees = _agreed_fee_rates(applicable)
    for change in upcoming:
        for key in tuple(fees):
            new_rate = (change.get(key) or {}).get("value")
            prior_rate = (change.get("previous_" + key) or {}).get("value")
            if new_rate is not None and new_rate != prior_rate and fees[key].get("value") == new_rate:
                if prior_rate is not None:
                    fees[key] = change["previous_" + key]
                else:
                    del fees[key]
    if len(fees) != len(_FEE_FIELDS):
        gaps.append(f"{symbol} 的部分合同年费率缺少一致的有效公告。")
    return product, {**fees, "effective_on": applicable[0].get("effective_on"),
                     **({"upcoming": upcoming} if upcoming else {})}


def _index_name_key(name: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", name))


def _identity(product: dict[str, Any], parsed: dict[str, Any], *, historical: bool) -> dict[str, Any]:
    """用期内原文提供历史指数名称，用交易所同名映射补充指数代码。"""
    name = (parsed.get("index_name") or {}).get("value")
    code = (parsed.get("index_code") or {}).get("value")
    evidence = (parsed.get("index_code") or parsed.get("index_name") or {}).get("evidence")
    official = product.get("index_name")
    if not name and not historical:
        name = official
    if not code and name and official and _index_name_key(name) == _index_name_key(official):
        code = product.get("index_code")
        if code:
            evidence = product.get("index_evidence") or product.get("evidence")
    return {
        "name": (parsed.get("name") or {}).get("value") or product.get("name"),
        "manager": (parsed.get("manager") or {}).get("value") or product.get("manager"),
        "exchange": (parsed.get("exchange") or {}).get("value") or product.get("exchange"),
        "product_evidence": (parsed.get("name") or {}).get("evidence") or product.get("evidence"),
        "index": {"name": name, "code": code, "evidence": evidence},
    }


def _security_rows(table: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = table["rows"]
    ids = Counter(row.get("symbol") for row in rows)
    return {row["symbol"]: row for row in rows
            if isinstance(row.get("symbol"), str) and _SECURITY.fullmatch(row["symbol"]) and ids[row["symbol"]] == 1}


def _valid_weights(table: dict[str, Any], rows: dict[str, dict[str, Any]]) -> bool:
    return (table.get("complete") is True and table.get("basis") == "fund_nav"
            and len(rows) == len(table["rows"]) and all(row.get("weight_pct") is not None for row in rows.values()))


def _table(table: dict[str, Any] | None) -> dict[str, Any] | None:
    if table is None:
        return None
    rows = _security_rows(table)
    total = (sum((Decimal(row["weight_pct"]) for row in rows.values()), Decimal(0))
             if _valid_weights(table, rows) else None)
    return {**table, "total_weight_pct": format(total, "f") if total is not None else None}


def _compare(request: EtfHoldingsInput, left: dict[str, Any], right: dict[str, Any], *, wants_overlap: bool,
             gaps: list[str]) -> dict[str, Any]:
    index_a, index_b = left["index"]["code"], right["index"]["code"]
    result: dict[str, Any] = {
        "left_symbol": left["symbol"], "right_symbol": right["symbol"],
        "same_index": index_a == index_b if index_a and index_b else None,
    }
    if not wants_overlap:
        return result
    date_a, date_b = left["report_end"], right["report_end"]
    left_table, right_table = left["holdings"], right["holdings"]
    result.update(report_end=date_a if date_a == date_b else None, common=[], common_count=None,
                  left_weight_pct=None, right_weight_pct=None, common_weight_pct=None,
                  estimated_total_yuan=None, full_portfolio_overlap_pct=None,
                  scope_left=(left_table or {}).get("scope"), scope_right=(right_table or {}).get("scope"))
    if not date_a or not date_b or date_a != date_b:
        result["reason"] = "different_report_periods" if date_a and date_b else "report_unavailable"
        gaps.append("双方需要同一期末的报告才能计算持仓重合。")
        return result
    if left_table is None or right_table is None:
        result["reason"] = "holdings_unavailable"
        gaps.append("其中一边的前十大持仓表暂未核实。")
        return result
    rows_a, rows_b = _security_rows(left_table), _security_rows(right_table)
    numeric = _valid_weights(left_table, rows_a) and _valid_weights(right_table, rows_b)
    can_estimate = request.amounts is not None and all(
        row.get("report_ref") is not None and
        (row["symbol"] not in (request.report_refs or {}) or request.report_refs[row["symbol"]] == row["report_ref"])
        for row in (left, right)
    )
    if request.amounts is not None and not can_estimate:
        gaps.append("追问所用报告版本暂未核对一致，共同重仓的金额留待确认。")
    common = [code for code in rows_a if code in rows_b]
    total_a, total_b, shared, total_yuan = (Decimal(0) for _ in range(4))
    for code in common:
        a, b = rows_a[code], rows_b[code]
        item = {"symbol": code, "name": a["name"], "left_weight_pct": a.get("weight_pct"),
                "right_weight_pct": b.get("weight_pct"), "left_evidence": a.get("evidence"),
                "right_evidence": b.get("evidence")}
        if numeric:
            weight_a, weight_b = Decimal(a["weight_pct"]), Decimal(b["weight_pct"])
            total_a += weight_a
            total_b += weight_b
            shared += min(weight_a, weight_b)
            if can_estimate and request.amounts is not None:
                estimate = (Decimal(request.amounts[left["symbol"]]) * weight_a
                            + Decimal(request.amounts[right["symbol"]]) * weight_b) / 100
                total_yuan += estimate
                item["estimated_yuan"] = format(estimate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        result["common"].append(item)
    if all(table.get("complete") and len(rows) == len(table["rows"])
           for table, rows in ((left_table, rows_a), (right_table, rows_b))):
        result["common_count"] = len(common)
    if numeric:
        result.update(left_weight_pct=format(total_a, "f"), right_weight_pct=format(total_b, "f"),
                      common_weight_pct=format(shared, "f"))
        if can_estimate:
            result["estimated_total_yuan"] = format(total_yuan.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
            result["amounts"] = request.amounts
    else:
        result["reason"] = "unverified_table_or_weight_basis"
        gaps.append("披露表有缺行或权重分母尚待核验，共同股票按已核实部分列出，比例和金额留缺。")
    return result


def query_etf_holdings_comparison(symbols: list[str], fields: list[EtfField] | None = None,
                                  known_at: str | None = None, report_end: str | None = None,
                                  report_selection: EtfSelection = "common",
                                  report_type: EtfReportType | None = None, amounts: dict[str, str] | None = None,
                                  *, local_only: bool = False, report_refs: dict[str, str] | None = None) -> dict[str, Any]:
    """查询场内股票 ETF 的公开资料，核算同期披露持仓的重合。"""
    try:
        request = EtfHoldingsInput(symbols=symbols, fields=fields, known_at=known_at, report_end=report_end,
                                   report_selection=report_selection, report_type=report_type, amounts=amounts,
                                   local_only=local_only, report_refs=report_refs)
    except (ValueError, TypeError):
        return {"status": "invalid_request", "reason_code": "etf_invalid_request",
                "error": "请核对 ETF 代码、公开截止、报告期和两只基金各自对应的金额。"}
    pair = len(request.symbols) == 2
    requested = set(request.fields or (["product", "holdings", "scale", "fees", "overlap"] if pair
                                        else ["product", "holdings"]))
    if request.amounts is not None:
        requested.add("overlap")
    cutoff, observe_current = request.cutoff(_now())
    source_scope = "local" if request.local_only else "auto"
    attempts: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    gaps: list[str] = []
    read = {"known_at": cutoff, "source_scope": source_scope, "observe_current": observe_current, "attempts": attempts}
    kinds = set(_REPORT_TYPES) if requested & _REPORT_FIELDS else set()
    want_fee = "fees" in requested
    want_index_document = bool({"product", "overlap"} & requested) and not kinds
    if want_index_document or want_fee:
        kinds.update(_PRODUCT_TYPES if want_fee else {"product"})
    if request.report_type:
        kinds.difference_update(set(_REPORT_TYPES) - {request.report_type})
    since = cutoff.date() - timedelta(days=550)
    if request.report_end:
        since = min(since, request.report_end)
    if want_fee or want_index_document:
        since = min(since, date(cutoff.year - 3, 1, 1))
    listings: dict[str, dict[str, Any]] = {}
    grouped: dict[str, dict[date, list[EtfFiling]]] = {symbol: defaultdict(list) for symbol in request.symbols}
    product_filings: dict[str, list[EtfFiling]] = {}
    for symbol in request.symbols:
        products = find_etf_products(symbol, source_scope=source_scope, known_at=cutoff)
        if not (identity := next((item for item in products if item.get("symbol") == symbol), None)):
            gaps.append(f"{symbol} 的境内股票 ETF 身份暂未核实。")
            continue
        listings[symbol] = identity
        directory = find_etf_filings(symbol, since, cutoff, source_scope=source_scope,
                                     observe_current=observe_current, kinds=frozenset(kinds))
        coverage.extend({"symbol": symbol, **item} for item in directory.coverage)
        attempts.extend({"symbol": symbol, **item} for item in directory.attempts)
        if not directory.complete:
            gaps.append(f"{symbol} 公告目录覆盖不完整，已列出当前核实的原文。")
        product_filings[symbol] = []
        for row in directory.filings:
            if row.kind not in kinds or not filing_visible(row, cutoff, observe_current=observe_current):
                continue
            if row.kind in _PRODUCT_TYPES:
                product_filings[symbol].append(row)
            elif row.report_end is not None and row.report_end <= cutoff.date():
                grouped[symbol][row.report_end].append(row)

    reports = _select_reports(request, requested, grouped, read, gaps) if requested & _REPORT_FIELDS else {}
    results: list[dict[str, Any]] = []
    for symbol in request.symbols:
        report = reports.get(symbol)
        facts = report.facts if report else {}
        product, fees = _product_facts(product_filings.get(symbol, []), symbol=symbol, want_fee=want_fee,
                                      want_index=want_index_document or bool(want_fee and not facts.get("product")),
                                      read=read, gaps=gaps)
        identity = _identity(listings.get(symbol, {}), facts.get("product") or product,
                             historical=not observe_current)
        if symbol in listings and ({"product", "overlap"} & requested) and not identity["index"]["code"]:
            gaps.append(f"{symbol} 当时适用的跟踪指数代码暂未核实。")
        if symbol in listings and requested & _REPORT_FIELDS and report is None:
            target = str(request.report_end) + " 的" if request.report_end else "所问范围的"
            gaps.append(f"{symbol} {target}正式定期报告暂未核实。")
        if want_fee and symbol in listings and any(not fees.get(key) for key in _FEE_FIELDS):
            gaps.append(f"{symbol} 的管理费或托管费缺少在截止时有效的正式证据。")
        holdings = _table(_main_holdings(facts)) if requested & {"holdings", "overlap"} else None
        active = next((table for table in facts.get("holding_lists", ()) if table["scope"] == "active"), None)
        scale = {"net_assets": facts["net_assets"]} if "scale" in requested and facts.get("net_assets") else None
        industries = facts.get("industries") if "industries" in requested else None
        for field, value, label in (("holdings", holdings, "前十大持仓"), ("scale", scale, "基金资产净值"),
                                    ("industries", industries, "原文行业分布")):
            if report and field in requested and not value:
                gaps.append(f"{symbol} {report.filing.report_end} 的{label}暂未核实。")
        if holdings and not holdings["complete"]:
            gaps.append(f"{symbol} 的前十大持仓表尚有未核实的明细。")
        results.append({"symbol": symbol, **identity,
                        "report_end": report.filing.report_end.isoformat() if report and report.filing.report_end else None,
                        "report_type": report.filing.kind if report else None,
                        "report_ref": report.ref if report else None, "report_evidence": report.evidence if report else None,
                        "conflicts": list(report.conflicts) if report else [],
                        "holdings": holdings, "active_holdings": _table(active) if "holdings" in requested else None,
                        "scale": scale, "fees": fees or None, "industries": industries})
    with localcontext() as arithmetic:
        arithmetic.prec = 48
        comparison = _compare(request, *results, wants_overlap="overlap" in requested, gaps=gaps) if pair else None
    useful = any(any(row[key] for key in _DISPLAYABLE)
                 or ("product" in requested and row["name"]) for row in results)
    return {"status": ("partial" if gaps else "ok") if useful else "unavailable", "known_at": cutoff.isoformat(),
            "results": results, "comparison": comparison, "coverage": coverage, "attempts": attempts,
            "gaps": list(dict.fromkeys(gaps))}
