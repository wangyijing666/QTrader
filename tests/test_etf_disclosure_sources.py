"""锁定 ETF 目录的日期证据、身份、归档和同版原文行为。"""
from __future__ import annotations

from datetime import date, datetime
from hashlib import sha256
import json
from typing import Any

import pytest

from client.services import etf_disclosure_sources as source
from client.services.market_disclosure_sources import Disclosure
from client.services.market_read_budget import MarketReadError

_SYMBOL = "588410.SH"
_TITLE = "鹏华中证科创创业人工智能交易型开放式指数证券投资基金2026年第3季度报告"
_H1 = "鹏华中证科创创业人工智能交易型开放式指数证券投资基金2026年中期报告"
_DAY = date(2026, 10, 26)
_SSE = "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-10-26/588410_20261026_94SF.pdf"
_PH = "https://www.phfund.com.cn/common/resource/annc/20261023/third.pdf"
_PAGES = (_TITLE + "\n2026年9月30日", "基金主代码 588410\n份额净值和合计 100")


def _article(upstream: str = "sse", published_at: datetime | None = None, *,
             title: str = _TITLE, on: date = _DAY, url: str = _SSE) -> Disclosure:
    return Disclosure(upstream, url.rsplit("/", 1)[-1], _SYMBOL, title, on, published_at, url)


def _filing(*articles: Disclosure) -> source.EtfFiling:
    return source.EtfFiling(articles, "quarter", date(2026, 9, 30))


def test_sse_catalog_uses_official_date_and_strict_code() -> None:
    row = {"SSEDATE": "2026-10-26", "SECURITY_CODE": "588410", "TITLE": _TITLE,
           "URL": "/disclosure/fund/announcement/c/new/2026-10-25/588410_20261025_94SF.pdf"}

    match = source._sse_filing(row, _SYMBOL)
    wrong = source._sse_filing({**row, "SECURITY_CODE": "588411"}, _SYMBOL)

    assert match.disclosure_date == _DAY and match.published_at is None
    assert wrong is None


def test_historical_date_only_publication_is_invisible_until_day_end() -> None:
    filing = _filing(_article())
    during = datetime(2026, 10, 26, 15)
    finished = datetime.combine(_DAY, datetime.max.time())

    assert not source.filing_visible(filing, during)
    assert source.filing_visible(filing, during, observe_current=True)
    assert source.filing_visible(filing, finished)


def test_exact_time_and_future_day_still_respect_cutoff() -> None:
    filing = _filing(_article(published_at=datetime(2026, 10, 26, 17)))
    before = datetime(2026, 10, 26, 16)
    after = datetime(2026, 10, 26, 17)

    assert not source.filing_visible(filing, before)
    assert source.filing_visible(filing, after)


def test_future_pdf_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(_article: Disclosure) -> bytes:
        raise AssertionError("未公开公告不能读取正文")

    monkeypatch.setattr(source, "_get_pdf", forbidden)

    assert source.read_etf_filing(_filing(_article()), datetime(2026, 10, 26, 15)) is None


def test_cross_source_archive_compares_entire_ordered_text(monkeypatch: pytest.MonkeyPatch) -> None:
    alternative = _article("phfund", url=_PH)
    both = _filing(_article(), alternative)
    monkeypatch.setattr(source, "_get_pdf", lambda article: article.source.encode())
    monkeypatch.setattr(source, "_page_texts", lambda raw: list(_PAGES) if raw == b"sse" else [
        " ".join(page).replace("1 0 0", "１ ０ ０") for page in _PAGES
    ])
    monkeypatch.setattr(source, "_archive_document", lambda _doc: None)

    result = source.read_etf_filing(both, datetime(2026, 10, 27))

    assert result is not None and result.verification == "content_match"
    assert result.document_hash == sha256(b"sse").hexdigest()
    assert [row["document_hash"] for row in result.evidence["versions"]] == [
        sha256(b"sse").hexdigest(), sha256(b"phfund").hexdigest(),
    ]


def test_backup_requires_same_full_unambiguous_official_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    def pdf(article: Disclosure) -> bytes:
        if article.source == "sse":
            raise MarketReadError("source_unavailable")
        return b"backup"

    alternative = _article("phfund", url=_PH)
    monkeypatch.setattr(source, "_get_pdf", pdf)
    monkeypatch.setattr(source, "_page_texts", lambda _raw: list(_PAGES))
    monkeypatch.setattr(source, "_archive_document", lambda _doc: None)
    attempts: list[dict[str, Any]] = []

    result = source.read_etf_filing(_filing(_article(), alternative), datetime(2026, 10, 27), attempts=attempts)

    assert result is not None and result.verification == "catalog_match"
    assert result.article.url == _PH
    assert attempts[0]["reason"] == "source_unavailable"


def test_conflicting_full_documents_leave_the_version_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    alternative = _article("phfund", url=_PH)
    monkeypatch.setattr(source, "_get_pdf", lambda article: article.source.encode())
    monkeypatch.setattr(source, "_page_texts", lambda raw: list(_PAGES) if raw == b"sse" else [
        _PAGES[0], _PAGES[1].replace("100", "110"),
    ])
    monkeypatch.setattr(source, "_archived_document", lambda *_args: None)
    attempts: list[dict[str, Any]] = []

    result = source.read_etf_filing(_filing(_article(), alternative), datetime(2026, 10, 27), attempts=attempts)

    assert result is None
    assert any(row.get("reason") == "edition_content_conflict" for row in attempts)


def test_complete_backup_catalog_covers_gap_and_preserves_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    def main(*_args: Any) -> tuple[list[Disclosure], bool]:
        raise MarketReadError("source_unavailable")

    def backup(*_args: Any) -> tuple[list[Disclosure], bool]:
        return [_article("phfund", url=_PH), _article("phfund", title=_H1, on=date(2026, 8, 28), url=_PH.replace("third.pdf", "half.pdf"))], True

    monkeypatch.setattr(source, "_catalog_sources", lambda _symbol: (("sse", main), ("phfund", backup)))
    monkeypatch.setattr(source, "_archive_catalog", lambda *_args: None)

    found = source.find_etf_filings(_SYMBOL, date(2026, 8, 1), datetime(2026, 10, 26, 15))

    assert found.complete and [item.kind for item in found.filings] == ["semiannual"]
    assert found.attempts[0]["reason"] == "source_unavailable"
    assert found.coverage[0]["source"] == "phfund"


def test_local_restricts_both_read_and_archive_time_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    cutoff = datetime(2026, 10, 27, 15)
    calls: list[tuple[str, tuple[Any, ...]]] = []

    def db(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        calls.append((sql, params))
        return []

    def forbidden(*_args: Any) -> None:
        raise AssertionError("仅本地查询不能访问线上来源")

    monkeypatch.setattr(source, "_archive_query", db)
    monkeypatch.setattr(source, "_catalog_sources", forbidden)
    monkeypatch.setattr(source, "_get_pdf", forbidden)

    catalog = source.find_etf_filings(_SYMBOL, date(2026, 8, 1), cutoff, source_scope="local")
    document = source.read_etf_filing(_filing(_article()), cutoff, source_scope="local")

    assert not catalog.complete and document is None
    assert len(calls) == 2
    assert all("read_at<=%s" in sql and "archived_at<=%s" in sql for sql, _ in calls)
    assert all(params[-2:] == (cutoff, cutoff) for _, params in calls)

def test_different_official_layouts_are_forwarded_for_field_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    alternative = _article("phfund", url=_PH)
    monkeypatch.setattr(source, "_get_pdf", lambda article: article.source.encode())
    monkeypatch.setattr(source, "_page_texts", lambda raw: list(_PAGES) if raw == b"sse" else [
        _PAGES[0], _PAGES[1].replace("100", "110"),
    ])
    attempts: list[dict[str, Any]] = []
    candidates: list[source.EtfDocument] = []

    result = source.read_etf_filing(_filing(_article(), alternative), datetime(2026, 10, 27),
                                    attempts=attempts, edition_candidates=candidates)

    assert result is not None and result.verification == "edition_review"
    assert [document.article.source for document in candidates] == ["sse", "phfund"]
    assert attempts[-1]["reason"] == "edition_full_text_differs"


def test_mirror_does_not_make_file_path_date_the_publication_date() -> None:
    shown_on = date(2026, 10, 27)
    article = Disclosure("sse", "588080_20261027_ONJN.pdf", "588080.SH",
                         "易方达上证科创板50成份交易型开放式指数证券投资基金2026年第3季度报告",
                         shown_on, None, "https://www.sse.com.cn/disclosure/fund/588080_20261027_ONJN.pdf")

    mirror = source._cninfo_reference(article)

    assert mirror is not None and mirror.source == "cninfo" and "20261026/" in mirror.url
    assert mirror.disclosure_date == shown_on and mirror.published_at is None
    assert not source.filing_visible(_filing(article, mirror), datetime(2026, 10, 27, 15))


def test_archive_checks_actual_document_publication_after_an_earlier_visible_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _article(published_at=datetime(2026, 10, 26, 12))
    later = _article("phfund", published_at=datetime(2026, 10, 26, 18), url=_PH)
    row = {"source": later.source, "upstream_id": later.upstream_id, "title": later.title,
           "disclosure_date": _DAY, "published_at": later.published_at, "url": later.url,
           "document_hash": "a" * 64, "text_sha256": "b" * 64, "pages": json.dumps(_PAGES),
           "read_at": datetime(2026, 10, 27), "archived_at": datetime(2026, 10, 27), "evidence": json.dumps({
               "catalog_versions": [source._entry_dict(before)], "url": later.url, "verification": "hash_match",
           })}
    monkeypatch.setattr(source, "_archive_query", lambda *_args: [row])

    result = source._archived_document(_filing(before), datetime(2026, 10, 28),
                                      source._stamp(datetime(2026, 10, 26, 15)), False)

    assert result is None

def test_exact_previous_text_digest_reuses_verified_official_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    archived = source.EtfDocument(_article(), _PAGES, "a" * 64, datetime(2026, 10, 27),
                                  "archived_same_edition", "b" * 64,
                                  {"original_verification": "official", "url": _SSE})
    monkeypatch.setattr(source, "_archived_document", lambda *_args: archived)

    def forbidden(_article: Disclosure) -> bytes:
        raise AssertionError("命中同一已验证归档版本不应重新下载")

    monkeypatch.setattr(source, "_get_pdf", forbidden)
    attempts: list[dict[str, Any]] = []

    output = source.read_etf_filing(_filing(_article()), datetime(2026, 10, 28), attempts=attempts,
                                    preferred_text_sha=archived.text_sha256)

    assert output == archived
    assert attempts[0]["source"] == "archive"
