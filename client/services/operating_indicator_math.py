"""在已锁定的报告版本内匹配分项、复算指标并判定同口径比较。"""
from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from itertools import product
from typing import Any

from client.services.operating_indicator_contract import NAMES, Dimension, OperatingGroup


_ROW_PERIOD_FIELDS = {
    "revenue": "本期营业收入", "cost": "本期营业成本", "prior_revenue": "上年同期营业收入",
    "prior_cost": "上年同期营业成本", "total_revenue": "同口径营业收入总额",
    "prior_total_revenue": "上年同期同口径营业收入总额", "prior_gross_margin_pct": "上年同期毛利率",
}
_CURRENCY_UNITS = {"CNY": "元", "HKD": "港元", "USD": "美元"}
_SCALE = {"元": 1, "千元": 1000, "万元": 10000, "百万元": 1000000, "亿元": 100000000}


@dataclass(frozen=True)
class _Number:
    """一个数值及其披露精度和出处。"""

    value: Decimal | None
    evidence: list[dict[str, Any]]
    quantum: Decimal = Decimal(0)

    def reference(self) -> dict[str, Any]:
        """序列化为可随公式返回的原始数字引用。"""
        return {"value": _decimal_string(self.value), "evidence": self.evidence}


def _decimal_string(value: Decimal | None) -> str | None:
    return format(value.copy_abs() if value.is_zero() else value, "f") if value is not None else None


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip().replace(",", "").replace("−", "-").replace("－", "-").removesuffix("%"))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _unit(metric: str, currency: str | None) -> str | None:
    if metric.endswith("_pp"):
        return "百分点"
    if metric.endswith("_pct"):
        return "%"
    return _CURRENCY_UNITS.get(currency or "", currency)


def _precision(raw: dict[str, Any], value: Decimal | None, table: dict[str, Any], metric: str) -> Decimal:
    original = _decimal(raw.get("raw_value", raw.get("value")))
    if metric.endswith(("_pct", "_pp")):
        shown = original if original is not None else value
        return Decimal(1).scaleb(int(shown.as_tuple().exponent)) if shown is not None else Decimal(0)
    unit = str(raw.get("raw_unit", raw.get("unit", ""))).removeprefix("人民币")
    scale = _decimal(raw.get("scale")) or Decimal(_SCALE.get(unit, 0)) or _decimal(table.get("amount_scale"))
    if original is not None and scale is not None:
        return Decimal(1).scaleb(int(original.as_tuple().exponent)) * scale
    return scale or Decimal(0)


def _read_number(filing: dict[str, Any], table: dict[str, Any], row: dict[str, Any], field: str,
                 currency: str | None) -> _Number:
    """读取已核验的原字段，并保留源表显示的数值、单位和页码。"""
    value = _decimal(row.get(field))
    raw = (row.get("raw_fields") or {}).get(field) or {}
    if not isinstance(raw, dict):
        raw = {"value": raw}
    sources = row.get("sources") or row.get("evidence") or []
    if isinstance(sources, dict):
        sources = sources.get(field, []) if "source" not in sources else [sources]
    if isinstance(sources, dict):
        sources = [sources]
    if field not in row and not sources and not raw:
        return _Number(None, [])
    base = {
        "source": raw.get("source") or filing.get("source") or "定期报告原文", "url": raw.get("url") or filing.get("url"),
        "page": raw.get("page") or row.get("page") or table.get("page"), "table": raw.get("table") or table.get("table"),
        "source_field": raw.get("source_field") or _ROW_PERIOD_FIELDS.get(field) or NAMES.get(field) or field,
        "raw_value": raw.get("raw_value", raw.get("value", row.get(field))),
        "raw_unit": raw.get("raw_unit", raw.get("unit", _unit(field, currency))),
        "document_hash": raw.get("document_hash") or filing.get("document_hash"),
    }
    evidence = [{**base, **source} for source in sources if isinstance(source, dict)] or [base]
    structured = row.get("structured_evidence") or {}
    if field in structured.get("fields", {}):
        original = structured.get("raw_fields", {}).get(field, {})
        evidence.append({
            "source": structured.get("source"), "url": structured.get("url"), "table": "供应商主营构成",
            "source_field": original.get("source_field") or NAMES.get(field) or field,
            "raw_value": original.get("value", structured["fields"][field]),
            "raw_unit": original.get("unit", _unit(field, currency)), "item": structured.get("item"),
            "fetched_at": structured.get("fetched_at"), "document_hash": filing.get("document_hash"),
        })
    return _Number(value, evidence, _precision(raw, value, table, field))


def aggregate_status(statuses: list[str]) -> str:
    """按数值查询的已核验结果和缺口汇总组内或整体状态。"""
    distinct = set(statuses)
    if len(distinct) == 1:
        return statuses[0]
    if distinct and distinct <= {"ok", "not_applicable"}:
        return "ok"
    if distinct & {"ok", "not_applicable", "partial"}:
        return "partial"
    return "unavailable"


def _result(field: str, value: Decimal | None, currency: str | None, *, reason: str | None = None,
            status: str | None = None, inputs: dict[str, _Number] | None = None, formula: str | None = None,
            **details: Any) -> dict[str, Any]:
    numbers = inputs or {}
    evidence = [entry for number in numbers.values() for entry in number.evidence]
    return {
        "status": status or ("ok" if value is not None else "unavailable"), "value": _decimal_string(value),
        "unit": _unit(field, currency), "currency": currency, "reason": reason, "evidence": evidence,
        **({"formula": formula, "inputs": {key: number.reference() for key, number in numbers.items()}} if formula else {}),
        **details,
    }


def _amount(field: str, number: _Number, currency: str | None) -> dict[str, Any]:
    return _result(field, number.value, currency, inputs={field: number},
                   reason="原表未核验到该字段" if number.value is None else None)


def _difference(field: str, first_key: str, first: _Number, second_key: str, second: _Number,
                currency: str | None, formula: str) -> dict[str, Any]:
    value = first.value - second.value if first.value is not None and second.value is not None else None
    return _result(field, value, currency, inputs={first_key: first, second_key: second}, formula=formula,
                   reason="缺少对应的同口径计算输入" if value is None else None)


def _rounding_explains(reported: _Number, calculated: Decimal, numbers: list[_Number], denominators: tuple[int, ...],
                       calculate: Callable[..., Decimal]) -> bool:
    """按原表百分比位数和金额的实际显示精度判断变动是否可解释。"""
    value = reported.value
    if value is None or calculated.quantize(reported.quantum, rounding=ROUND_HALF_UP) == value:
        return True
    spans = [(n.value - n.quantum / 2, n.value + n.quantum / 2) for n in numbers if n.value is not None]
    if all(low == high for low, high in spans) or any(spans[index][0] <= 0 for index in denominators):
        return False
    bounds = [calculate(*values) for values in product(*spans)]
    return min(bounds) - reported.quantum / 2 <= value <= max(bounds) + reported.quantum / 2


def _ratio(field: str, currency: str | None, inputs: dict[str, _Number], denominators: tuple[int, ...],
           calculate: Callable[..., Decimal], formula: str, reported: _Number, *, require_inputs: bool = False,
           **details: Any) -> dict[str, Any]:
    numbers = list(inputs.values())
    values = [number.value for number in numbers]
    amounts = [value for value in values if value is not None]
    evidence = {**inputs, "原表读数": reported}
    common = {"formula": formula, "inputs": evidence, **details}
    if any(value <= 0 for value in (values[index] for index in denominators) if value is not None):
        return _result(field, None, currency, status="not_applicable", reason="原表已核实计算分母不为正", **common)
    if len(amounts) == len(values):
        calculated = calculate(*amounts)
        checks: dict[str, Any] = {"reported_value": _decimal_string(reported.value), "calculated_value": _decimal_string(calculated)}
        if not _rounding_explains(reported, calculated, numbers, denominators, calculate):
            return _result(field, None, currency, reason="原表百分比与复算值超出源表舍入范围", **checks, **common)
        value = reported.value if reported.value is not None else calculated
        return _result(field, value, currency, method="recalculated", **checks, **common)
    if reported.value is not None and not require_inputs:
        return _result(field, reported.value, currency, method="reported", **common)
    return _result(field, None, currency, reason="缺少同口径的原表读数或计算输入", **common)


def _margin(revenue: Decimal, cost: Decimal) -> Decimal:
    return (revenue - cost) / revenue * 100


def _normal(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _same_filters(left: dict[Dimension, str], right: dict[Dimension, str]) -> bool:
    return left.keys() == right.keys() and all(_normal(value) == _normal(right[key]) for key, value in left.items())


def _row_filters(table: dict[str, Any], row: dict[str, Any]) -> dict[Dimension, str]:
    return {**(table.get("filters") or {}), **(row.get("filters") or {})}


def _matches(item: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    name = _normal(item)
    labels = [(_normal(row["item"]), row) for row in rows]
    exact = [row for label, row in labels if label == name]
    names = {label for label, _ in labels}
    # 有正式表内相反分类时，简称“酒类”指向“酒类产品”，排除“非酒类产品”。
    return exact or [row for label, row in labels if name in label and not (
        label.startswith("非" + name) and label[1:] in names
    )]


def _table_rows(group: OperatingGroup, table: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in table["rows"] if _same_filters(group.filters, _row_filters(table, row))]


def _select_table(group: OperatingGroup, tables: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """固定唯一原表；先匹配披露范围，再判断原表是否承载交叉维度。"""
    candidates = [table for table in tables if table["dimension"] == group.dimension]
    if group.revenue_scope == "reported":
        primary = [table for table in candidates if table.get("primary") or table["scope"] == "reported"]
        if primary and not group.filters:
            candidates = primary
        elif primary:
            scopes = {table["scope"] for table in primary}
            candidates = [table for table in candidates if table["scope"] in scopes]
    else:
        candidates = [table for table in candidates if table["scope"] == group.revenue_scope]
    if len(candidates) > 1:
        matching = [table for table in candidates if _table_rows(group, table) and (
            not group.items or all(_matches(item, _table_rows(group, table)) for item in group.items))]
        candidates = matching or candidates
    return (candidates[0], []) if len(candidates) == 1 else (None, candidates)


def _denominator_owner(group: OperatingGroup, table: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    if not group.filters:
        return table
    for record in (row, table):
        filters = record.get("denominator_filters", record.get("filters") if record is table else None)
        if filters and _same_filters(group.filters, filters) and "total_revenue" in record:
            return record
    return {}


def _gross_margin_change(numbers: dict[str, _Number], currency: str | None) -> dict[str, Any]:
    field = "gross_margin_yoy_pp"
    keys = ("revenue", "cost", "prior_revenue", "prior_cost")
    inputs = {key: numbers[key] for key in keys}
    reported = numbers[field]
    formula = "本期同口径毛利率 − 上年同期同口径毛利率"
    current = _ratio("gross_margin_pct", currency, {key: numbers[key] for key in keys[:2]}, (0,), _margin,
                     "(收入 − 成本) / 收入 × 100", numbers["gross_margin_pct"])
    prior = _ratio("gross_margin_pct", currency, {key: numbers[key] for key in keys[2:]}, (0,), _margin,
                   "(上年同期收入 − 上年同期成本) / 上年同期收入 × 100", numbers["prior_gross_margin_pct"])
    margins_detail = {"current_margin_value": current["value"], "current_margin_evidence": current["evidence"],
                      "prior_margin_value": prior["value"], "prior_margin_evidence": prior["evidence"]}
    if any(number.value is None for number in inputs.values()) and current["status"] == prior["status"] == "ok":
        margins = {key: _Number(_decimal(result.get("calculated_value") or result["value"]), result["evidence"],
                                numbers[key].quantum if result["method"] == "reported" else Decimal(0))
                   for key, result in (("gross_margin_pct", current), ("prior_gross_margin_pct", prior))}
        return _ratio(field, currency, margins, (), lambda first, second: first - second, formula, reported, **margins_detail)
    return _ratio(field, currency, inputs, (0, 2), lambda revenue, cost, prior, prior_cost: _margin(revenue, cost) -
                  _margin(prior, prior_cost), formula, reported, **margins_detail)


def _row_metrics(group: OperatingGroup, filing: dict[str, Any], table: dict[str, Any], row: dict[str, Any],
                 currency: str | None) -> dict[str, dict[str, Any]]:
    numbers = {field: _read_number(filing, table, row, field, currency) for field in (
        "revenue", "cost", "prior_revenue", "prior_cost", "gross_margin_pct", "revenue_share_pct", "revenue_yoy_pct",
        "gross_margin_yoy_pp", "prior_gross_margin_pct",
    )}
    revenue, cost, prior = (numbers[field] for field in ("revenue", "cost", "prior_revenue"))
    metrics = {}
    for field in group.metrics:
        if field in {"revenue", "cost"}:
            metrics[field] = _amount(field, numbers[field], currency)
        elif field == "gross_profit":
            metrics[field] = _difference(field, "revenue", revenue, "cost", cost, currency, "本期营业收入 − 本期营业成本")
        elif field == "revenue_change_amount":
            metrics[field] = _difference(field, "revenue", revenue, "prior_revenue", prior, currency,
                                         "本期营业收入 − 上年同期同口径营业收入")
        elif field == "gross_margin_pct":
            metrics[field] = _ratio(field, currency, {"revenue": revenue, "cost": cost}, (0,), _margin,
                                    "(营业收入 − 营业成本) / 营业收入 × 100", numbers[field],
                                    numerator=_difference("gross_profit", "revenue", revenue, "cost", cost, currency, "收入 − 成本"),
                                    denominator=_amount("revenue", revenue, currency))
        elif field == "revenue_yoy_pct":
            metrics[field] = _ratio(field, currency, {"revenue": revenue, "prior_revenue": prior}, (1,),
                                    lambda current, base: (current / base - 1) * 100,
                                    "(本期营业收入 / 上年同期同口径营业收入 − 1) × 100", numbers[field],
                                    numerator=_difference("revenue_change_amount", "revenue", revenue, "prior_revenue", prior,
                                                          currency, "本期营业收入 − 上年同期同口径营业收入"),
                                    denominator=_amount("prior_revenue", prior, currency))
        elif field == "revenue_share_pct":
            owner = _denominator_owner(group, table, row)
            total = _read_number(filing, table, owner, "total_revenue", currency)
            denominator = {**_amount("total_revenue", total, currency), "scope": table["scope"],
                           "type": owner.get("denominator_type") or "revenue_total", "filters": group.filters}
            metrics[field] = _ratio(field, currency, {"revenue": revenue, "total_revenue": total}, (1,),
                                    lambda current, base: current / base * 100, "分项营业收入 / 同口径营业收入总额 × 100",
                                    numbers[field], require_inputs=True, numerator=_amount("revenue", revenue, currency),
                                    denominator=denominator)
        elif field == "gross_margin_yoy_pp":
            metrics[field] = _gross_margin_change(numbers, currency)
        else:
            metrics[field] = _result(field, None, currency, status="unsupported", reason="首版没有该指标")
    return metrics


def _subtotal(table_rows: list[dict[str, Any]], row: dict[str, Any]) -> bool:
    return bool(row.get("is_subtotal") or row.get("is_total")) or any(child.get("parent") == row["item"] for child in table_rows)


def _sum_changes(entries: list[tuple[dict[str, Any], _Number, _Number, Decimal]], currency: str | None,
                 formula: str) -> dict[str, Any]:
    inputs = {}
    for row, now, before, _ in entries:
        item = f"{row['parent']} / {row['item']}" if row.get("parent") else row["item"]
        inputs[f"{item} 本期"] = now
        inputs[f"{item} 上年同期"] = before
    return _result("revenue_change_amount", sum((change for _, _, _, change in entries), Decimal(0)), currency,
                   formula=formula, inputs=inputs)


def _reconcile(filing: dict[str, Any], table: dict[str, Any], rows: list[dict[str, Any]], currency: str | None,
               total: _Number, prior: _Number, selected: set[tuple[str, str | None]]) -> dict[str, Any]:
    """对账只使用完整同层叶子，源表精度同时约束当前期间和同比期间。"""
    leaves = [row for row in rows if not _subtotal(rows, row)]
    reconciled: dict[str, Any] = {"reconciled": False, "leaf_count": len(leaves)}
    if not table.get("complete") or not leaves or total.value is None or prior.value is None:
        return reconciled
    current = [_read_number(filing, table, row, "revenue", currency) for row in leaves]
    previous = [_read_number(filing, table, row, "prior_revenue", currency) for row in leaves]
    current_values = [number.value for number in current if number.value is not None]
    previous_values = [number.value for number in previous if number.value is not None]
    if len(current_values) != len(leaves) or len(previous_values) != len(leaves):
        return reconciled
    current_gap = sum(current_values, Decimal(0)) - total.value
    previous_gap = sum(previous_values, Decimal(0)) - prior.value
    current_tolerance = (sum(number.quantum for number in current) + total.quantum) / 2
    previous_tolerance = (sum(number.quantum for number in previous) + prior.quantum) / 2
    reconciled.update(current_gap=_decimal_string(current_gap), prior_gap=_decimal_string(previous_gap),
                      current_tolerance=_decimal_string(current_tolerance), prior_tolerance=_decimal_string(previous_tolerance))
    if abs(current_gap) <= current_tolerance and abs(previous_gap) <= previous_tolerance:
        entries = [(row, now, before, amount - base) for row, now, before, amount, base in
                   zip(leaves, current, previous, current_values, previous_values)]
        decreasing = [entry for entry in entries if entry[3] < 0]
        reconciled.update(reconciled=True, decreasing_revenue_change=_sum_changes(
            decreasing, currency, "同一维度两期已核齐叶子中，收入减少分项的增减额之和"))
        identities = {(row["item"], row.get("parent")) for row in leaves}
        if selected and selected < identities:
            remainder = [entry for entry in entries if (entry[0]["item"], entry[0].get("parent")) not in selected]
            reconciled.update(remaining_items=[entry[0]["item"] for entry in remainder], remaining_revenue_change=_sum_changes(
                remainder, currency, "同一维度两期已核齐叶子中，所问业务以外分项的营业收入增减额之和"))
    return reconciled


def _reference_revenue(group: OperatingGroup, filing: dict[str, Any], table: dict[str, Any] | None,
                       currency: str | None, period: str | None, rows: list[dict[str, Any]], total: _Number) -> dict[str, Any]:
    """返回同一披露范围的两个公司级基数、差值和对账覆盖。"""
    scope = table["scope"] if table else group.revenue_scope
    table = table or {}
    owner = _denominator_owner(group, table, {})
    prior = _read_number(filing, table, owner, "prior_total_revenue", currency)
    prior_period = f"{int(period[:4]) - 1:04d}{period[4:]}" if period else None
    selected = {(row["item"], row.get("parent")) for row in rows} if group.items and not any(row.get("reason") for row in rows) else set()
    return {
        "scope": scope, "filters": group.filters,
        "revenue": {**_amount("total_revenue", total, currency), "report_period": period},
        "prior_revenue": {**_amount("prior_total_revenue", prior, currency), "report_period": prior_period},
        "revenue_change_amount": {**_difference("revenue_change_amount", "total_revenue", total, "prior_total_revenue", prior,
                                                currency, "本期同口径营业收入总额 − 上年同期同口径营业收入总额"),
                                  "report_period": period, "prior_report_period": prior_period},
        **({"reconciliation": _reconcile(filing, table, _table_rows(group, table), currency, total, prior, selected)}
           if table and not group.filters else {}),
    }


def _missing_row(group: OperatingGroup, name: str, currency: str | None, reason: str) -> dict[str, Any]:
    metrics = {field: _result(field, None, currency, reason=reason) if field in NAMES else
               _result(field, None, currency, status="unsupported", reason="首版没有该指标") for field in group.metrics}
    return {"item": name, "requested_item": name, "parent": None, "is_subtotal": False, "filters": group.filters,
            "status": aggregate_status([item["status"] for item in metrics.values()]), "reason": reason, "metrics": metrics}


def _build_result(group: OperatingGroup, request_index: int, filing: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    period = filing.get("report_period") or group.report_period
    currency = report.get("currency")
    table, ambiguous = _select_table(group, report.get("tables", []))
    published = filing.get("published_at")
    timestamp = (published or filing.get("date"))
    if isinstance(timestamp, date):
        timestamp = timestamp.isoformat()
    precision = filing.get("time_precision") or filing.get("published_at_precision") or (
        "datetime" if published and len(str(timestamp)) > 10 else "date")
    evidence_filing = {**filing, "url": report.get("original_url") or report.get("document_url") or filing.get("url"),
                       "document_hash": report.get("document_hash")}
    scope = table["scope"] if table else group.revenue_scope
    owner = _denominator_owner(group, table or {}, {})
    scope_total = _read_number(evidence_filing, table or {}, owner, "total_revenue", currency)
    scope_revenue = None if scope_total.value is None else {
        **_amount("total_revenue", scope_total, currency), "scope": scope, "report_period": period, "filters": group.filters,
    }
    result = {
        "request_index": request_index, "symbol": filing.get("symbol") or group.symbol, "report_period": period,
        "report_type": filing.get("report_type") or ("annual" if period and period.endswith("12-31") else "semiannual"),
        "published_at": timestamp, "published_at_precision": precision, "time_precision": precision,
        "report_title": filing.get("title"), "report_url": filing.get("url"),
        "report_version": filing.get("report_version") or filing.get("version") or report.get("document_hash"),
        "document_hash": report.get("document_hash"),
        "dimension": group.dimension, "filters": group.filters, "revenue_scope": scope, "scope_revenue": scope_revenue,
        "requested_items": group.items or [], "requested_metrics": group.metrics, "currency": currency,
        "attempts": report.get("attempts", []),
    }
    reasons = []
    rows = []
    if not table:
        reason = "多个披露表符合请求，请明确经营披露范围或原表" if ambiguous else "此报告版本缺少所问经营维度和披露范围的原表"
        reasons.append(reason)
        if ambiguous:
            result["needs_clarification"] = True
            result["table_options"] = [{"scope": entry["scope"], "table": entry.get("table"), "page": entry.get("page")}
                                       for entry in ambiguous]
        rows = [_missing_row(group, name, currency, reason) for name in group.items or []]
    else:
        actual_rows = _table_rows(group, table)
        choices = [(name, _matches(name, actual_rows)) for name in group.items] if group.items else [
            (None, [row]) for row in actual_rows]
        result["table"] = table.get("table")
        result["table_page"] = table.get("page")
        for name, matches in choices:
            if len(matches) == 1:
                original = matches[0]
                metrics = _row_metrics(group, evidence_filing, table, original, currency)
                rows.append({"item": original["item"], "requested_item": name, "parent": original.get("parent"),
                             "is_subtotal": _subtotal(actual_rows, original), "filters": _row_filters(table, original),
                             "comparison_key": original.get("comparison_key"), "metrics": metrics,
                             "status": aggregate_status([metric["status"] for metric in metrics.values()])})
            else:
                reason = "分项简称或原名命中多行，请明确原表分项" if matches else (
                    "原表未核验到同时满足全部交叉限定的分项" if group.filters else "原表未核验到所问分项")
                if matches:
                    result["needs_clarification"] = True
                reasons.append(reason)
                rows.append(_missing_row(group, name or "", currency, reason))
        if not rows:
            reasons.append("原表未核验到同时满足全部交叉限定的分项" if group.filters else "原表没有已核验分项")
        if not group.items and not table.get("complete"):
            reasons.append("已核验部分披露行，整表行清单或层级未核齐")
    statuses = [row["status"] for row in rows]
    if not rows or (table and not group.items and not table.get("complete")):
        statuses.append("unavailable")
    if group.include_total:
        reference = _reference_revenue(group, evidence_filing, table, currency, period, rows, scope_total)
        result["reference_revenue"] = reference
        statuses.extend(reference[field]["status"] for field in ("revenue", "prior_revenue", "revenue_change_amount"))
    if "revenue_change_amount" in group.metrics:
        changes = [{"item": row["item"], **row["metrics"]["revenue_change_amount"]} for row in rows
                   if row["metrics"]["revenue_change_amount"]["status"] == "ok" and not row["is_subtotal"]]
        result["revenue_changes"] = sorted(changes, key=lambda item: Decimal(item["value"]), reverse=True)
    return {**result, "status": aggregate_status(statuses), "reason": "；".join(dict.fromkeys(reasons)) or None, "rows": rows}


def build_result(group: OperatingGroup, request_index: int, filing: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """在同版已核验原表内生成分项、指标、证据及明确缺口。"""
    with localcontext() as context:
        context.prec = 50
        return _build_result(group, request_index, filing, report)


def _comparison_basis(left: dict[str, Any], right: dict[str, Any], lrow: dict[str, Any], rrow: dict[str, Any]) -> str | None:
    """跨报告使用经核验的业务映射；同一原表身份可直接确认同一业务行。"""
    if (not left.get("report_period") or left["report_period"] != right.get("report_period") or
            left.get("report_type") != right.get("report_type")):
        return "报告期或累计长度未对齐"
    if (left.get("dimension") != right.get("dimension") or left.get("revenue_scope") != right.get("revenue_scope") or
            not _same_filters(left.get("filters", {}), right.get("filters", {})) or
            lrow.get("is_subtotal") != rrow.get("is_subtotal")):
        return "披露范围、维度、层级或交叉限定未对齐"
    left_version = left.get("document_hash") or left.get("report_version")
    right_version = right.get("document_hash") or right.get("report_version")
    same_source_row = (
        left.get("symbol") == right.get("symbol")
        and left_version is not None and left_version == right_version
        and left.get("table") is not None and left["table"] == right.get("table") and left.get("table_page") == right.get("table_page")
        and lrow.get("item") == rrow.get("item") and lrow.get("parent") == rrow.get("parent")
    )
    if not same_source_row and not (lrow.get("comparison_key") and lrow["comparison_key"] == rrow.get("comparison_key")):
        return "尚无正式披露或核验映射证明两侧业务边界一致"
    return None


def _side(group: dict[str, Any], row: dict[str, Any], metric: str) -> dict[str, Any]:
    fact = row.get("metrics", {}).get(metric, {})
    requested = group.get("requested_items") or []
    return {
        "symbol": group.get("symbol"), "report_period": group.get("report_period"), "revenue_scope": group.get("revenue_scope"),
        "item": row.get("item") or (requested[0] if len(requested) == 1 else None), "parent": row.get("parent"),
        "value": fact.get("value"), "unit": fact.get("unit"), "currency": fact.get("currency"),
        "status": fact.get("status") or "unavailable", "reason": fact.get("reason") or group.get("reason"),
        "evidence": fact.get("evidence", []), "denominator": fact.get("denominator"),
        "calculated_value": fact.get("calculated_value"),
    }


def _compare_metric(field: str, left: dict[str, Any], right: dict[str, Any], reason: str | None) -> dict[str, Any]:
    lvalue = _decimal(left["value"]) if left["status"] == "ok" else None
    rvalue = _decimal(right["value"]) if right["status"] == "ok" else None
    difference = None
    unit = None
    if lvalue is None or rvalue is None:
        status, reason = "insufficient", "至少一侧缺少该指标的已核验数值"
    else:
        ratio = field.endswith(("_pct", "_pp"))
        if not reason and not ratio and (not left["currency"] or left["currency"] != right["currency"]):
            reason = "金额币种未对齐"
        if not reason and field == "revenue_share_pct":
            ld, rd = left["denominator"] or {}, right["denominator"] or {}
            if (ld.get("status") != "ok" or rd.get("status") != "ok" or not ld.get("type") or ld["type"] != rd.get("type")
                    or not ld.get("scope") or ld["scope"] != rd.get("scope")
                    or not _same_filters(ld.get("filters", {}), rd.get("filters", {}))):
                reason = "收入占比的分母范围或类型未对齐"
        status = "parallel_only" if reason else "comparable"
        if not reason:
            lcalculated = _decimal(left["calculated_value"])
            rcalculated = _decimal(right["calculated_value"])
            lvalue = lcalculated if lcalculated is not None else lvalue
            rvalue = rcalculated if rcalculated is not None else rvalue
            left["comparison_value"] = _decimal_string(lvalue)
            right["comparison_value"] = _decimal_string(rvalue)
            difference = _decimal_string(lvalue - rvalue)
            unit = "百分点" if ratio else left["unit"]
    return {"status": status, "left": left, "right": right, "difference": difference, "unit": unit, "reason": reason}


def compare_results(left: dict[str, Any], right: dict[str, Any], pair: list[int]) -> dict[str, Any]:
    """独立逐指标判定可比性，只在两侧证据对齐时按左减右。"""
    lrow: dict[str, Any] = next(iter(left.get("rows", [])), {})
    rrow: dict[str, Any] = next(iter(right.get("rows", [])), {})
    lmetrics = left.get("requested_metrics") or list(lrow.get("metrics", {}))
    rmetrics = set(right.get("requested_metrics") or rrow.get("metrics", {}))
    reason = _comparison_basis(left, right, lrow, rrow)
    with localcontext() as context:
        context.prec = 50
        metrics = {field: _compare_metric(field, _side(left, lrow, field), _side(right, rrow, field), reason)
                   for field in lmetrics if field in rmetrics}
    statuses = {metric["status"] for metric in metrics.values()}
    status = next(iter(statuses)) if len(statuses) == 1 else "mixed" if statuses else "insufficient"
    return {"requests": pair, "status": status, "metrics": metrics}
