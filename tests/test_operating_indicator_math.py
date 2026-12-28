"""核对分部经营的请求契约、原值复算和比较门槛。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from client.services.operating_indicator_contract import OperatingGroup, OperatingIndicatorInput
from client.services.operating_indicator_math import aggregate_status, build_result, compare_results


def _group(**overrides: Any) -> OperatingGroup:
    return OperatingGroup.model_validate({
        "symbol": "600519.SH", "report_period": "2025-12-31", "dimension": "product",
        "items": ["茅台酒"], "metrics": ["revenue"], **overrides,
    })


def _filing(symbol: str = "600519.SH") -> dict[str, Any]:
    return {"symbol": symbol, "report_period": "2025-12-31", "date": "2026-04-17",
            "title": "2025 年年度报告", "url": "https://example.com/report.pdf"}


def _table(rows: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return {"scope": "main_business", "dimension": "product", "primary": True, "page": 10,
            "table": "主营业务分产品情况", "complete": True, "rows": rows, **overrides}


def _report(*tables: dict[str, Any], currency: str = "CNY") -> dict[str, Any]:
    return {"document_hash": "verified-report", "currency": currency, "tables": list(tables), "attempts": []}


def test_contract_validates_period_end_and_comparison_pairs() -> None:
    draft = _group().model_dump()
    valid = {"requests": [draft, draft], "comparisons": [[0, 1]]}
    invalid = [
        {"requests": [draft, draft], "comparisons": [[0, 0]]},
        {"requests": [draft, draft], "comparisons": [[False, 1]]},
        {"requests": [draft, draft], "comparisons": [[0, 2]]},
        {"requests": [draft, {**draft, "items": None}], "comparisons": [[0, 1]]},
        {"requests": [draft, {**draft, "metrics": ["cost"]}], "comparisons": [[0, 1]]},
    ]

    assert OperatingIndicatorInput.model_validate(valid).comparisons == [[0, 1]]
    assert _group(report_period="2025-09-30", report_type="quarterly").report_period == "2025-09-30"
    assert _group(symbol="00700.HK").symbol == "00700.HK"
    assert _group(known_at="2026-04-18").known_at == "2026-04-18"
    assert _group(known_at="2026-04-17T21:00:00+08:00").known_at == "2026-04-17T21:00:00+08:00"
    for payload in invalid:
        with pytest.raises(ValidationError):
            OperatingIndicatorInput.model_validate(payload)
    for overrides in ({"known_at": "2026-04-17T21:00:00"}, {"report_period": "2025-02-28"},
                      {"report_period": "2025-06-30", "report_type": "annual"},
                      {"filters": {"product": "茅台酒"}}, {"items": [" "]}):
        with pytest.raises(ValidationError):
            _group(**overrides)


def test_reported_main_business_and_explicit_consolidated_stay_separate() -> None:
    main = _table([{"item": "茅台酒", "revenue": "146499906480.49", "cost": "9484757825.54",
                    "gross_margin_pct": "93.53"}], total_revenue="168774585187.65")
    consolidated = _table([{"item": "茅台酒", "revenue": "146499906480.49"}], primary=False,
                          scope="consolidated_operating_revenue", page=107,
                          total_revenue="168838102514.79")
    report = _report(main, consolidated)
    report["original_url"] = "https://example.com/report-mirror.pdf"
    group = _group(metrics=["revenue", "cost", "gross_profit", "gross_margin_pct", "revenue_share_pct"],
                   include_total=True)

    actual = build_result(group, 0, _filing(), report)
    alternative = build_result(_group(revenue_scope="consolidated_operating_revenue"), 1, _filing(), report)
    metrics = actual["rows"][0]["metrics"]
    comparison = compare_results(actual, alternative, [0, 1])

    assert actual["revenue_scope"] == "main_business"
    assert metrics["gross_profit"]["value"] == "137015148654.95"
    assert metrics["gross_margin_pct"]["value"] == "93.53"
    assert metrics["revenue_share_pct"]["denominator"]["value"] == "168774585187.65"
    assert metrics["cost"]["evidence"][0]["page"] == 10
    assert metrics["cost"]["evidence"][0]["url"] == report["original_url"]
    assert actual["report_url"] == _filing()["url"]
    assert actual["reference_revenue"]["revenue"]["value"] == "168774585187.65"
    assert alternative["rows"][0]["metrics"]["revenue"]["evidence"][0]["page"] == 107
    assert alternative["scope_revenue"]["value"] == "168838102514.79"
    assert alternative["scope_revenue"]["evidence"][0]["page"] == 107
    assert alternative["status"] == "ok" and "reference_revenue" not in alternative
    assert comparison["metrics"]["revenue"]["status"] == "parallel_only"


def test_row_ambiguity_missing_cross_and_complete_hierarchy() -> None:
    table = _table([
        {"item": "酒类产品", "revenue": "120", "is_subtotal": True},
        {"item": "优质酒", "parent": "酒类产品", "revenue": "100"},
        {"item": "其他酒", "parent": "酒类产品", "revenue": "20"},
    ])

    actual = build_result(_group(items=None), 0, _filing(), _report(table))
    ambiguous = build_result(_group(items=["酒"]), 0, _filing(), _report(table))
    cross = build_result(_group(items=["优质酒"], filters={"region": "国外", "channel": "直销"}),
                         0, _filing(), _report(table))
    incomplete = build_result(_group(items=None), 0, _filing(), _report({**table, "complete": False}))
    duplicate_scopes = build_result(_group(items=["优质酒"]), 0, _filing(),
                                    _report(table, {**table, "table": "另一张主营表"}))

    assert [(row["item"], row["parent"], row["is_subtotal"]) for row in actual["rows"]] == [
        ("酒类产品", None, True), ("优质酒", "酒类产品", False), ("其他酒", "酒类产品", False),
    ]
    assert ambiguous["rows"][0]["metrics"]["revenue"]["status"] == "unavailable"
    assert cross["rows"][0]["metrics"]["revenue"]["value"] is None
    assert cross["status"] == "unavailable"
    assert incomplete["status"] == "partial"
    assert incomplete["scope_revenue"] is None
    assert duplicate_scopes["status"] == "unavailable"


def test_abbreviated_product_does_not_include_opposite_disclosed_category() -> None:
    report = _report(_table([{"item": "酒类产品", "revenue": "120"}, {"item": "非酒类产品", "revenue": "40"}]))

    wine = build_result(_group(items=["酒类"]), 0, _filing(), report)
    other = build_result(_group(items=["非酒类"]), 1, _filing(), report)

    assert wine["status"] == other["status"] == "ok"
    assert wine["rows"][0]["item"] == "酒类产品"
    assert other["rows"][0]["item"] == "非酒类产品"


def test_cross_segment_share_requires_denominator_covering_exact_filters() -> None:
    filters = {"region": "国外", "channel": "直销"}
    item = {"item": "茅台酒", "revenue": "24", "filters": filters}
    primary = _table([item], total_revenue="100")
    cross_table = _table([item], total_revenue="60", denominator_filters=filters)
    group = _group(filters=filters, metrics=["revenue", "revenue_share_pct"])

    incomplete = build_result(group, 0, _filing(), _report(primary))
    complete = build_result(group, 0, _filing(), _report(cross_table))

    assert incomplete["status"] == "partial"
    assert incomplete["rows"][0]["metrics"]["revenue_share_pct"]["denominator"]["value"] is None
    share = complete["rows"][0]["metrics"]["revenue_share_pct"]
    assert Decimal(share["value"]) == 40
    assert share["numerator"]["value"] == "24"
    assert share["denominator"]["filters"] == filters


def test_conflicting_percentage_retains_verified_amounts_and_zero_is_not_a_gap() -> None:
    table = _table([
        {"item": "甲", "revenue": "100.00", "cost": "0", "gross_margin_pct": "80.00"},
        {"item": "乙", "revenue": "0", "cost": "50", "gross_margin_pct": "—", "prior_revenue": "0"},
        {"item": "丙", "revenue": "40", "cost": "—", "gross_margin_pct": "35.12"},
    ])

    actual = build_result(_group(items=None, metrics=["revenue", "cost", "gross_profit", "gross_margin_pct",
                                                    "revenue_yoy_pct"]), 0, _filing(), _report(table))

    first, second, third = [r["metrics"] for r in actual["rows"]]
    assert actual["status"] == "partial"
    assert first["cost"]["value"] == "0"
    assert first["gross_profit"]["value"] == "100.00"
    assert first["gross_margin_pct"]["status"] == "unavailable"
    assert first["gross_margin_pct"]["reported_value"] == "80.00"
    assert Decimal(first["gross_margin_pct"]["calculated_value"]) == 100
    assert second["gross_profit"]["value"] == "-50"
    assert second["gross_margin_pct"]["status"] == second["revenue_yoy_pct"]["status"] == "not_applicable"
    assert third["gross_margin_pct"]["value"] == "35.12"
    assert third["cost"]["value"] is None


def test_prior_columns_and_rounded_leaf_totals() -> None:
    table = _table([
        {"item": "合计", "revenue": "100000", "prior_revenue": "90000", "is_subtotal": True},
        {"item": "甲", "parent": "合计", "revenue": "65000", "prior_revenue": "50000", "cost": "52000",
         "prior_cost": "37500", "revenue_yoy_pct": "30.00", "gross_margin_yoy_pp": "-5.00",
         "raw_fields": {"prior_cost": {"value": "37.5", "unit": "千元", "page": 17,
                                       "url": "https://example.com/prior.pdf", "document_hash": "prior-doc"}}},
        {"item": "乙", "parent": "合计", "revenue": "34000", "prior_revenue": "39000"},
    ], total_revenue="100000", prior_total_revenue="90000", amount_scale=1000)
    group = _group(items=None, metrics=["revenue_change_amount", "revenue_yoy_pct", "gross_margin_yoy_pp"],
                   include_total=True)

    actual = build_result(group, 0, _filing(), _report(table))
    selected = build_result(group.model_copy(update={"items": ["甲"]}), 0, _filing(), _report(table))
    reference = actual["reference_revenue"]
    metrics = actual["rows"][1]["metrics"]

    assert metrics["revenue_change_amount"]["value"] == "15000"
    assert metrics["revenue_yoy_pct"]["value"] == "30.00"
    assert metrics["gross_margin_yoy_pp"]["value"] == "-5.00"
    assert metrics["gross_margin_yoy_pp"]["prior_margin_value"] == "25.00"
    assert metrics["gross_margin_yoy_pp"]["current_margin_value"] == "20.0"
    assert metrics["gross_margin_yoy_pp"]["prior_margin_evidence"][-1]["url"] == "https://example.com/prior.pdf"
    assert reference["prior_revenue"]["report_period"] == "2024-12-31"
    assert reference["revenue_change_amount"]["value"] == "10000"
    assert reference["reconciliation"]["reconciled"] is True
    assert reference["reconciliation"]["decreasing_revenue_change"]["value"] == "-5000"
    selected_reconciliation = selected["reference_revenue"]["reconciliation"]
    assert selected_reconciliation["remaining_items"] == ["乙"]
    assert selected_reconciliation["remaining_revenue_change"]["value"] == "-5000"


def test_comparison_uses_verified_identity_and_missing_metrics_are_independent() -> None:
    group = _group(items=["储能"], metrics=["revenue", "revenue_share_pct", "cost"])
    left_table = _table([{"item": "储能电池系统", "revenue": "100", "comparison_key": "同口径储能"}],
                        total_revenue="1000")
    right_table = _table([{"item": "储能电池", "revenue": "20", "comparison_key": "同口径储能"}],
                         total_revenue="200")
    left = build_result(group, 0, _filing("300750.SZ"), _report(left_table))
    right = build_result(group, 1, _filing("300014.SZ"), _report(right_table))
    unverified_table = _table([{"item": "储能电池系统", "revenue": "80"}], total_revenue="1000")
    unverified = build_result(group, 1, _filing("300014.SZ"), _report(unverified_table))

    comparable = compare_results(left, right, [0, 1])["metrics"]
    parallel = compare_results(left, unverified, [0, 1])["metrics"]

    assert comparable["revenue"]["status"] == "comparable"
    assert comparable["revenue"]["difference"] == "80"
    assert comparable["revenue_share_pct"]["unit"] == "百分点"
    assert comparable["cost"]["status"] == "insufficient"
    assert parallel["revenue"]["status"] == "parallel_only"
    assert parallel["revenue_share_pct"]["status"] == "parallel_only"
    assert parallel["revenue"]["difference"] is None


@pytest.mark.parametrize(("states", "status"), [
    (["ok", "not_applicable"], "ok"), (["unavailable", "not_applicable"], "partial"),
    (["partial", "unsupported"], "partial"), (["unavailable", "unsupported"], "unavailable"),
    (["unsupported", "unsupported"], "unsupported"), (["not_applicable"], "not_applicable"),
])
def test_query_aggregate_status(states: list[str], status: str) -> None:
    assert aggregate_status(states) == status
