"""分部经营报告的可见性、版本选择及多源取证。"""

from datetime import datetime
from typing import Any, NoReturn

import pytest

from client.services import operating_indicator_sources as operating
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING


def _filing(day: str = "2025-08-28", **attrs: Any) -> dict[str, Any]:
    return {
        "symbol": "000858.SZ",
        "report_period": "2025-06-30",
        "date": day,
        "title": "2025年半年度报告",
        "url": f"https://static.cninfo.com.cn/finalpage/{day}/1224596951.PDF",
        "source": "cninfo",
        "published_at": None,
        **attrs,
    }


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=BEIJING)


def _report() -> dict[str, Any]:
    return {
        "document_hash": "e" * 64,
        "currency": "CNY",
        "tables": [{
            "dimension": "product",
            "scope": "consolidated_operating_revenue",
            "page": 5,
            "table": "营业收入构成",
            "complete": True,
            "total_revenue": "12",
            "rows": [
                {"item": "母项", "parent": None, "revenue": "12", "cost": "8"},
                {"item": "子项甲", "parent": "母项", "revenue": "12", "cost": "8"},
            ],
        }],
    }


def _fail(*args: Any, **kwargs: Any) -> NoReturn:
    raise AssertionError("触发了本例不应调用的读取路径")


def test_cutoff_locks_latest_visible_revision() -> None:
    first = _filing()
    revised = _filing(
        "2026-04-30",
        title="2025年半年度报告（更新后）",
        published_at="2026-04-30T18:20:27+08:00",
        url="https://static.cninfo.com.cn/finalpage/2026-04-30/1225273126.PDF",
    )
    before = operating.select_filings([first, revised], _time("2026-04-30T18:20:26"))
    after = operating.select_filings([first, revised], _time("2026-04-30T18:20:27"))
    assert before["2025-06-30"]["url"] == first["url"]
    assert after["2025-06-30"]["url"] == revised["url"]


def test_date_only_publication_and_same_day_conflict() -> None:
    first = _filing()
    rival = _filing(url=first["url"].replace("1224596951", "1224596952"))

    noon = operating.select_filings([first, rival], _time("2025-08-28T12:00:00"))
    end = operating.select_filings([first, rival], _time("2025-08-28T23:59:59"))

    assert noon == {}
    selected = end["2025-06-30"]
    assert selected["conflict"] is True
    assert {version["url"] for version in selected["conflicting_versions"]} == {first["url"], rival["url"]}


def test_official_shared_announcement_id_deduplicates_only_matching_version() -> None:
    first = _filing(announcement_id="1224596951")
    mirror = _filing(
        announcement_id="1224596951",
        source="szse",
        url="https://disc.static.szse.cn/download/disc/2025-08-28/a.PDF",
    )

    selected = operating.select_filings([first, mirror], _time("2025-08-29T09:00:00"))["2025-06-30"]

    assert selected["url"] == first["url"]
    assert selected["mirrors"] == [mirror["url"]]
    assert not selected.get("conflict")


def test_structure_without_fine_rows_uses_formal_pdf_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def f10(symbol: str) -> list[dict[str, Any]]:
        calls.append("f10")
        return [{
            "dimension": "product", "period": "2025-06-30", "item": "母项",
            "revenue": "12", "cost": "8", "gross_margin_pct": None, "revenue_share_pct": None,
        }]

    def pdf(filing: dict[str, Any]) -> dict[str, Any]:
        calls.append(filing["url"])
        return _report()

    monkeypatch.setattr(operating, "_structured_rows", f10)
    monkeypatch.setattr(operating, "_read_archived_report", lambda *args: None)
    monkeypatch.setattr(operating, "_save_evidence", lambda *args: None)
    monkeypatch.setattr(operating, "_read_pdf", pdf)
    source = operating.OperatingSources()
    filing = _filing()
    cutoff = _time("2026-05-01")

    first = source.load_report(filing, cutoff, local_only=False, historical=True, dimensions={"product"})
    second = source.load_report(filing, cutoff, local_only=False, historical=True, dimensions={"region"})

    assert calls == ["f10", filing["url"]]
    assert first["tables"][0]["rows"][1]["item"] == "子项甲"
    assert first["attempts"][1]["reason"] == "structured_details_missing"
    assert first == second


def test_same_version_mirror_is_used_when_formal_pdf_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    mirror = "https://disc.static.szse.cn/download/disc/2025-08-28/a.PDF"
    filing = _filing(mirrors=[mirror])

    def pdf(candidate: dict[str, Any]) -> dict[str, Any]:
        if candidate["url"] != mirror:
            raise MarketReadError("disclosure_pdf_unavailable")
        return _report()

    monkeypatch.setattr(operating, "_structured_rows", _fail)
    monkeypatch.setattr(operating, "_read_archived_report", lambda *args: None)
    monkeypatch.setattr(operating, "_save_evidence", lambda *args: None)
    monkeypatch.setattr(operating, "_read_pdf", pdf)
    result = operating.OperatingSources().load_report(
        filing, _time("2026-05-01"), local_only=False, historical=True, dimensions={"channel"},
    )

    assert result["original_url"] == mirror
    assert [(attempt["status"], attempt.get("reason")) for attempt in result["attempts"][-2:]] == [
        ("unavailable", "disclosure_pdf_unavailable"), ("used", None),
    ]


def test_failed_revision_returns_its_gap_even_with_structure(monkeypatch: pytest.MonkeyPatch) -> None:
    filing = _filing("2026-04-30", title="2025年半年度报告（更新后）")
    monkeypatch.setattr(operating, "_structured_rows", _fail)
    monkeypatch.setattr(operating, "_discover_mirrors", lambda *args: [])
    monkeypatch.setattr(operating, "_read_archived_report", lambda *args: None)

    def offline(candidate: dict[str, Any]) -> NoReturn:
        assert candidate["url"] == filing["url"]
        raise MarketReadError("disclosure_pdf_unavailable")

    monkeypatch.setattr(operating, "_read_pdf", offline)

    with pytest.raises(operating.OperatingSourceError, match="disclosure_pdf_unavailable") as exc:
        operating.OperatingSources().load_report(
            filing, _time("2026-05-01"), local_only=False, historical=True, dimensions={"product"},
        )
    assert exc.value.attempts[-1]["url"] == filing["url"]


def test_local_only_never_queries_public_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    requested = _time("2026-05-01")
    calls: list[datetime | None] = []
    monkeypatch.setattr(operating, "_read_catalog", lambda *args: [_filing()])
    monkeypatch.setattr(operating, "_discover_filings", _fail)
    monkeypatch.setattr(operating, "_structured_rows", _fail)
    monkeypatch.setattr(operating, "_read_pdf", _fail)
    monkeypatch.setattr(operating, "_save_evidence", _fail)

    def archive(filing: dict[str, Any], cutoff: datetime | None) -> dict[str, Any] | None:
        calls.append(cutoff)
        return {**_report(), "archived_at": "2026-12-01T11:00:00+08:00"} if cutoff is None else None

    monkeypatch.setattr(operating, "_read_archived_report", archive)
    source = operating.OperatingSources()

    filings = source.list_filings("000858.SZ", requested, local_only=True, historical=False)
    result = source.load_report(filings[0], requested, local_only=True, historical=False, dimensions={"product"})
    with pytest.raises(operating.OperatingSourceError, match="operating_report_not_archived"):
        source.load_report(filings[0], requested, local_only=True, historical=True, dimensions={"product"})

    assert calls == [None, requested]
    assert result["source"] == "mysql"


def test_idempotent_report_identity_ignores_verified_fetch_timestamps() -> None:
    first, second = _report(), _report()
    for bundle, stamp in ((first, "2026-12-05"), (second, "2026-12-08")):
        bundle["original_url"] = _filing()["url"]
        bundle["tables"][0]["rows"][0]["structured_evidence"] = {
            "fields": {"revenue": "12"}, "fetched_at": stamp,
        }

    assert operating._report_identity(first) == operating._report_identity(second)


def test_prior_table_requires_explicit_scope_and_both_reported_anchors() -> None:
    formal = _report()
    formal.update(original_url=_filing()["url"], prior_comparability={
        "status": "unchanged", "page": 16,
        "text": "公司主营业务数据统计口径调整项勾选不适用",
    })
    after_row = formal["tables"][0]["rows"][0]
    after_row.update(revenue="120", cost="72", revenue_yoy_pct="20.00", gross_margin_yoy_pp="10.00")
    before = _report()
    before.update(original_url=_filing("2024-08-28")["url"], document_hash="f" * 64, source="cninfo_pdf")
    before_row = before["tables"][0]["rows"][0]
    before_row.update(revenue="100", cost="70", gross_margin_pct="30.00", page=17)
    prior = _filing("2024-08-28", report_period="2024-06-30", report_version="2024-original")

    checked, coverage = operating._verified_prior(formal, prior, before, {"product"})
    after_row["gross_margin_yoy_pp"] = "9.00"
    rejected, conflict_coverage = operating._verified_prior(formal, prior, before, {"product"})

    row = checked["tables"][0]["rows"][0]
    proof = row["raw_fields"]["prior_revenue"]
    assert (row["prior_revenue"], row["prior_cost"], row["prior_gross_margin_pct"]) == ("100", "70", "30.00")
    assert (proof["url"], proof["page"], proof["document_hash"]) == (before["original_url"], 17, "f" * 64)
    assert row["sources"]["prior_revenue"][0]["report_version"] == "2024-original"
    assert row["sources"]["prior_revenue"][0]["current_scope_proof"]["page"] == 16
    assert coverage == {"product": ["母项"]}
    assert conflict_coverage == {}
    assert "prior_revenue" not in rejected["tables"][0]["rows"][0]


def test_prior_fetch_is_skipped_or_reports_only_its_own_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    source = operating.OperatingSources()
    cutoff = _time("2026-05-01")
    filing = _filing()
    formal = _report()
    formal.update(attempts=[], prior_comparability={"status": "unchanged", "page": 5, "text": "主营口径沿用"})
    formal["tables"][0]["rows"][0].update(revenue_yoy_pct="20.00", gross_margin_yoy_pp="10.00")
    prior_filing = _filing("2024-08-28", report_period="2024-06-30")
    monkeypatch.setattr(source, "list_filings", lambda *args, **kwargs: [prior_filing])
    calls: list[str] = []

    def read(filing: dict[str, Any], *args: Any) -> dict[str, Any]:
        calls.append(filing["report_period"])
        if filing["report_period"] == "2024-06-30":
            raise operating.OperatingSourceError("disclosure_pdf_unavailable", [])
        return formal

    monkeypatch.setattr(source, "_load", read)
    requested = {"local_only": False, "historical": True, "dimensions": {"product"}}
    plain = source.load_report(filing, cutoff, **requested)
    checked = source.load_report(filing, cutoff, prior_dimensions={"product"}, **requested)

    assert plain["attempts"] == []
    assert calls == ["2025-06-30", "2024-06-30"]
    assert checked["tables"] == plain["tables"]
    assert checked["attempts"][-1]["reason"] == "disclosure_pdf_unavailable"
