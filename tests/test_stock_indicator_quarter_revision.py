"""单季复算只接受截止时点内的可比财报版本。"""

from datetime import date, datetime
from typing import Any, NoReturn

import pytest

from client.services import stock_indicator_quarter_revision as revision
from client.services.market_disclosure_sources import Disclosure
from client.services.report_dates import BEIJING


_PUBLISHED = datetime(2026, 4, 30, 18, 20, 27, tzinfo=BEIJING)
_AFTER = datetime(2026, 5, 6, 23, 59, 59, tzinfo=BEIJING)
_NOTICE = "https://static.cninfo.com.cn/finalpage/2026-04-30/1225273122.PDF"
_NOTICE_PAGES = [
    "证券代码：000858    证券简称：五粮液\n"
    "关于前期会计差错更正的公告\n"
    "本次会计差错更正仅影响公司2025年第一季度、半年度和第\n"
    "三季度合并资产负债表与合并利润表的部分项目，不影响现金流量表\n列示。",
    "（一）对2025年一季度合并财务报表的影响\n"
    "1.合并资产负债表\n"
    "2.合并利润表\n单位：元\n"
    "报表项目 原列报金额 调整金额 重述后金额\n"
    "其中：营业收入 36,940,356,116.35 -19,854,590,458.40 17,085,765,657.95\n"
    "（二）1.归属于母公司股东的 14,860,265,752.48 -10,443,952,704.07 4,416,313,048.41\n"
    "净利润",
    "（二）对2025年半年度合并财务报表的影响\n"
    "1.合并资产负债表\n"
    "2.合并利润表\n单位：元\n"
    "报表项目 原列报金额 调整金额 重述后金额\n"
    "其中：营业收入 52,770,984,383.52 -29,261,012,334.87 23,509,972,048.65",
    "（二）1.归属于母公司股东的净 19,491,942,398.53 -14,868,091,683.40 4,623,850,715.13\n"
    "利润",
]


def _filing(month: int, adjusted: bool) -> dict[str, Any]:
    periods = {3: ("2025-03-31", "2025-04-26", "1223311586", "1225273125"),
               6: ("2025-06-30", "2025-08-28", "1224596951", "1225273126")}
    period, day, original_id, adjusted_id = periods[month]
    day, identifier = ("2026-04-30", adjusted_id) if adjusted else (day, original_id)
    return {"symbol": "000858.SZ", "report_period": period, "date": day, "source": "cninfo",
            "published_at": _PUBLISHED.isoformat() if adjusted else None, "revision": "after" if adjusted else "before",
            "url": f"https://static.cninfo.com.cn/finalpage/{day}/{identifier}.PDF", "announcement_id": identifier}


def _metrics(*, half: bool) -> dict[str, dict[str, str]]:
    values = ("23509972048.65", "4623850715.13", "100") if half else ("17085765657.95", "4416313048.41", "20")
    return {name: {"current": value, "unit": "元"}
            for name, value in zip(("revenue", "parent_net_profit", "operating_cashflow"), values, strict=True)}


def _unexpected(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise AssertionError("本场景不应访问该数据源")


def _notice(published: datetime = _PUBLISHED) -> Disclosure:
    return Disclosure("cninfo", "1225273122", "000858.SZ", "关于前期会计差错更正的公告", date(2026, 4, 30),
                      published, _NOTICE)


def test_origin_and_mixed_versions_are_distinguished_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """原版对允许计算，任一算项已更正时不得和原版混算。"""
    monkeypatch.setattr(revision, "fetch_disclosures", _unexpected)

    original = revision.quarter_revision_evidence(
        _filing(6, False), _filing(3, False), _metrics(half=True), _metrics(half=False), _AFTER, local_only=False)
    mixed = revision.quarter_revision_evidence(
        _filing(6, True), _filing(3, False), _metrics(half=True), _metrics(half=False), _AFTER, local_only=False)

    assert original == {"revenue": [], "parent_net_profit": [], "operating_cashflow": []}
    assert mixed == {}


def test_revision_notice_verifies_each_metric_and_actual_operand_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """更正后的数值须逐项与公告相同，使用实际对应页。"""
    archived: list[dict[str, Any]] = []
    monkeypatch.setattr(revision, "_read_archived_report", lambda *_a, **_k: None)
    monkeypatch.setattr(revision, "fetch_disclosures", lambda *_a: ([_notice()], True))
    monkeypatch.setattr(revision, "_notice_pages", lambda _url: (_NOTICE_PAGES, "e" * 64))
    monkeypatch.setattr(revision, "_save_evidence", lambda _filing, _kind, proof: archived.append(proof))

    evidence = revision.quarter_revision_evidence(
        _filing(6, True), _filing(3, True), _metrics(half=True), _metrics(half=False), _AFTER, local_only=False)
    asserted = _metrics(half=True)
    asserted["revenue"]["current"] = "23509972048.66"
    changed = revision.quarter_revision_evidence(
        _filing(6, True), _filing(3, True), asserted, _metrics(half=False), _AFTER, local_only=False)

    assert [(item["url"], item["page"]) for item in evidence["revenue"]] == [(_NOTICE, 3), (_NOTICE, 2)]
    assert [item["page"] for item in evidence["parent_net_profit"]] == [4, 2]
    assert [item["page"] for item in evidence["operating_cashflow"]] == [1]
    assert "revenue" not in changed
    assert archived[0]["original_url"] == _NOTICE


def test_late_revision_notice_cannot_support_visible_filings(monkeypatch: pytest.MonkeyPatch) -> None:
    """财报已经披露时也必须单独检验更正公告的可见时间。"""
    monkeypatch.setattr(revision, "_read_archived_report", lambda *_a, **_k: None)
    cutoff = _PUBLISHED.replace(second=30)
    monkeypatch.setattr(revision, "fetch_disclosures", lambda *_a: ([_notice(_PUBLISHED.replace(second=31))], True))
    monkeypatch.setattr(revision, "_notice_pages", _unexpected)

    evidence = revision.quarter_revision_evidence(
        _filing(6, True), _filing(3, True), _metrics(half=True), _metrics(half=False), cutoff, local_only=False)

    assert evidence == {}


def test_local_only_requires_matching_archived_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅本地查询核对公告归档时间和另一算项身份。"""
    archives: list[dict[str, Any]] = []
    monkeypatch.setattr(revision, "fetch_disclosures", lambda *_a: ([_notice()], True))
    monkeypatch.setattr(revision, "_notice_pages", lambda _url: (_NOTICE_PAGES, "e" * 64))
    monkeypatch.setattr(revision, "_save_evidence", lambda _filing, _kind, proof: archives.append(proof))
    seen: list[datetime | None] = []

    def read_archive(_filing: dict[str, Any], held_at: datetime | None, *, kind: str) -> dict[str, Any] | None:
        seen.append(held_at)
        return archives[0] if archives else None

    monkeypatch.setattr(revision, "_read_archived_report", read_archive)
    upper, lower = _filing(6, True), _filing(3, True)
    args = (upper, lower, _metrics(half=True), _metrics(half=False), _AFTER)
    baseline = revision.quarter_revision_evidence(*args, local_only=False)
    monkeypatch.setattr(revision, "fetch_disclosures", _unexpected)
    actual = revision.quarter_revision_evidence(*args, local_only=True)
    other = {**lower, "announcement_id": "1225273999", "url": lower["url"].replace("1225273125", "1225273999")}
    unmatched = revision.quarter_revision_evidence(
        upper, other, _metrics(half=True), _metrics(half=False), _AFTER, local_only=True)

    assert actual == baseline and actual
    assert seen[-2:] == [_AFTER, _AFTER]
    assert unmatched == {}
