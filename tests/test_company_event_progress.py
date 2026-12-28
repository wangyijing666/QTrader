"""Spec 131 的查询组装、批次选择和回执范围。"""
from datetime import date, datetime
from typing import Any

import pytest

from client.services import company_event_progress as progress
from client.services.company_event_contract import EventRead


def _event(day: str, *, period: str | None = None, stage: str = "in_progress",
           paid_amount: str = "1520943540.21") -> dict[str, Any]:
    """构造已经由公告归并的同批次事实，用于验证选择和交付边界。"""
    return {"event_ref": f"event/{day}", "title": f"{day} 首披方案", "stage": stage, "period": period,
            "first_disclosed_date": day, "latest_disclosed_date": day, "announcement_ids": [day],
            "facts": {"paid_amount": {"value": paid_amount, "unit": "元"},
                      "purchased_shares": {"value": "1083323", "unit": "股"}}, "gaps": []}


def _source(monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
            *, complete: bool = True) -> list[tuple[date, datetime, dict[str, Any]]]:
    """冻结取证的可用区间及业务候选。"""
    calls: list[tuple[date, datetime, dict[str, Any]]] = []

    def read(symbol: str, event_type: str, since: date, cutoff: datetime, **options: Any) -> EventRead:
        calls.append((since, cutoff, options))
        return EventRead((), ({"source": "cninfo", "from": str(since), "to": str(cutoff.date()),
                               "complete": complete},), (), complete)

    monkeypatch.setattr(progress, "read_event_documents", read)
    monkeypatch.setattr(progress, "collect_events", lambda *_args: events)
    return calls


def test_historical_period_without_visible_notice_keeps_actual_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    """N01 的期间已经确定，找不到可见方案也保留执行回执。"""
    calls = _source(monkeypatch, [])
    result = progress.query_company_event_progress("300750.SZ", "cash_dividend",
                                                    selector={"period": "2026H1"}, known_at="2026-07-24")

    assert result["status"] == "unavailable"
    assert result["period"] == "2026H1" and result["facts"] == {}
    assert result["coverage"][0]["to"] == "2026-07-24"
    assert calls[0][0] == date(2026, 1, 1)
    assert calls[0][2]["explicit_cutoff"] is True


def test_multiple_batches_require_selection_unless_recency_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    """两个符合事项时保留澄清候选，明确的最新一轮按首次披露选择。"""
    older, recent = _event("2025-10-20"), _event("2025-11-06")
    older["latest_disclosed_date"] = "2026-02-10"
    _source(monkeypatch, [older, recent])

    ambiguous = progress.query_company_event_progress("600519.SH", "buyback", known_at="2026-05-27")
    latest = progress.query_company_event_progress("600519.SH", "buyback", known_at="2026-05-27",
                                                   selector={"recency": "latest_round"})
    latest_notice = progress.query_company_event_progress("600519.SH", "buyback", known_at="2026-05-27",
                                                          selector={"recency": "latest_disclosure"})

    assert ambiguous["status"] == "ambiguous" and len(ambiguous["candidates"]) == 2
    assert ambiguous["facts"] == {}
    assert latest["event_ref"] == recent["event_ref"]
    assert latest_notice["event_ref"] == older["event_ref"]


def test_locked_batch_and_exact_cutoff_keep_only_requested_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    """指定历史批次及金额时，后续较新的另一批无法顶替原批次。"""
    first, later = _event("2025-11-06"), _event("2026-03-01", paid_amount="900")
    calls = _source(monkeypatch, [first, later])
    result = progress.query_company_event_progress("600519.SH", "buyback",
                                                    selector={"event_ref": first["event_ref"]},
                                                    fields=["paid_amount"], known_at="2026-05-28T15:00:00+08:00")

    assert result["status"] == "ok" and result["event_ref"] == first["event_ref"]
    assert list(result["facts"]) == ["paid_amount"]
    assert result["facts"]["paid_amount"]["value"] == "1520943540.21"
    assert calls[0][1].hour == 15
    assert result["known_at"] == "2026-05-28T15:00:00+08:00"


def test_explicit_buyback_month_never_uses_cumulative_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一批次的单月、累计及无公告月份分别交付。"""
    event = _event("2025-11-06")
    event["monthly_snapshots"] = {"2026-04": {"purchased_shares": {"value": 289147, "unit": "股"}}}
    _source(monkeypatch, [event])
    query = progress.query_company_event_progress

    april = query("600519.SH", "buyback", activity_month="2026-04", known_at="2026-05-27")
    unspecified = query("600519.SH", "buyback", known_at="2026-05-27")
    may = query("600519.SH", "buyback", activity_month="2026-05", known_at="2026-05-27")

    assert april["activity_month"] == "2026-04" and april["facts"]["purchased_shares"]["value"] == 289147
    assert list(april["facts"]) == ["purchased_shares"]
    assert unspecified["facts"]["purchased_shares"]["value"] == "1083323"
    assert may["facts"] == {} and may["status"] == "partial"
    assert any("2026-05" in gap for gap in may["gaps"])


def test_disposal_can_read_confirming_periodic_filing_within_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """注销问题允许定向查定期报告，原字段缺失时保留已核阶段。"""
    calls = _source(monkeypatch, [_event("2025-11-06", stage="completed")])
    result = progress.query_company_event_progress("600519.SH", "buyback", fields=["disposal_status"],
                                                    known_at="2026-05-28")

    assert result["status"] == "partial" and result["stage"] == "completed"
    assert result["facts"] == {}
    assert any("股份处理进展" in gap for gap in result["gaps"])
    assert calls[0][2]["include_periodic"] is True


@pytest.mark.parametrize("overrides", [{"known_at": "2026-05-28T15:00:00"}, {"fields": ["record_date"]}, {"activity_month": "2026-13"}])
def test_invalid_request_never_dispatches_read(monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]) -> None:
    """拒绝无区时点和不属于该事项的字段。"""
    calls = _source(monkeypatch, [])
    result = progress.query_company_event_progress("600519.SH", "buyback", **overrides)

    assert result["status"] == "invalid_request" and not calls
