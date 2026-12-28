"""机构调研正式目录、历史可见性和同版切换契约。"""
from dataclasses import replace
from datetime import date, datetime, time
from hashlib import sha256

import pytest

from client.services import company_ir_sources as ir
from client.services.company_event_contract import EventDocument
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError

SYMBOL = "300308.SZ"
DAY = date(2026, 10, 29)
PUB = datetime(2026, 10, 29, 23, 0, 33, tzinfo=BEIJING)
AFTER = datetime.combine(DAY, time.max, BEIJING)
NOW = datetime(2026, 11, 1, 8, tzinfo=BEIJING)
TITLE = "中际旭创：投资者关系活动记录表20261029"
MAIN = "https://static.cninfo.com.cn/finalpage/2026-10-29/1225645972.PDF"
MIRROR = "https://file.finance.sina.com.cn/real-path/12681114.PDF"
ALT = "https://static.cninfo.com.cn/finalpage/2026-10-29/alternate.PDF"
RAW = b"%PDF-1.7 Original official bytes"
SHA = sha256(RAW).hexdigest()
PAGES = ("证券代码：300308 中际旭创股份有限公司 投资者关系活动记录表 编号：2026-009", "A2：不量化占比。问答讨论了 H 股股份回购与港元。关于参加网上集体接待日活动的公告")


def article(**values: object) -> ir.IrDisclosure:
    """构造可见性与版本切换的轻量目录夹具。"""
    return replace(ir.IrDisclosure("cninfo", "1225645972", SYMBOL, TITLE, DAY, PUB, MAIN, precision="second"), **values)


def setup_sources(monkeypatch: pytest.MonkeyPatch, *, primary: tuple[ir.IrDisclosure, ...] = (),
                  backup: tuple[ir.IrDisclosure, ...] = (), archive: ir.IrArchive | None = None,
                  main_ok: bool = False, mirrors: tuple[str, ...] = ()) -> list[str]:
    """只替换当前进程的传输边界，不改变历史逻辑与版本选择。"""
    visited: list[str] = []

    def directory(source: str, symbol: str, since: date, until: date) -> tuple[list[ir.IrDisclosure], bool]:
        if source == "cninfo" and not primary:
            raise MarketReadError("source_unavailable")
        return list(primary if source == "cninfo" else backup if source == "szse_ir" else ()), True

    def pdf(url: str) -> bytes:
        visited.append(url)
        if url == MAIN and not main_ok:
            raise MarketReadError("source_unavailable")
        return RAW

    monkeypatch.setattr(ir, "_now", lambda: NOW)
    monkeypatch.setattr(ir, "_read_ir_archive", lambda *args, **kwargs: archive or ir.IrArchive())
    monkeypatch.setattr(ir, "_write_ir_archive", lambda *args, **kwargs: None)
    monkeypatch.setattr(ir, "_fetch_catalog", directory)
    monkeypatch.setattr(ir, "_pdf_bytes", pdf)
    monkeypatch.setattr(ir, "_page_texts", lambda raw: PAGES)
    monkeypatch.setattr(ir, "_find_sina_mirrors", lambda a: list(mirrors))
    monkeypatch.setattr(ir, "_sina_candidates", lambda *args: [])
    return visited


def read(cutoff: datetime = AFTER, *, local_only: bool = False) -> ir.IrRead:
    """从正式目录到正文的实际业务入口。"""
    return ir.read_ir_documents(SYMBOL, DAY, cutoff, explicit_cutoff=True, local_only=local_only)


@pytest.mark.parametrize("precision, published, before, after", [
    ("second", PUB, PUB.replace(second=32), PUB),
    ("minute", PUB.replace(second=0), PUB.replace(second=59), PUB.replace(minute=1, second=0)),
    ("date", None, PUB, AFTER),
    ("date", PUB.replace(hour=0, minute=0, second=0), PUB, AFTER),
])
def test_public_boundary(precision: str, published: datetime | None, before: datetime, after: datetime) -> None:
    """秒级闭区间，分钟完整结束，零点占位只视为日期。"""
    candidate = article(precision=precision, published_at=published)

    assert not ir.ir_visible(candidate, before, explicit_cutoff=True)
    assert ir.ir_visible(candidate, after, explicit_cutoff=True)
    assert ir.ir_public_boundary(candidate) == after


def test_only_current_observation_can_relax_minute_precision() -> None:
    """历史回看不用稍后已见的目录突破原公开时间精度。"""
    candidate = article(precision="minute", published_at=PUB.replace(second=0))
    assert not ir.ir_visible(candidate, PUB, explicit_cutoff=True, observed_at=PUB)
    assert not ir.ir_visible(candidate, PUB.replace(second=30), explicit_cutoff=False, observed_at=PUB)
    assert ir.ir_visible(candidate, PUB, explicit_cutoff=False, observed_at=PUB)


def test_exact_second_filters_before_any_pdf_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """收益项的实际报时不能被公告时间前一秒的请求提前读到。"""
    visited = setup_sources(monkeypatch, primary=(article(),), main_ok=True)

    old = read(PUB.replace(second=32))
    assert not old.records and not old.documents and not visited
    assert all(MAIN not in str(receipt) for receipt in old.attempts)

    current = read(PUB)
    assert visited == [MAIN]
    assert current.documents[0].document_hash == SHA
    assert current.records[0].precision == "second"


def test_notice_visible_before_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """已见预告独立返回，不把后发纪要纳入正文队列。"""
    notice = article(upstream_id="other", url=ALT, title="关于参加网上集体接待日活动的公告",
                     published_at=PUB.replace(hour=10), variant="notice")
    visited = setup_sources(monkeypatch, primary=(notice, article()), main_ok=True)

    result = read(PUB.replace(hour=16))

    assert visited == [ALT]
    assert not result.records and not result.documents
    assert [a.upstream_id for a in result.notices] == [notice.upstream_id]
    assert len(result.notice_documents) == 1


def test_ordinary_directory_cannot_certify_activity_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通公告目录成功也不能替补活动目录负向覆盖。"""
    visited = setup_sources(monkeypatch)
    coverage_reader = ir._fetch_catalog

    def fetch(source: str, symbol: str, since: date, until: date) -> tuple[list[ir.IrDisclosure], bool]:
        if source == "szse_ir":
            return [], False
        return coverage_reader(source, symbol, since, until)

    monkeypatch.setattr(ir, "_fetch_catalog", fetch)

    result = read()

    assert not result.complete and not result.records and not visited
    assert any(item["source"] == "szse" and item["complete"] for item in result.coverage)
    assert not any(item["category"] == "activity" and item["complete"] for item in result.coverage)


def test_warm_archive_after_failed_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    """已留存同版正文从归档补齐，保留主原文失败回执。"""
    saved = article(archived_at=NOW)
    copy = EventDocument(saved, PAGES, SHA, NOW)
    archive = ir.IrArchive(records=(saved,), documents=(copy,))
    visited = setup_sources(monkeypatch, primary=(article(),), archive=archive)

    result = read()

    assert visited == [MAIN]
    assert result.documents[0].pages == PAGES
    assert result.documents[0].article.archived_at == NOW
    assert any(row["source"] == "cninfo" and row["kind"] == "pdf" and row["status"] == "failed"
               for row in result.attempts)
    assert any(row["source"] == "archive" and row["status"] == "ok" for row in result.attempts)


def test_formal_same_edition_requires_reliable_correspondence(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅有同标题不触发冷归档的正式同版切换。"""
    alternate = article(source="szse_ir", upstream_id="alternative", url=ALT)
    visited = setup_sources(monkeypatch, primary=(article(),), backup=(alternate,))

    result = read()

    assert all(doc.article.upstream_id != article().upstream_id for doc in result.documents)
    assert MAIN in visited
    linked = replace(alternate, edition_of="cninfo:1225645972")
    visited = setup_sources(monkeypatch, primary=(article(),), backup=(linked,))

    result = read()

    assert MAIN in visited and ALT in visited
    assert len(result.documents) == 1
    assert result.documents[0].article.actual_url == ALT
    assert result.documents[0].article.published_at == PUB


@pytest.mark.parametrize("expected", [SHA, "0" * 64])
def test_cold_mirror_requires_same_digest(expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """镜像内容只能借用已经核实的目录时点和正式摘要。"""
    archive = ir.IrArchive(hashes={("cninfo", "1225645972"): {expected}})
    visited = setup_sources(monkeypatch, primary=(article(),), archive=archive, mirrors=(MIRROR,))

    result = read()

    assert visited == [MAIN, MIRROR]
    assert len(result.records) == 1
    if expected == SHA:
        assert result.documents[0].article.source == "cninfo"
        assert result.documents[0].article.actual_url == MIRROR
        assert result.documents[0].article.published_at == PUB
        assert result.documents[0].document_hash == SHA
    else:
        assert not result.documents


def test_strict_local_late_archive_never_replays(monkeypatch: pytest.MonkeyPatch) -> None:
    """正文虽然在历史已公开，严格本地回看仍排除后来才取得的内容。"""
    saved = article(archived_at=NOW, observed_at=NOW)
    doc = EventDocument(saved, PAGES, SHA, NOW)
    visited = setup_sources(monkeypatch, archive=ir.IrArchive(records=(saved,), documents=(doc,)))

    result = read(local_only=True)

    assert not result.documents and not result.records and not visited



def test_daily_live_observation_overrides_date_only_at_current_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘中首次看见今日条目时记录本轮观察值，历史回看继续按日终。"""
    candidate = replace(article(), published_at=None, precision="date")
    observed = PUB.replace(hour=16, minute=1)
    visited = setup_sources(monkeypatch, primary=(candidate,), main_ok=True)
    monkeypatch.setattr(ir, "_now", lambda: observed)
    earlier = observed.replace(minute=0)

    historical = read(earlier)
    assert not historical.documents and not visited

    current = ir.read_ir_documents(SYMBOL, DAY, earlier, explicit_cutoff=False, local_only=False)
    assert len(current.documents) == 1 and visited == [MAIN]
    assert current.documents[0].article.observed_at == observed


def test_identical_body_from_distinct_official_ids_is_one_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    """多个正式链接实读得到同一文件时，目录和正文同时去重。"""
    alternate = article(upstream_id="alternate", url=ALT)
    visited = setup_sources(monkeypatch, primary=(article(), alternate), main_ok=True)

    result = read()

    assert sorted(visited) == sorted([MAIN, ALT])
    assert len(result.documents) == len(result.records) == 1
    assert result.records[0].upstream_id == result.documents[0].article.upstream_id


@pytest.mark.parametrize("value,server_day,expected,precision", [
    ("2026年11月10日 09:06", None, "2026-11-10T09:06:00+08:00", "minute"),
    ("2026-11-10 09:06:59", None, "2026-11-10T09:06:59+08:00", "second"),
    ("2026年11月10日", None, None, "date"),
    ("昨天 09:06", date(2026, 11, 11), "2026-11-10T09:06:00+08:00", "minute"),
])
def test_exchange_interaction_uses_displayed_time(value: str, server_day: date | None, expected: str | None,
                                                  precision: str) -> None:
    """官方公司发布用页面时间，保留日、分、秒与相对日期的证据精度。"""
    official_day, stamp, authority = ir._feed_time(value, server_day)

    assert official_day == date(2026, 11, 10) and authority == precision
    assert (stamp.isoformat() if stamp else None) == expected



def test_cninfo_publication_day_is_independent_of_attachment_path() -> None:
    """巨潮按返回的实际公布日期过滤，路径日期不能充当早一期的公开证据。"""
    day_after = date(2026, 10, 30)
    stamp = datetime(2026, 10, 30, 0, 12, 13, tzinfo=BEIJING)
    row = {"secCode": "300308", "announcementTitle": TITLE, "announcementId": "1225645972",
           "adjunctUrl": "finalpage/2026-10-29/1225645972.PDF",
           "announcementTime": int(stamp.timestamp() * 1000)}

    rejected, old_complete = ir._cninfo_ir_records(SYMBOL, DAY, DAY, [row])
    accepted, new_complete = ir._cninfo_ir_records(SYMBOL, day_after, day_after, [row])
    missing, missing_complete = ir._cninfo_ir_records(SYMBOL, DAY, DAY, [{**row, "announcementTime": None}])

    assert not rejected and not old_complete
    assert len(accepted) == 1 and new_complete
    assert accepted[0].disclosure_date == day_after and accepted[0].published_at == stamp
    assert accepted[0].url == MAIN
    assert not missing and not missing_complete



def archived_coverage() -> tuple[dict[str, object], ...]:
    """固定该范围有目录覆盖，正文需要独立取证。"""
    return ({"source": "archive", "category": "activity", "complete": True,
             "from": DAY.isoformat(), "through": AFTER.isoformat()},)


def test_archive_catalog_without_body_does_not_skip_live_specialized_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """主目录失败时，只有正式目录的归档仍要尝试专项公告源。"""
    saved = article(source="szse_ir", archived_at=NOW)
    archive = ir.IrArchive(records=(saved,), coverage=archived_coverage())
    visited = setup_sources(monkeypatch, backup=(saved,), archive=archive, main_ok=True)

    result = read()

    assert visited == [MAIN] and len(result.documents) == 1
    assert any(row["source"] == "szse_ir" and row["kind"] == "directory" and row["status"] == "ok"
               for row in result.attempts)


def test_formal_archived_catalog_reopens_original_when_online_catalog_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通回看能从已核的历史正式目录重读附件，严格本地需要已有正文。"""
    acquired = PUB.replace(second=40)
    saved = article(archived_at=acquired, observed_at=acquired)
    archive = ir.IrArchive(records=(saved,), coverage=archived_coverage())
    visited = setup_sources(monkeypatch, archive=archive, main_ok=True)

    strict = read(local_only=True)
    assert not strict.documents and not visited

    result = read()
    assert visited == [MAIN] and len(result.documents) == 1
    assert result.documents[0].article.published_at == PUB



def test_verified_page_equivalence_does_not_archive_a_second_conflicting_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    """同版 PDF 包装字节变化经逐页校对后，当轮交付仍沿用唯一已归档正文。"""
    saved = article(archived_at=NOW)
    archive = ir.IrArchive(records=(saved,), documents=(EventDocument(saved, PAGES, SHA, NOW),))
    setup_sources(monkeypatch, primary=(article(),), archive=archive, main_ok=True)
    monkeypatch.setattr(ir, "_pdf_bytes", lambda url: RAW + b"\nUpdated PDF packaging")
    writes: list[EventDocument] = []

    def save(symbol: str, records: list[ir.IrDisclosure], documents: list[EventDocument],
             coverage: list[dict[str, object]]) -> None:
        writes.extend(documents)

    monkeypatch.setattr(ir, "_write_ir_archive", save)

    result = read()

    assert result.documents[0].verification == "content_match"
    assert result.documents[0].document_hash != SHA and not writes
