"""校验个股解禁与减持公告的可见性、目录覆盖及正文同版切换。"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time
from hashlib import sha256

import pytest

from client.services import company_event_sources as shared
from client.services import stock_unlock_reduction_sources as sources
from client.services.company_event_contract import EventDocument
from client.services.market_disclosure_sources import Disclosure, parse_sse_rows
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError

_CODE = "688295.SH"
_DAY = date(2026, 6, 10)
_UNTIL = datetime.combine(_DAY, time.max, BEIJING)
_TITLE = "关于控股股东减持股份结果的公告"
_CN = "https://static.cninfo.com.cn/finalpage/2026-06-10/1225360856.PDF"
_PATH = "/disclosure/listedinfo/announcement/c/new/2026-06-10/688295_20260610_DLF6.pdf"
_SSE = f"https://star.sse.com.cn{_PATH}"
_BODY = f"证券代码：688295  公告编号：2026-027\n中复神鹰碳纤维股份有限公司\n{_TITLE}\n"


def _notice(source: str, *, title: str = _TITLE, identifier: str | None = None) -> Disclosure:
    return Disclosure(source, identifier or ("1225360856" if source == "cninfo" else "688295_20260610_DLF6"),
                      _CODE, title, _DAY, None, _CN if source == "cninfo" else _SSE)


def _read(cutoff: datetime = _UNTIL, *, explicit: bool = True, local: bool = False) -> sources.ShareRead:
    return sources.read_share_documents(_CODE, ("reduction",), _DAY, cutoff,
                                        explicit_cutoff=explicit, local_only=local)


@pytest.fixture(autouse=True)
def _isolated_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "_read_archive", lambda *_: ([], [], {}))
    monkeypatch.setattr(sources, "_write_archive", lambda *_: None)
    monkeypatch.setattr(shared, "_page_texts", lambda _: [_BODY])


def test_上海目录用标记公开日_不用入库时刻() -> None:
    row = {"SECURITY_CODE": "688295", "TITLE": _TITLE, "URL": _PATH, "SSEDATE": _DAY.isoformat(),
           "ADDDATE": "2026-06-09 18:18:31", "SSETime": None, "SSETimeStr": None}

    entries = parse_sse_rows(_CODE, _DAY, _DAY, [row])

    assert entries == [_notice("sse")]
    with pytest.raises(MarketReadError, match="disclosure_payload_invalid"):
        parse_sse_rows(_CODE, _DAY, _DAY, [row | {"URL": _PATH.replace("688295", "688256")}])


def test_历史盘中目录只有日期时不下载_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shared, "fetch_disclosures", lambda source, *_: ([_notice(source)], True))
    monkeypatch.setattr(shared, "disclosure_pdf", lambda _: pytest.fail("历史盘中访问了日期级结果"))

    outcome = _read(datetime(2026, 6, 10, 15, tzinfo=BEIJING))

    assert outcome.complete
    assert outcome.documents == outcome.notices == ()


def test_当轮实际可见目录可以下载(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shared, "fetch_disclosures", lambda source, *_: ([_notice(source)], True))
    monkeypatch.setattr(shared, "disclosure_pdf", lambda url: b"primary" if url == _CN else pytest.fail(url))

    outcome = _read(datetime(2026, 6, 10, 15, tzinfo=BEIJING), explicit=False)

    assert outcome.complete
    assert [notice.source for notice in outcome.notices] == ["cninfo"]
    assert [doc.article.url for doc in outcome.documents] == [_CN]


def test_主目录只有日期时补查同日可信时分(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史查询可采用交易所明确的公开时分，覆盖范围只补当日。"""
    early = date(2026, 6, 9)
    moment = datetime(2026, 6, 10, 18, 1, tzinfo=BEIJING)
    prior = replace(_notice("cninfo", title="控股股东减持股份计划"), disclosure_date=early)
    exact = replace(_notice("sse"), published_at=moment)
    calls: list[tuple[str, date, date]] = []

    def catalog(source: str, symbol: str, first: date, last: date) -> tuple[list[Disclosure], bool]:
        calls.append((source, first, last))
        return ([prior, _notice(source)] if source == "cninfo" else [exact]), True

    monkeypatch.setattr(shared, "fetch_disclosures", catalog)

    rows = sources._catalog_window(_CODE, {"reduction"}, early, moment, True, _DAY, "sse", [], [])

    assert rows[-1] == exact
    assert calls == [("cninfo", early, _DAY), ("sse", _DAY, _DAY)]


def test_缺巨潮目录时上交所独立覆盖(monkeypatch: pytest.MonkeyPatch) -> None:
    def catalog(source: str, *_: object) -> tuple[list[Disclosure], bool]:
        if source == "cninfo":
            raise MarketReadError("source_unavailable")
        return [_notice(source)], True

    monkeypatch.setattr(shared, "fetch_disclosures", catalog)
    monkeypatch.setattr(shared, "disclosure_pdf", lambda url: b"mirror" if url == _SSE else pytest.fail(url))

    outcome = _read()

    assert outcome.complete
    assert [(entry["source"], entry["complete"]) for entry in outcome.coverage] == [("cninfo", False), ("sse", True)]
    assert outcome.documents[0].article.url == _SSE
    assert outcome.documents[0].verification == "official"


@pytest.mark.parametrize("case", ["cold", "warm", "same_pages", "ambiguous", "wrong_edition", "both_missing"])
def test_不同来源号仅切确证同版(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    primary, mirror = _notice("cninfo"), _notice("sse")
    backup_bytes = b"mirror"
    if case in {"warm", "same_pages"}:
        old = backup_bytes if case == "warm" else b"old package"
        doc = EventDocument(primary, (_BODY,), sha256(old).hexdigest(), _UNTIL)
        monkeypatch.setattr(sources, "_read_archive",
                            lambda *_: ([doc], [], {shared._identity(primary): {doc.document_hash}}))

    def catalog(source: str, *_: object) -> tuple[list[Disclosure], bool]:
        if source == "cninfo":
            return [primary], True
        rows = [mirror]
        if case == "ambiguous":
            rows.append(_notice("sse", identifier="ambiguous"))
        return rows, True

    def pdf(url: str) -> bytes:
        if url == _CN or case == "both_missing":
            raise MarketReadError("source_unavailable")
        return backup_bytes

    monkeypatch.setattr(shared, "fetch_disclosures", catalog)
    monkeypatch.setattr(shared, "disclosure_pdf", pdf)
    if case == "wrong_edition":
        monkeypatch.setattr(shared, "_page_texts", lambda _: [_BODY.replace(_TITLE, "简式权益变动报告书")])

    outcome = _read()

    if case in {"ambiguous", "wrong_edition", "both_missing"}:
        assert not outcome.complete
        assert outcome.documents == ()
        assert outcome.notices == (primary,)
    else:
        expected = {"cold": "catalog_match", "warm": "hash_match", "same_pages": "content_match"}[case]
        assert outcome.complete
        assert outcome.documents[0].verification == expected
        assert outcome.documents[0].article.url == _SSE
        assert outcome.documents[0].document_hash == sha256(backup_bytes).hexdigest()
        receipt = next(try_ for try_ in outcome.attempts if try_.get("matched_against") == "cninfo")
        assert receipt["matched_upstream_id"] == primary.upstream_id
        assert receipt["announcement_number"] == "2026-027"


def test_本地模式目录与留存分别使用截止(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _notice("cninfo")
    late = EventDocument(primary, (_BODY,), sha256(b"late").hexdigest(), _UNTIL)
    writes = []
    monkeypatch.setattr(sources, "_read_archive", lambda *args: writes.append(args) or ([late], [], {}))
    monkeypatch.setattr(shared, "fetch_disclosures", lambda *_: pytest.fail("本地模式访问网络"))

    cutoff = datetime(2026, 6, 10, 15, tzinfo=BEIJING)
    outcome = _read(cutoff, local=True)

    assert writes[0][5] == cutoff
    assert not outcome.complete and not outcome.documents and not outcome.notices


def test_线索仅用于当轮官方证据有缺口(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fetch(topic: str, code: str) -> list[dict]:
        calls.append((topic, code))
        return [
            {"SECURITY_CODE": code, "NOTICE_DATE": "2026-06-10 00:00:00", "HOLDER_NAME": "中建材",
             "DIRECTION": "减持", "CHANGE_NUM": 248.54},
            {"SECURITY_CODE": code, "NOTICE_DATE": "2026-06-11 00:00:00", "HOLDER_NAME": "后续线索", "DIRECTION": "减持"},
        ]

    monkeypatch.setattr(sources, "_fetch_share_leads", fetch)
    monkeypatch.setattr(shared, "fetch_disclosures", lambda *_: ([], False))
    historical = _read()
    current = _read(explicit=False)
    monkeypatch.setattr(shared, "fetch_disclosures", lambda *_: ([], True))
    covered = _read(explicit=False)

    assert not historical.leads and not covered.leads
    assert current.leads == ({
        "topic": "reduction", "source": "eastmoney", "url": "https://data.eastmoney.com/stockcalendar/688295.html",
        "date": "2026-06-10", "date_basis": "第三方公告日期", "name": "中建材", "verification": "unverified",
    },)
    assert calls == [("reduction", "688295")]
    assert not current.complete and not current.documents


def test_目录只选择相关公告和可核对的权益变动进展() -> None:
    assert sources._topics(_notice("cninfo", title="向特定对象发行A股股票上市公告书")) == {"unlock"}
    assert sources._topics(_notice("cninfo", title="关于股份锁定期安排的公告")) == {"unlock"}
    assert not sources._topics(_notice("cninfo", title="向特定对象发行A股股票发行情况报告书"))
    assert not sources._topics(_notice("cninfo", title="控股股东简式权益变动报告书"))
    assert not sources._topics(_notice("cninfo", title="关于股东权益变动的提示性公告"))
    assert sources._topics(_notice("cninfo", title="关于股东权益变动触及1%刻度的提示性公告")) == {"reduction"}
