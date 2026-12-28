"""Spec 133 的公开时点、归批及减持累计契约。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from client.services import stock_unlock_reduction as tool
from client.services.company_event_contract import EventDocument, EventRead
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING

CODE = "688295.SH"
HOLDER = "中建材联合投资有限公司"
OTHER = "连云港鹰游科技有限公司"
PLAN = "2026-006"


def entry(kind: str, published: str, number: str, *, holder: str = HOLDER, plan: str = PLAN,
          topic: str = "reduction", **fields: object) -> tuple[EventDocument, dict[str, Any]]:
    """构造领域合约的记录，PDF 提取由独立测试覆盖。"""
    stamp = datetime(2026, 12, 9, 16, tzinfo=BEIJING)
    doc = EventDocument(Disclosure("cninfo", number, CODE, kind, date.fromisoformat(published), None,
                                    f"https://static.cninfo.com.cn/{number}.PDF"), (), number, stamp)
    evidence = {"source": "cninfo", "url": doc.article.url, "page": 2, "disclosure_date": published,
                "announcement_id": number}
    facts = {key: {"value": value, "unit": None, "raw_value": value, "raw_unit": None, "evidence": evidence}
             for key, value in fields.items()}
    return doc, {"topic": topic, "kind": kind, "announcement_no": number,
                 "plan_no": plan if topic == "reduction" else None, "holder": holder, "facts": facts,
                 "evidence": evidence, "aliases": ["中联投资"] if holder == HOLDER else ["海南鹰游科技有限公司"]}


@pytest.fixture
def records() -> list[tuple[EventDocument, dict[str, Any]]]:
    """使用与正式样本一致的已解析测试输入。"""
    plan = entry("plan", "2026-02-09", PLAN, plan_start="2026-03-10", plan_end="2026-06-09",
                 plan_shares="27000000", plan_ratio="3", related_listing_date="2025-10-09", share_origin="IPO前取得")
    first = entry("progress", "2026-03-27", "2026-018", actual_start="2026-03-26",
                  actual_through="2026-03-26", actual_shares="2359200", actual_methods={"集中竞价": "2359200"})
    second = entry("progress", "2026-05-09", "2026-024", actual_start="2026-03-27",
                   actual_through="2026-05-07", actual_shares="9127400",
                   actual_methods={"集中竞价": "6640800", "大宗交易": "2486600"})
    result = entry("result", "2026-06-10", "2026-027", actual_start="2026-03-26",
                   actual_through="2026-06-03", actual_shares="13972000", actual_amount="781988419.97",
                   remaining_shares="13028000", actual_methods={"集中竞价": "9000000", "大宗交易": "4972000"})
    result[1]["end_reason"] = "expired"
    other = entry("plan", "2026-08-15", "2026-039", holder=OTHER, plan="2026-039",
                  plan_start="2026-09-05", plan_end="2026-12-04", plan_shares="11700000")
    return [plan, first, second, result, other]


def stub(monkeypatch: pytest.MonkeyPatch, rows: list[tuple[EventDocument, dict[str, Any]]],
         *, complete: bool = True) -> list[str]:
    """独立核对截止过滤与选版，不发网络请求。"""
    parsed: list[str] = []
    monkeypatch.setattr(tool, "_now", lambda: datetime(2026, 12, 9, 16, tzinfo=BEIJING))
    monkeypatch.setattr(tool, "read_share_documents",
                        lambda *args, **kwargs: EventRead(tuple(doc for doc, _ in rows), (), (), complete))

    def read(document: EventDocument) -> list[dict[str, Any]]:
        parsed.append(document.article.upstream_id)
        return [data for doc, data in rows if doc == document]

    monkeypatch.setattr(tool, "parse_share_disclosure", read)
    return parsed


def facts(reply: dict[str, Any]) -> dict[str, Any]:
    """返回单一已确认批次的事实供断言。"""
    assert len(reply["results"]) == 1
    return reply["results"][0]["facts"]


def test_progress_and_final_preserve_same_ref_without_double_count(monkeypatch: pytest.MonkeyPatch,
                                                                  records: list[Any]) -> None:
    parsed = stub(monkeypatch, records)
    initial = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-02-10")
    ref = initial["results"][0]["event_ref"]
    assert initial["results"][0]["stage"] == "planned"
    assert "actual_shares" not in facts(initial)
    for when, expected in (("2026-03-27", "2359200"), ("2026-05-09", "11486600"),
                           ("2026-06-09", "11486600"), ("2026-06-10T15:00:00+08:00", "11486600")):
        parsed.clear()
        reply = tool.query_stock_unlock_reduction(CODE, ["reduction"], when, selector={"event_ref": ref})
        assert facts(reply)["actual_shares"]["value"] == expected
        assert "2026-027" not in parsed
        if when.startswith("2026-06"):
            assert reply["results"][0]["stage"] == "expired_pending"
            assert "remaining_shares" not in facts(reply)
    during = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-05-09",
                                               selector={"event_ref": ref}, fields=["remaining_shares"])
    assert facts(during)["remaining_shares"]["value"] == "15513400"
    assert facts(during)["remaining_shares"]["basis"] == "disclosed_gap"
    final = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-06-10", selector={"event_ref": ref})
    assert final["results"][0]["stage"] == "completed"
    assert facts(final)["actual_shares"]["value"] == "13972000"
    assert facts(final)["remaining_shares"]["value"] == "13028000"
    assert facts(final)["remaining_shares"]["basis"] == "unused_on_close"
    assert facts(final)["actual_methods"]["value"] == {"集中竞价": "9000000", "大宗交易": "4972000"}


def test_narrower_trade_window_is_left_unproved(monkeypatch: pytest.MonkeyPatch, records: list[Any]) -> None:
    stub(monkeypatch, records)
    result = tool.query_stock_unlock_reduction(
        CODE, ["reduction"], "2026-06-10", window={"axis": "trade_period", "start": "2026-05-08", "end": "2026-06-03"},
        fields=["actual_shares"])
    assert result["status"] == "partial"
    assert result["results"][0]["stage"] == "completed"
    assert "actual_shares" not in facts(result)
    assert any("完整区间合计 13,972,000 股" in gap for gap in result["results"][0]["gaps"])


def test_ambiguity_and_holder_alias_keep_plans_separate(monkeypatch: pytest.MonkeyPatch, records: list[Any]) -> None:
    stub(monkeypatch, records)
    ambiguous = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-08-16")
    assert ambiguous["status"] == "ambiguous" and ambiguous["results"] == []
    assert {row["holder"] for row in ambiguous["candidates"]} == {HOLDER, OTHER}
    picked = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-08-16",
                                               selector={"holder": "海南鹰游"})
    assert picked["results"][0]["holder"] == OTHER
    assert facts(picked)["plan_shares"]["value"] == "11700000"
    assert "actual_shares" not in facts(picked)


def test_overlapping_non_cumulative_progress_has_no_invented_total(monkeypatch: pytest.MonkeyPatch,
                                                                  records: list[Any]) -> None:
    overlap = entry("progress", "2026-05-12", "2026-025", actual_start="2026-05-02",
                    actual_through="2026-05-10", actual_shares="5000000")
    stub(monkeypatch, [*records, overlap])
    reply = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-05-12", fields=["actual_shares"])
    assert reply["status"] == "partial"
    assert "actual_shares" not in facts(reply)
    assert len(reply["results"][0]["segments"]) == 3


def test_lockup_and_listing_use_same_ref_only_at_eligible_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    early = entry("lockup", "2025-10-21", "issue", topic="unlock", holder="", registration_date="2025-10-16",
                  issued_shares="3334946", lock_months="6")
    late = entry("listing", "2026-04-09", "2026-009", topic="unlock", holder="", registration_date="2025-10-16",
                 listing_date="2026-04-16", unlock_shares="3334946", total_share_ratio="0.79",
                 holders=[{"name": "广发基金管理有限公司", "listed_shares": "1010861", "remaining_restricted_shares": "0"}])
    parsed = stub(monkeypatch, [early, late])
    result = tool.query_stock_unlock_reduction(CODE, ["unlock"], "2026-04-09",
                                               selector={"recency": "next"}, fields=["listing_date", "unlock_shares"])
    ref = result["results"][0]["event_ref"]
    assert facts(result)["unlock_shares"]["value"] == "3334946"
    parsed.clear()
    replay = tool.query_stock_unlock_reduction(CODE, ["unlock"], "2026-04-09T15:00:00+08:00",
                                               selector={"event_ref": ref}, fields=["listing_date", "unlock_shares"])
    assert replay["results"][0]["stage"] == "lockup"
    assert facts(replay)["issued_shares"]["value"] == "3334946"
    assert "unlock_shares" not in facts(replay)
    assert parsed == ["issue"]


def test_explicit_zero_versus_missing_and_unsupported_arguments(monkeypatch: pytest.MonkeyPatch,
                                                              records: list[Any]) -> None:
    zero = entry("result", "2026-06-10", "2026-028", actual_shares="0")
    zero[1]["end_reason"] = "not_executed"
    stub(monkeypatch, [records[0], zero])
    result = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-06-10", fields=["actual_shares"])
    assert facts(result)["actual_shares"]["value"] == "0"
    assert result["results"][0]["stage"] == "not_executed"
    assert tool.query_stock_unlock_reduction("588000.SH", ["unlock"])["status"] == "invalid_request"
    assert tool.query_stock_unlock_reduction(CODE, ["unlock"], "2026-04-09T15:00")["status"] == "invalid_request"


def test_corrected_listing_resolves_against_original_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """更正只替换所指字段，历史截点保留更正前版本。"""
    approval = entry("listing", "2026-04-09", "2026-009", topic="unlock", holder="",
                     registration_date="2025-10-16", listing_date="2026-04-16", unlock_shares="3334946")
    update = entry("listing", "2026-04-10", "2026-011", topic="unlock", holder="", listing_date="2026-04-17")
    update[1].update(correction=True, replaces="2026-009")
    stub(monkeypatch, [approval, update])

    prior = tool.query_stock_unlock_reduction(CODE, ["unlock"], "2026-04-09")
    replay = tool.query_stock_unlock_reduction(CODE, ["unlock"], "2026-04-10",
                                               selector={"event_ref": prior["results"][0]["event_ref"]})

    assert facts(prior)["listing_date"]["value"] == "2026-04-16"
    assert facts(replay)["listing_date"]["value"] == "2026-04-17"
    assert facts(replay)["unlock_shares"]["value"] == "3334946"
    assert facts(replay)["listing_date"]["evidence"]["announcement_id"] == "2026-011"
    assert facts(replay)["unlock_shares"]["evidence"]["announcement_id"] == "2026-009"


def test_conflicting_date_only_result_keeps_shared_facts(
    monkeypatch: pytest.MonkeyPatch, records: list[tuple[EventDocument, dict[str, Any]]]
) -> None:
    """同日正式结果无可核先后且数量冲突，已核营业统计期仍可交付。"""
    other = entry("result", "2026-06-10", "2026-033", actual_start="2026-03-26", actual_through="2026-06-03",
                  actual_shares="14000000", remaining_shares="13000000")
    stub(monkeypatch, [*records[:4], other])

    out = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-06-10", selector={"holder": HOLDER})

    assert out["status"] == "partial"
    assert "actual_shares" not in facts(out)
    assert "remaining_shares" not in facts(out)
    assert facts(out)["actual_through"]["value"] == "2026-06-03"
    assert any("版本" in gap for gap in out["results"][0]["gaps"])


def test_first_trading_day_preserves_official_weekend_window(
    monkeypatch: pytest.MonkeyPatch, records: list[tuple[EventDocument, dict[str, Any]]]
) -> None:
    """用已核开市日回答首个交易日，同时保留公告窗口起日。"""
    stub(monkeypatch, records)
    days = (date(2026, 9, 4), date(2026, 9, 7), date(2026, 9, 8))
    monkeypatch.setattr(tool, "_trading_days", lambda: days)

    out = tool.query_stock_unlock_reduction(CODE, ["reduction"], "2026-08-16",
                                           selector={"holder": OTHER}, fields=["plan_first_trade_day"])

    assert facts(out)["plan_first_trade_day"]["value"] == "2026-09-07"
    assert facts(out)["plan_start"]["value"] == "2026-09-05"
    assert facts(out)["plan_end"]["value"] == "2026-12-04"


def test_stock_capital_read_failure_keeps_official_unlock_ratio(monkeypatch: pytest.MonkeyPatch) -> None:
    """股本库暂不可读时保留正式上市公告的总股本比例。"""
    from pymysql import OperationalError

    from client.services import stock_indicator_capital

    approval = entry("listing", "2026-04-09", "2026-009", topic="unlock", holder="",
                     listing_date="2026-04-16", unlock_shares="3334946", total_share_ratio="0.79")
    stub(monkeypatch, [approval])
    monkeypatch.setattr(tool, "_trading_days", lambda: (date(2026, 4, 15), date(2026, 4, 16)))

    def blocked(*args: Any) -> dict[str, Any]:
        raise OperationalError(2003, "本地测试股本库未连接")

    monkeypatch.setattr(stock_indicator_capital, "capital_fields", blocked)

    out = tool.query_stock_unlock_reduction(CODE, ["unlock"], "2026-04-16", fields=["float_share_ratio"])

    assert out["status"] == "partial"
    assert facts(out)["total_share_ratio"]["value"] == "0.79"
    assert "float_share_ratio" not in facts(out)
