"""公开盘后复盘的只读取证、出稿门槛与历史截点。"""
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest

from client.services import report_review
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

DAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 18, 0, tzinfo=BEIJING)
CALENDAR = VerifiedTradingDays(VERIFIED_SOURCE, tuple(DAY - timedelta(days=n) for n in range(10, -1, -1)))


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """固定交易日，提供精确的分项就绪状态和独立的发布存储。"""
    from types import SimpleNamespace

    monkeypatch.setattr(report_review, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: CALENDAR))
    monkeypatch.setattr(report_review, "_now", lambda: NOW)
    monkeypatch.setattr(report_review, "read_public_review_archive", lambda *args, **kwargs: None)
    metric = {"value": 1.0, "representative": True, "as_of": str(DAY)}
    market = {"status": "ready", "data": {"r1": metric, "r5": metric, "amount": metric, "breadth": [metric]}}
    groups = {
        group: {
            "returns": {str(n): {"status": "ready"} for n in (1, 5)},
            "funding": {"1": {"status": "partial", "coverage": {"observed_board_count": covered, "board_count": total}},
                        "5": {"status": "partial"}},
            "rows": [],
        }
        for group, covered, total in (("industry", 98, 128), ("concept", 9, 10))
    }
    monkeypatch.setattr(report_review, "_market_section", lambda *args: (market, {"count": 7283, "baseline": 7288, "reason": None}))
    monkeypatch.setattr(report_review, "_rotation_section", lambda *args: {"status": "partial", "data": {"groups": groups}})
    monkeypatch.setattr(report_review, "_brief_section", lambda *args: {"status": "unavailable", "reason": "晨报原记录缺失"})
    monkeypatch.setattr(report_review, "read_review_events", lambda *args: {"status": "empty", "data": {"items": []}})
    return groups


def test_pending_report_returns_verified_facts_without_writing(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, Any],
) -> None:
    monkeypatch.setattr(report_review, "save_review_archive", lambda *args: pytest.fail("查询不能归档"))

    read = report_review.read_post_market_review(trade_date=str(DAY))
    generated = report_review.generate_review_report(DAY, now=NOW, calendar=CALENDAR)

    assert read["status"] == generated["status"] == "waiting"
    assert read["report"]["sections"]["market"]["data"]["r1"]["value"] == 1.0
    assert [gap["coverage"]["observed_board_count"] for gap in read["report"]["pending"]] == [98, 9]
    assert generated["saved"] is False


def test_daily_funding_complete_allows_archive_with_five_day_gaps(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, Any],
) -> None:
    for scope in sources.values():
        scope["funding"]["1"]["status"] = "ready"
    saved = []
    def save(day: date, report: dict[str, Any]) -> dict[str, Any]:
        saved.append((day, report))
        return {"trade_date": str(day), "status": "archived", "saved": True, "report": report}
    monkeypatch.setattr(report_review, "save_review_archive", save)

    generated = report_review.generate_review_report(DAY, now=NOW, calendar=CALENDAR)

    assert generated["status"] == "archived"
    assert saved[0][0] == DAY
    assert saved[0][1]["sections"]["rotation"]["data"]["groups"]["industry"]["funding"]["5"]["status"] == "partial"


@pytest.mark.parametrize(("group", "metric", "window", "reason"), [
    ("industry", "returns", "5", "行业5 日收益待核验"),
    ("concept", "returns", "1", "重点概念1 日收益待核验"),
    ("industry", "funding", "1", "行业当日资金待核验"),
])
def test_轮动任务确认必要依据缺失才延后_显式生成仍提供完整证据(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, Any], group: str, metric: str, window: str, reason: str,
) -> None:
    """后台延后时保留缺口说明，显式请求仍读取市场、晨报和事件。"""
    from client.services import report_review_archive, task_registry

    for scope in sources.values():
        scope["funding"]["1"]["status"] = "ready"
    sources[group][metric][window]["status"] = "partial"
    market = Mock(wraps=report_review._market_section)
    events = Mock(wraps=report_review.read_review_events)
    brief = Mock(wraps=report_review._brief_section)
    monkeypatch.setattr(report_review, "_market_section", market)
    monkeypatch.setattr(report_review, "read_review_events", events)
    monkeypatch.setattr(report_review, "_brief_section", brief)
    monkeypatch.setattr(report_review, "save_review_archive", lambda *_: pytest.fail("缺少正式出稿依据不能写入"))
    monkeypatch.setattr(report_review_archive, "has_review_archive", lambda _: False)
    monkeypatch.setattr(task_registry, "datetime", Mock(now=Mock(return_value=NOW)))

    result = task_registry._review_after_rotation(task_registry.TaskContext(), {
        "day_results": {str(DAY): {"status": "partial", "archived": False}},
    })

    outcome = result["public_reviews"][str(DAY)]
    assert outcome["status"] == "waiting" and reason in outcome["reason"]
    market.assert_not_called()
    brief.assert_not_called()
    events.assert_not_called()
    manual = report_review.generate_review_report(DAY, now=NOW, calendar=CALENDAR)
    assert manual["status"] == "waiting" and reason in manual["report"]["reason"]
    assert tuple(manual["report"]["sections"]) == report_review.REPORT_SECTIONS
    assert manual["report"]["sections"]["market"]["status"] == "ready"
    market.assert_called_once_with(DAY, CALENDAR, NOW)


def test_后台非必要窗口不完整仍按同一截止时间核验并正式归档(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, Any],
) -> None:
    """两类当日资金和必需收益窗口齐全时，5 日资金缺失不能阻止发布。"""
    from client.services import report_review_archive, task_registry

    for scope in sources.values():
        scope["funding"]["1"]["status"] = "ready"
    market = Mock(wraps=report_review._market_section)
    rotation = Mock(wraps=report_review._rotation_section)
    save = Mock(return_value={"status": "archived", "saved": True})
    monkeypatch.setattr(report_review, "_market_section", market)
    monkeypatch.setattr(report_review, "_rotation_section", rotation)
    monkeypatch.setattr(report_review, "save_review_archive", save)
    monkeypatch.setattr(report_review_archive, "has_review_archive", lambda _: False)
    monkeypatch.setattr(task_registry, "datetime", Mock(now=Mock(return_value=NOW)))

    result = task_registry._archive_imported_day(task_registry.TaskContext(), DAY)

    assert result == {"status": "archived"}
    rotation.assert_called_once_with(DAY, NOW, False)
    market.assert_called_once_with(DAY, CALENDAR, NOW)
    save.assert_called_once()
    report = save.call_args.args[1]
    assert report["known_at"] == NOW.isoformat() and report["status"] == "ready"
    assert tuple(report["sections"]) == report_review.REPORT_SECTIONS
    assert report["sections"]["rotation"]["data"]["groups"] == sources


def test_轮动读取失败不冒充已确认缺口_核心证据异常仍透传(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, Any],
) -> None:
    from client.services import report_review_archive, task_registry

    market = Mock(wraps=report_review._market_section)
    fatal = report_review.observe.EvidenceError()
    monkeypatch.setattr(report_review, "_market_section", market)
    monkeypatch.setattr(report_review, "_rotation_section", Mock(side_effect=[TimeoutError(), fatal]))
    monkeypatch.setattr(report_review, "save_review_archive", lambda *_: pytest.fail("查询失败不能发布"))
    monkeypatch.setattr(report_review_archive, "has_review_archive", lambda _: False)
    monkeypatch.setattr(task_registry, "datetime", Mock(now=Mock(return_value=NOW)))

    result = task_registry._archive_imported_day(task_registry.TaskContext(), DAY)

    assert result == {"status": "waiting", "reason": "该分项证据读取失败"}
    market.assert_called_once_with(DAY, CALENDAR, NOW)
    with pytest.raises(report_review.observe.EvidenceError) as caught:
        task_registry._archive_imported_day(task_registry.TaskContext(), DAY)
    assert caught.value is fatal


def test_preclose_replay_never_loads_later_evidence(sources: dict[str, Any]) -> None:
    result = report_review.read_post_market_review(trade_date=str(DAY), known_at="2026-12-02T14:59:00+08:00")

    assert result["trade_date"] == str(DAY)
    assert result["status"] == "unavailable"
    assert result["report"] is None


def test_funding_coverage_and_board_evidence_are_independent() -> None:
    coverage = report_review._fund_meta({"coverage": {
        "observed_board_count": 1, "board_count": 2, "ranked_count": 0,
    }})
    window = report_review._pair_window(1, {"rank": 1, "return_pct": 1.0}, {
        "net_inflow_cny": 0.0, "fund_flow_days": [{"net_inflow_cny": 0.0}],
    })

    assert coverage["status"] == "partial"
    assert "ranked_count" not in coverage["coverage"]
    assert window["fund_status"] == "ready" and window["net_inflow_cny"] == 0.0
    assert window["fund_observed_sessions"] == 1
