"""上市公司事项取证的可见范围、同版切换与归档边界。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
from hashlib import sha256
from threading import Barrier, Lock
from typing import Any

import pytest
from pymysql import OperationalError

from client.services import company_event_sources as sources
from client.services.company_event_contract import EventDocument
from client.services.company_event_sources import _read_archive as _read_stored_archive
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError

_CODE = "300750.SZ"
_DAY = date(2026, 8, 4)
_ID = "1225456175"
_TITLE = "2026年中期分红A股实施公告"
_CN = "https://static.cninfo.com.cn/finalpage/2026-08-04/1225456175.PDF"
_SZ = "https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-08-04/example.PDF"
_TEXT = ("证券代码：300750 证券简称：宁德时代 公告编号：2026-068\n"
         "宁德时代新能源科技股份有限公司\n2026 年中期分红 A 股实施公告\n"
         "向全体股东每 10 股派发现金分红人民币 14.11 元（含税）")


def _article(source: str, *, title: str | None = None, identifier: str = _ID,
             published: datetime | None = None, day: date = _DAY) -> Disclosure:
    return Disclosure(source, identifier, _CODE, title or (_TITLE if source == "cninfo" else f"宁德时代：{_TITLE}"),
                      day, published, _CN if source == "cninfo" else _SZ)


def _at(day: date = _DAY, hour: int | None = None) -> datetime:
    return datetime.combine(day, time.max if hour is None else time(hour), BEIJING)


@pytest.fixture(autouse=True)
def _fresh_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "_read_archive", lambda *_: ([], [], {}))
    monkeypatch.setattr(sources, "_write_archive", lambda *_: None)
    monkeypatch.setattr(sources, "_page_texts", lambda _: [_TEXT])


def test_prior_cutoff_filters_catalog_before_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    day_only = _article("cninfo")
    exact = _article("cninfo", identifier="44", published=datetime(2026, 8, 4, 15))
    future = _article("cninfo", identifier="45", published=datetime(2026, 8, 4, 16))
    h_only = _article("cninfo", identifier="46", title="2026年中期分红H股实施公告")
    seen = []
    monkeypatch.setattr(sources, "fetch_disclosures", lambda *_: ([day_only, exact, future, h_only], True))
    monkeypatch.setattr(sources, "disclosure_pdf", lambda url: seen.append(url) or b"proof")
    intraday = sources.read_event_documents(_CODE, "cash_dividend", _DAY, _at(hour=15), local_only=False,
                                             explicit_cutoff=True)
    assert [doc.article.upstream_id for doc in intraday.documents] == ["44"]
    assert len(seen) == 1
    last_second = datetime.combine(_DAY, time(23, 59, 59), BEIJING)
    outcome = sources.read_event_documents(_CODE, "cash_dividend", _DAY, last_second, local_only=False,
                                           explicit_cutoff=True)
    assert _ID not in {doc.article.upstream_id for doc in outcome.documents}
    assert all(attempt.get("upstream_id") not in {_ID, "45", "46"} for attempt in intraday.attempts)
    seen.clear()
    end_of_day = sources.read_event_documents(_CODE, "cash_dividend", _DAY, _at(), local_only=False,
                                               explicit_cutoff=True)
    assert {doc.article.upstream_id for doc in end_of_day.documents} == {_ID, "44", "45"}
    assert len(seen) == 3


def test_current_query_accepts_observed_day_only_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "fetch_disclosures", lambda *_: ([_article("cninfo")], True))
    monkeypatch.setattr(sources, "disclosure_pdf", lambda _: b"proof")
    outcome = sources.read_event_documents(_CODE, "cash_dividend", _DAY, _at(hour=15), local_only=False,
                                           explicit_cutoff=False)
    assert outcome.complete is True
    assert [doc.article.upstream_id for doc in outcome.documents] == [_ID]


@pytest.mark.parametrize("partial", [False, True])
def test_szse_directory_can_establish_coverage(monkeypatch: pytest.MonkeyPatch, partial: bool) -> None:
    def fetch(source: str, code: str, since: date, until: date) -> tuple[list[Disclosure], bool]:
        if source == "cninfo":
            if partial:
                return [], False
            raise MarketReadError("source_unavailable")
        assert (code, since, until) == (_CODE, _DAY, _DAY)
        return [_article("szse")], True

    monkeypatch.setattr(sources, "fetch_disclosures", fetch)
    monkeypatch.setattr(sources, "disclosure_pdf", lambda url: b"exchange" if url == _SZ else pytest.fail(url))
    outcome = sources.read_event_documents(_CODE, "cash_dividend", _DAY, _at(), local_only=False,
                                           explicit_cutoff=True)
    assert outcome.complete is True
    assert outcome.documents[0].article.source == "szse"
    assert outcome.documents[0].verification == "official"
    assert {(r["source"], r["complete"]) for r in outcome.coverage} == {("cninfo", False), ("szse", True)}


@pytest.mark.parametrize("case", ["cold", "warm", "digest_conflict", "catalog_conflict", "issuer_conflict"])
def test_backup_requires_exact_catalog_and_valid_original(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    primary = _article("cninfo")
    alternate = _article("szse", identifier="other" if case == "catalog_conflict" else _ID)
    hashes = {}
    if case in {"warm", "digest_conflict"}:
        hashes = {sources._identity(primary): {sha256(b"proof" if case == "warm" else b"changed").hexdigest()}}
    monkeypatch.setattr(sources, "_read_archive", lambda *_: ([], [], hashes))
    monkeypatch.setattr(sources, "fetch_disclosures",
                        lambda source, *_: ([primary if source == "cninfo" else alternate], True))

    def pdf(url: str) -> bytes:
        if url == _CN:
            raise MarketReadError("source_unavailable")
        return b"proof"

    monkeypatch.setattr(sources, "disclosure_pdf", pdf)
    if case == "issuer_conflict":
        monkeypatch.setattr(sources, "_page_texts", lambda _: [_TEXT.replace("300750", "000858")])
    outcome = sources.read_event_documents(_CODE, "cash_dividend", _DAY, _at(), local_only=False,
                                           explicit_cutoff=True)
    if case in {"cold", "warm"}:
        assert outcome.complete is True
        assert outcome.documents[0].article.source == "szse"
        assert outcome.documents[0].verification == ("catalog_match" if case == "cold" else "hash_match")
    else:
        assert outcome.complete is False
        assert outcome.documents == ()
        assert any(a.get("reason") in {"disclosure_pdf_hash_conflict", "disclosure_catalog_no_exact_match",
                                      "disclosure_pdf_issuer_mismatch"} for a in outcome.attempts)


def test_local_history_checks_both_publication_and_actual_archive_time(monkeypatch: pytest.MonkeyPatch) -> None:
    yesterday = date(2026, 8, 3)
    document = EventDocument(_article("cninfo", day=yesterday), (_TEXT,), "sha", _at(hour=16))
    older = EventDocument(_article("cninfo", day=yesterday, identifier="old"), (_TEXT,), "older", _at(hour=14))
    monkeypatch.setattr(sources, "_read_archive", lambda *_: ([document, older], [], {}))
    monkeypatch.setattr(sources, "fetch_disclosures", lambda *_: pytest.fail("本地查询访问了网络"))
    monkeypatch.setattr(sources, "disclosure_pdf", lambda *_: pytest.fail("本地查询访问了原文网址"))
    outcome = sources.read_event_documents(_CODE, "cash_dividend", yesterday, _at(hour=15), local_only=True,
                                           explicit_cutoff=True)
    assert outcome.complete is False
    assert [doc.article.upstream_id for doc in outcome.documents] == ["old"]
    assert outcome.documents[0].verification == "archived:official"
    assert [a["original_verification"] for a in outcome.attempts if a["kind"] == "pdf"] == ["official"]


def test_nearly_matching_archive_does_not_supply_a_failed_edition(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = Disclosure("cninfo", _ID, "600519.SH", "关于回购股份实施进展的公告", _DAY, None, _CN)
    unrelated = Disclosure("cninfo", "other", candidate.code, candidate.title, _DAY, None, _CN)
    archived = EventDocument(unrelated, (_TEXT,), "sha", _at())
    monkeypatch.setattr(sources, "_read_archive", lambda *_: ([archived], [], {}))
    monkeypatch.setattr(sources, "fetch_disclosures", lambda *_: ([candidate], True))

    def pdf(_: str) -> bytes:
        raise MarketReadError("source_unavailable")

    monkeypatch.setattr(sources, "disclosure_pdf", pdf)
    outcome = sources.read_event_documents(candidate.code, "buyback", _DAY, _at(), local_only=False,
                                           explicit_cutoff=True)
    assert outcome.documents == ()
    assert outcome.complete is False


def test_selects_targeted_report_after_result_and_excludes_incentives(monkeypatch: pytest.MonkeyPatch) -> None:
    result_day = date(2026, 5, 28)
    report_day = date(2026, 8, 15)
    items = [
        _article("cninfo", title="2026年第一季度报告", day=date(2026, 4, 17), identifier="prior"),
        _article("cninfo", title="关于回购股份实施结果暨股份变动的公告", day=result_day, identifier="result"),
        _article("cninfo", title="2026年半年度报告", day=report_day, identifier="report"),
        _article("cninfo", title="2026年半年度报告摘要", day=report_day, identifier="summary"),
        _article("cninfo", title="关于回购注销部分限制性股票的公告", day=report_day, identifier="incentive"),
    ]
    monkeypatch.setattr(sources, "fetch_disclosures", lambda *_: (items, True))
    monkeypatch.setattr(sources, "disclosure_pdf", lambda _: b"proof")
    selected = sources.read_event_documents(_CODE, "buyback", date(2026, 4, 17), _at(report_day),
                                            local_only=False, explicit_cutoff=True, include_periodic=True)
    assert {doc.article.upstream_id for doc in selected.documents} == {"result", "report"}



def test_archived_coverage_is_clipped_to_requested_window(monkeypatch: pytest.MonkeyPatch) -> None:
    held = _at(date(2026, 12, 9))
    cutoff = _at(date(2026, 7, 24), hour=15)
    since = date(2026, 7, 18)
    captured = datetime(2026, 12, 9, 9)
    older_coverage = {"source": "cninfo", "covered_from": date(2026, 7, 1),
                      "covered_through": datetime(2026, 8, 4, 23, 59, 59),
                      "read_at": captured, "archived_at": captured}

    def query(sql: str, _: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "trade_company_event_coverage" in sql:
            return [older_coverage, older_coverage]
        return []

    monkeypatch.setattr(sources.db_pool, "execute_query", query)
    _, coverage, _ = _read_stored_archive(_CODE, "cash_dividend", False, since, cutoff, held, True, False)
    assert coverage == [{"source": "archive", "from": since.isoformat(), "to": cutoff.date().isoformat(),
                         "complete": True, "through": cutoff.isoformat(),
                         "observed_at": captured.replace(tzinfo=BEIJING).isoformat(),
                         "original_source": "cninfo", "archived_at": captured.replace(tzinfo=BEIJING).isoformat()}]
    assert sources._covered(since, cutoff, coverage) is True


def test_archive_bounds_same_day_before_loading_page_text(monkeypatch: pytest.MonkeyPatch) -> None:
    cutoff = _at(date(2026, 7, 24), hour=15)
    held = _at(date(2026, 12, 9))
    fetched: dict[str, tuple[Any, ...]] = {}

    def query(sql: str, parameters: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "pages,read_at" in sql:
            fetched[sql] = parameters
        return []

    monkeypatch.setattr(sources.db_pool, "execute_query", query)
    for moment in (cutoff, _at(cutoff.date())):
        _read_stored_archive(_CODE, "cash_dividend", False, date(2026, 7, 1), moment, held, True, True)
        sql, values = fetched.popitem()
        assert "published_at<=%s" in sql and "published_at IS NULL AND disclosure_date<=%s" in sql
        assert values[-2] == moment.replace(tzinfo=None)
        assert values[-1] == (date(2026, 7, 23) if moment == cutoff else cutoff.date())


def test_unavailable_catalog_uses_one_archived_attempt_for_same_edition(monkeypatch: pytest.MonkeyPatch) -> None:
    read_at = _at(date(2026, 7, 25))
    document = EventDocument(_article("szse", day=date(2026, 7, 24)), (_TEXT,), "known", read_at, "hash_match")
    monkeypatch.setattr(sources, "_read_archive", lambda *_: ([document], [], {}))

    def unavailable(*_: object) -> tuple[list[Disclosure], bool]:
        raise MarketReadError("source_unavailable")

    monkeypatch.setattr(sources, "fetch_disclosures", unavailable)
    monkeypatch.setattr(sources, "disclosure_pdf", lambda *_: pytest.fail("目录缺失时只使用已留存的正文"))
    result = sources.read_event_documents(_CODE, "cash_dividend", date(2026, 7, 24), _at(), local_only=False,
                                          explicit_cutoff=True)
    assert result.complete is False
    assert [doc.verification for doc in result.documents] == ["archived:hash_match"]
    receipts = [a for a in result.attempts if a["source"] == "archive"]
    assert len(receipts) == 1
    assert receipts[0]["original_verification"] == "hash_match"


def test_concurrent_initialization_accepts_existing_archival_timestamp_column(monkeypatch: pytest.MonkeyPatch) -> None:
    tables = {"trade_company_event_document", "trade_company_event_coverage"}
    columns: set[str] = set()
    barrier = Barrier(2, timeout=5)
    lock = Lock()

    def query(_: str, params: tuple[str, ...]) -> list[dict[str, str]]:
        table, = params
        barrier.wait()
        return []

    def write(sql: str) -> int:
        if sql.startswith("ALTER"):
            table = sql.split()[2]
            with lock:
                if table in columns:
                    raise OperationalError(1060, "Duplicate column name 'archived_at'")
                columns.add(table)
        return 0

    monkeypatch.setattr(sources.db_pool, "execute_query", query)
    monkeypatch.setattr(sources.db_pool, "execute_write", write)
    sources._ensure_archive.cache_clear()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: sources._ensure_archive(), range(2)))
    finally:
        sources._ensure_archive.cache_clear()
    assert columns == tables
