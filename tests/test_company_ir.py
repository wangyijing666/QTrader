"""机构调研历史选版、场次匹配和证据交付。"""
from __future__ import annotations

from datetime import date, datetime, time
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import company_ir
from client.services.company_event_contract import EventDocument, EventRead
from client.services.company_ir_contract import CompanyIrInput
from client.services.company_ir_sources import IrDisclosure, IrRead
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING

_SYMBOL = "300308.SZ"


def _stamp(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=BEIJING)


def _document(identifier: str, published: str, title: str = "投资者关系活动记录表") -> EventDocument:
    stamp = _stamp(published)
    return EventDocument(
        Disclosure("cninfo", identifier, _SYMBOL, title, stamp.date(), stamp,
                   f"https://static.cninfo.com.cn/{identifier}.PDF"),
        (identifier,), identifier, _stamp("2026-12-09T10:00:00"),
    )


def _activity(doc: EventDocument, number: str, day: str, event_type: str = "call") -> Any:
    return SimpleNamespace(
        document=doc, activity_id=number, start_date=date.fromisoformat(day), end_date=date.fromisoformat(day),
        start_time=time(20), end_time=time(21), event_types=(event_type,), time_pages=(1,), type_pages=(1,),
        reported_types=(), participants=(), participant_scope="missing", hosts=(), questions=(), opening=(),
    )


def _install(monkeypatch: pytest.MonkeyPatch, *activities: Any, complete: bool = True) -> list[date]:
    documents = {obj.document.article.upstream_id: obj for obj in activities}
    calls: list[date] = []

    def read(symbol: str, since: date, cutoff: datetime, **kwargs: Any) -> EventRead:
        assert symbol == _SYMBOL
        calls.append(since)
        return EventRead(tuple(obj.document for obj in activities), (), (), complete)

    monkeypatch.setattr(company_ir, "read_ir_documents", read)
    monkeypatch.setattr(company_ir, "parse_ir_document", lambda doc: documents[doc.article.upstream_id])
    monkeypatch.setattr(company_ir, "_now", lambda: _stamp("2026-12-09T12:00:00"))
    return calls


def test_exact_after_publication_and_never_parse_an_invisible_body(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = _document("a", "2026-10-29T23:00:33")
    row = _activity(doc, "2026-009", "2026-10-29")
    _install(monkeypatch, row)
    observed: list[str] = []

    def parse(document: EventDocument) -> Any:
        observed.append(document.article.upstream_id)
        return row

    monkeypatch.setattr(company_ir, "parse_ir_document", parse)
    params = {"symbol": _SYMBOL, "view": "detail", "activity_refs": [{"on": "2026-10-29"}],
              "fields": ["schedule"]}
    before = company_ir.query_company_ir_activity(**params, known_at="2026-10-29T23:00:32+08:00")
    assert before["status"] == "unavailable"
    assert before["rows"] == before["records"] == []
    assert "2026-009" not in str(before)
    assert observed == []

    after = company_ir.query_company_ir_activity(**params, known_at="2026-10-29T23:00:33+08:00")
    assert after["status"] == "ok"
    assert after["rows"][0]["evidence"]["published_at"] == "2026-10-29T23:00:33+08:00"
    assert after["rows"][0]["end_time"] == "21:00:00"
    assert observed == ["a"]


def test_comparison_pins_both_business_periods_until_the_later_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    early = _activity(_document("may", "2026-05-15T19:24:11"), "2026-005", "2026-05-15", "online_reception")
    late = _activity(_document("oct", "2026-10-29T23:00:33"), "2026-009", "2026-10-29")
    calls = _install(monkeypatch, early, late)
    args = {"symbol": _SYMBOL, "view": "compare", "activity_refs": [
        {"month": "2026-05", "event_type": "online_reception"}, {"on": "2026-10-29", "event_type": "call"},
    ], "topic": "1.6T 出货"}
    monkeypatch.setattr(company_ir, "compare_ir_topics", lambda left, right, topic: {
        "status": "actual_progress", "summary": f"{left.activity_id} 和 {right.activity_id} 的实际进展",
    })

    limited = company_ir.query_company_ir_activity(**args, known_at="2026-10-29T21:05:00+08:00")
    assert limited["status"] == "partial"
    assert limited["comparison"]["status"] == "insufficient"
    assert [row["activity_id"] for row in limited["rows"]] == ["2026-005"]

    full = company_ir.query_company_ir_activity(**args, known_at="2026-10-29")
    assert full["comparison"]["status"] == "actual_progress"
    assert [row["activity_id"] for row in full["rows"]] == ["2026-005", "2026-009"]
    assert calls == [date(2026, 5, 1), date(2026, 5, 1)]


def test_visible_correction_wins_and_same_day_hidden_version_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _activity(_document("first", "2026-07-12T22:46:07"), "2026-006", "2026-07-12")
    new = _activity(_document("new", "2026-07-13T18:00:05", "投资者关系活动记录表（更正版）"),
                    "2026-006", "2026-07-12")
    _install(monkeypatch, new, first)
    args = {"symbol": _SYMBOL, "view": "detail", "activity_refs": [{"activity_id": "2026-006"}],
            "fields": ["schedule"]}

    before = company_ir.query_company_ir_activity(**args, known_at="2026-07-13T18:00:04+08:00")
    after = company_ir.query_company_ir_activity(**args, known_at="2026-07-13T18:00:05+08:00")
    assert [row["evidence"]["announcement_id"] for row in before["rows"]] == ["first"]
    assert [row["evidence"]["announcement_id"] for row in after["rows"]] == ["new"]
    assert after["rows"][0]["date"] == before["rows"][0]["date"] == "2026-07-12"


def test_latest_uses_topic_and_never_guesses_missing_participants(monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = _activity(_document("earlier", "2026-10-29T23:00:33"), "2026-009", "2026-10-29")
    later = _activity(_document("later", "2026-11-03T23:32:13"), "2026-010", "2026-11-03")
    _install(monkeypatch, earlier, later)
    monkeypatch.setattr(company_ir, "match_ir_topic", lambda row, topic, fields: ("matched",) if row is earlier else ())

    result = company_ir.query_company_ir_activity(symbol=_SYMBOL, view="topic", topic="1.6T",
                                                  fields=["schedule"], known_at="2026-11-03")
    assert result["rows"][0]["activity_id"] == "2026-009"

    result = company_ir.query_company_ir_activity(
        symbol=_SYMBOL, view="detail", fields=["participants"], institution="摩根",
        activity_refs=[{"on": "2026-11-03"}], known_at="2026-11-03",
    )
    assert result["status"] == "partial"
    assert result["rows"][0]["participants"] == []
    assert result["rows"][0]["participant_scope"] == "missing"


def test_local_historical_requirements_and_bad_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _activity(_document("a", "2026-10-29T23:00:33"), "2026-009", "2026-10-29")
    _install(monkeypatch, row, complete=False)

    history = company_ir.query_company_ir_activity(
        symbol=_SYMBOL, view="detail", known_at="2026-10-29", local_only=True, fields=["schedule"],
    )
    assert history["status"] == "unavailable"
    assert history["rows"] == []

    with pytest.raises(ValueError, match="时区"):
        CompanyIrInput(symbol=_SYMBOL, view="list", known_at="2026-10-29T23:00:33")

def test_visible_formal_withdrawal_leaves_only_catalog_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    prior = _document("first", "2026-07-12T22:46:07")
    row = _activity(prior, "2026-006", "2026-07-12")
    _install(monkeypatch, row)
    withdrawn = IrDisclosure(
        "cninfo", "withdrawal", _SYMBOL, "关于撤回投资者关系活动记录表的公告",
        date(2026, 7, 13), _stamp("2026-07-13T18:00:00"),
        "https://static.cninfo.com.cn/withdrawal.PDF", precision="second",
        linked_id="cninfo:first", variant="withdrawal",
    )

    def read(symbol: str, since: date, cutoff: datetime, **kwargs: Any) -> IrRead:
        return IrRead((prior,), (), (), True, records=(withdrawn,))

    monkeypatch.setattr(company_ir, "read_ir_documents", read)
    args = {"symbol": _SYMBOL, "view": "detail", "activity_refs": [{"activity_id": "2026-006"}],
            "fields": ["schedule"]}
    before = company_ir.query_company_ir_activity(**args, known_at="2026-07-13T17:59:59+08:00")
    after = company_ir.query_company_ir_activity(**args, known_at="2026-07-13T18:00:00+08:00")
    assert before["rows"][0]["activity_id"] == "2026-006"
    assert before["records"] == []
    assert after["status"] == "partial"
    assert after["rows"] == []
    assert [item["announcement_id"] for item in after["records"]] == ["withdrawal"]


def test_automatic_comparison_chooses_prior_compatible_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    early = _activity(_document("early", "2026-07-12T22:46:07"), "2026-006", "2026-07-12")
    nearby = _activity(_document("nearby", "2026-08-23T23:38:10"), "2026-008", "2026-08-23")
    current = _activity(_document("current", "2026-10-29T23:00:33"), "2026-009", "2026-10-29")
    _install(monkeypatch, early, nearby, current)
    monkeypatch.setattr(company_ir, "match_ir_topic", lambda row, topic, fields: ("matched",))
    monkeypatch.setattr(company_ir, "compare_ir_topics", lambda left, right, topic: {
        "status": "same_forecast_scope" if left is early else "different_scope",
    })
    result = company_ir.query_company_ir_activity(
        symbol=_SYMBOL, view="compare", topic="1.6T 需求", known_at="2026-10-29", fields=["schedule"],
        window={"axis": "activity_date", "start": "2026-07-01", "end": "2026-10-29"},
    )
    assert [row["activity_id"] for row in result["rows"]] == ["2026-006", "2026-009"]
    assert result["comparison"]["status"] == "same_forecast_scope"
