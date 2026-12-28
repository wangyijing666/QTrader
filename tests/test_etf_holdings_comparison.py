"""ETF 对比的报告选择、同版锁定与金额计算契约。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import etf_holdings_comparison as etf
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING

A = "588000.SH"
B = "588080.SH"
C = "588410.SH"
Q3 = date(2026, 9, 30)
H1 = date(2026, 6, 30)
WINDOW = "2026-10-28"


def filing(symbol: str, end: date, published: date, *, suffix: str = "", kind: str | None = None,
           time_of_day: str | None = None) -> Any:
    """构造正式目录接口的测试记录。"""
    kind = kind or ("quarter" if end == Q3 else "semiannual")
    identity = f"{symbol}-{end}-{kind}-{published}{suffix}"
    stamp = datetime.fromisoformat(f"{published}T{time_of_day}+08:00") if time_of_day else None
    article = Disclosure("sse", identity, symbol, f"基金{kind}报告{suffix}", published, stamp,
                         f"https://www.sse.com.cn/{identity}.pdf")
    return SimpleNamespace(article=article, versions=(article,), symbol=symbol, title=article.title,
                           disclosed_on=published, published_at=stamp, report_end=end, kind=kind)


def facts(source: Any, stocks: list[tuple[str, str]], *, basis: str = "fund_nav",
          complete: bool = True, active: bool = False) -> dict[str, Any]:
    """提供带原始百分数及来源的结构化报告。"""
    evidence = {"url": source.article.url, "page": 11}
    return {"product": {"index_name": {"value": "科创50" if source.symbol != C else "双创AI"},
                        "index_code": {"value": "000688" if source.symbol != C else "932456"}},
            "net_assets": {"value": "76254321.06", "unit": "元", "evidence": evidence},
            "holding_lists": [{"scope": "index" if active else "all", "basis": basis, "complete": complete,
                               "evidence": evidence, "rows": [
                                   {"symbol": code, "name": code, "weight_pct": weight, "evidence": evidence}
                                   for code, weight in stocks]}] + (
                [{"scope": "active", "basis": "fund_nav", "complete": True, "evidence": evidence,
                  "rows": [{"symbol": "688999.SH", "name": "积极持仓", "weight_pct": "17.00"}]}]
                if active else []),
            "industries": []}


def setup_sources(monkeypatch: pytest.MonkeyPatch, records: list[tuple[Any, dict[str, Any] | None]],
                  *, complete: bool = True) -> list[str]:
    """隔离网络并保留本轮真正读过的文档。"""
    reads: list[str] = []
    monkeypatch.setattr(etf, "_now", lambda: datetime(2026, 12, 9, 16, tzinfo=BEIJING))

    def find(symbol: str, since: date, cutoff: datetime, **options: Any) -> Any:
        return SimpleNamespace(filings=tuple(row for row, _ in records if row.symbol == symbol),
                               attempts=[], coverage=[], complete=complete)

    def read(row: Any, known_at: datetime, **options: Any) -> Any:
        key = row.article.upstream_id
        reads.append(key)
        for filing_row, data in records:
            if filing_row.article.upstream_id == key and data is not None:
                return SimpleNamespace(article=row.article, evidence={"url": row.article.url,
                                       "disclosure_date": row.disclosed_on.isoformat()},
                                       text_sha256=key, data=data)
        return None

    def product(query: str, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"symbol": query, "name": query, "manager": "已核实管理人", "evidence": {"url": "official"}}]

    monkeypatch.setattr(etf, "find_etf_filings", find)
    monkeypatch.setattr(etf, "find_etf_products", product)
    monkeypatch.setattr(etf, "read_etf_filing", read)
    monkeypatch.setattr(etf, "parse_etf_report", lambda document, **kwargs: document.data)
    return reads


def test_overlap_uses_security_key_and_decimal_and_excludes_active(monkeypatch: pytest.MonkeyPatch) -> None:
    left = filing(A, Q3, date(2026, 10, 27))
    right = filing(C, Q3, date(2026, 10, 26))
    setup_sources(monkeypatch, [
        (left, facts(left, [("688256.SH", "9.61"), ("688008.SH", "7.56"), ("688041.SH", "6.87"),
                            ("688999.SH", "1.20")])),
        (right, facts(right, [("688008.SH", "10.17"), ("688041.SH", "9.78"), ("688256.SH", "9.04")],
                      active=True)),
    ])

    result = etf.query_etf_holdings_comparison(
        [A, C], fields=["overlap", "holdings"], known_at=WINDOW, amounts={A: "10000", C: "10000"})
    comparison = result["comparison"]
    assert result["status"] == "ok"
    assert comparison["same_index"] is False
    assert (comparison["scope_left"], comparison["scope_right"]) == ("all", "index")
    assert (comparison["common_count"], comparison["left_weight_pct"], comparison["right_weight_pct"]) == (
        3, "24.04", "28.99")
    assert comparison["common_weight_pct"] == "23.47"
    assert comparison["estimated_total_yuan"] == "5303.00"
    assert [row["estimated_yuan"] for row in comparison["common"]] == ["1865.00", "1773.00", "1665.00"]
    assert comparison["full_portfolio_overlap_pct"] is None
    assert result["results"][1]["active_holdings"]["rows"][0]["symbol"] == "688999.SH"


def test_latest_common_visible_period_before_reading_any_body(monkeypatch: pytest.MonkeyPatch) -> None:
    aq = filing(A, Q3, date(2026, 10, 27))
    cq = filing(C, Q3, date(2026, 10, 26))
    ah = filing(A, H1, date(2026, 8, 31))
    ch = filing(C, H1, date(2026, 8, 28))
    candidates = [(row, facts(row, [("688256.SH", "9.00")])) for row in (aq, cq, ah, ch)]
    reads = setup_sources(monkeypatch, candidates)

    intraday = etf.query_etf_holdings_comparison(
        [A, C], fields=["overlap"], known_at="2026-10-26T15:00:00+08:00", report_selection="individual_latest")
    assert {row["report_end"] for row in intraday["results"]} == {str(H1)}
    assert not any(str(Q3) in key for key in reads)

    reads.clear()
    end_of_day = etf.query_etf_holdings_comparison(
        [A, C], fields=["overlap"], known_at="2026-10-26", report_selection="individual_latest")
    assert [row["report_end"] for row in end_of_day["results"]] == [str(H1), str(Q3)]
    assert end_of_day["comparison"]["common_weight_pct"] is None
    assert end_of_day["comparison"]["reason"] == "different_report_periods"

    reads.clear()
    common = etf.query_etf_holdings_comparison([A, C], fields=["overlap"], known_at="2026-10-26")
    assert [row["report_end"] for row in common["results"]] == [str(H1), str(H1)]
    assert common["comparison"]["common_count"] == 1
    assert not any(str(Q3) in key for key in reads)


def test_equal_instant_publication_and_newer_same_period_editions(monkeypatch: pytest.MonkeyPatch) -> None:
    original = filing(A, H1, date(2026, 8, 31))
    edited = filing(A, H1, date(2026, 10, 25), suffix="（更正后）", time_of_day="15:00:00")
    old_quarter = filing(A, H1, date(2026, 7, 22), kind="quarter")
    rows = [(row, facts(row, [("688256.SH", weight)]))
            for row, weight in ((original, "9.00"), (edited, "8.97"), (old_quarter, "8.00"))]
    reads = setup_sources(monkeypatch, rows)

    before = etf.query_etf_holdings_comparison(
        [A], fields=["holdings"], known_at="2026-10-25T14:59:59+08:00", report_end=str(H1))
    assert before["results"][0]["holdings"]["total_weight_pct"] == "9.00"
    assert edited.article.upstream_id not in reads
    after = etf.query_etf_holdings_comparison(
        [A], fields=["holdings"], known_at="2026-10-25T15:00:00+08:00", report_end=str(H1))
    assert after["results"][0]["holdings"]["total_weight_pct"] == "8.97"
    assert old_quarter.article.upstream_id not in reads


def test_unordered_conflict_keeps_scale_without_reported_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    first = filing(A, Q3, date(2026, 10, 27))
    second = filing(A, Q3, date(2026, 10, 27), suffix="（修订后）")
    setup_sources(monkeypatch, [
        (first, facts(first, [("688256.SH", "2.00")])), (second, facts(second, [("688256.SH", "5.00")])),
    ])
    result = etf.query_etf_holdings_comparison([A], fields=["scale", "holdings"], known_at=WINDOW)
    assert result["status"] == "partial"
    assert result["results"][0]["scale"]["net_assets"]["value"] == "76254321.06"
    assert result["results"][0]["holdings"] is None
    assert any("版本" in gap for gap in result["gaps"])


def test_failed_latest_common_uses_earlier_common_unless_period_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    aq = filing(A, Q3, date(2026, 10, 27))
    cq = filing(C, Q3, date(2026, 10, 26))
    ah = filing(A, H1, date(2026, 8, 31))
    ch = filing(C, H1, date(2026, 8, 28))
    setup_sources(monkeypatch, [(aq, facts(aq, [("688008.SH", "3.00")])), (cq, None),
                                (ah, facts(ah, [("688256.SH", "9.00")])),
                                (ch, facts(ch, [("688256.SH", "10.00")]))])

    shifted = etf.query_etf_holdings_comparison([A, C], fields=["overlap"], known_at=WINDOW)
    assert {row["report_end"] for row in shifted["results"]} == {str(H1)}
    assert shifted["comparison"]["common_count"] == 1
    assert any(str(Q3) in gap for gap in shifted["gaps"])

    fixed = etf.query_etf_holdings_comparison([A, C], fields=["overlap"], known_at=WINDOW, report_end=str(Q3))
    assert fixed["results"][0]["report_end"] == str(Q3)
    assert fixed["results"][1]["holdings"] is None
    assert fixed["comparison"]["common_weight_pct"] is None


def test_pdf_layout_comparison_preserves_only_fields_proved_by_both() -> None:
    source = filing(A, H1, date(2026, 8, 31))
    exchange = facts(source, [("688256.SH", "9.61")])
    manager = facts(source, [("688256.SH", "9.61")])
    exchange["holding_lists"][0]["pages"] = [48]
    manager["holding_lists"][0]["pages"] = [44]

    layout_change = etf._agreed_report(exchange, [manager])
    assert layout_change["holding_lists"][0]["pages"] == [48]

    manager["holding_lists"][0]["rows"][0]["weight_pct"] = "5.01"
    amended_value = etf._agreed_report(exchange, [manager])
    assert "holding_lists" not in amended_value
    assert amended_value["net_assets"]["value"] == "76254321.06"


def test_formal_fee_adjustment_reuses_old_rates_until_effective(monkeypatch: pytest.MonkeyPatch) -> None:
    announcement = filing(A, H1, date(2024, 11, 19), kind="fee_change")
    setup_sources(monkeypatch, [(announcement, {"found": True})])
    rates = {
        "effective_on": "2024-11-20", "management_fee_pct": {"value": "0.15"},
        "custody_fee_pct": {"value": "0.05"}, "previous_management_fee_pct": {"value": "0.50"},
        "previous_custody_fee_pct": {"value": "0.10"},
    }
    monkeypatch.setattr(etf, "parse_etf_fees", lambda *args, **kwargs: [rates])
    before = etf.query_etf_holdings_comparison([A], ["fees"], "2024-11-19")["results"][0]["fees"]
    on_date = etf.query_etf_holdings_comparison([A], ["fees"], "2024-11-20")["results"][0]["fees"]
    assert before["management_fee_pct"]["value"] == "0.50"
    assert before["custody_fee_pct"]["value"] == "0.10"
    assert before["upcoming"][0]["effective_on"] == "2024-11-20"
    assert on_date["management_fee_pct"]["value"] == "0.15"
    assert on_date["custody_fee_pct"]["value"] == "0.05"


@pytest.mark.parametrize("basis,complete", [("other", True), ("fund_nav", False)])
def test_weight_basis_and_incomplete_tables_leave_ratios_missing(monkeypatch: pytest.MonkeyPatch,
                                                                 basis: str, complete: bool) -> None:
    a = filing(A, Q3, date(2026, 10, 27))
    b = filing(B, Q3, date(2026, 10, 27))
    setup_sources(monkeypatch, [(a, facts(a, [("688256.SH", "1.00")])),
                                (b, facts(b, [("688256.SH", "4.00")], basis=basis, complete=complete))])
    result = etf.query_etf_holdings_comparison([A, B], fields=["overlap"], known_at=WINDOW,
                                               amounts={A: "1.23", B: "1.23"})
    assert result["comparison"]["same_index"] is True
    assert result["comparison"]["common"][0]["symbol"] == "688256.SH"
    assert result["comparison"]["common_weight_pct"] is None
    assert result["comparison"]["estimated_total_yuan"] is None
    assert result["status"] == "partial"


def test_amounts_lock_report_refs_and_round_only_when_displaying(monkeypatch: pytest.MonkeyPatch) -> None:
    a = filing(A, Q3, date(2026, 10, 27))
    b = filing(B, Q3, date(2026, 10, 27))
    positions = [("688256.SH", "0.24"), ("688008.SH", "0.24")]
    setup_sources(monkeypatch, [(a, facts(a, positions)), (b, facts(b, positions))])
    kwargs = {"fields": ["overlap"], "known_at": WINDOW, "amounts": {A: "1.25", B: "1.25"}}
    matching = etf.query_etf_holdings_comparison([A, B], **kwargs)
    assert [row["estimated_yuan"] for row in matching["comparison"]["common"]] == ["0.01", "0.01"]
    assert matching["comparison"]["estimated_total_yuan"] == "0.01"
    drifted = etf.query_etf_holdings_comparison([A, B], **kwargs, report_refs={A: "other-version"})
    assert drifted["comparison"]["estimated_total_yuan"] is None
    assert drifted["status"] == "partial"


@pytest.mark.parametrize("overrides", [
    {"known_at": "2026-10-26T15:00:00"}, {"symbols": [A, A]}, {"symbols": ["300750.sz"]},
    {"amounts": {A: "10000"}}, {"amounts": {A: "NaN", C: "10000"}},
])
def test_invalid_request_does_not_dispatch_sources(monkeypatch: pytest.MonkeyPatch,
                                                  overrides: dict[str, Any]) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("非法入参不能调用数据源")

    monkeypatch.setattr(etf, "find_etf_filings", unexpected)
    monkeypatch.setattr(etf, "find_etf_products", unexpected)
    assert etf.query_etf_holdings_comparison(**{"symbols": [A, C], **overrides})["status"] == "invalid_request"
