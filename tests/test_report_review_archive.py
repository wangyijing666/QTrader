"""Spec 112：隔离库验证历史复盘只读、首次保存及预览。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Iterator

import pytest

from client.services.db_pool import execute_query, execute_write
from client.services.report_analysis import PositionSnapshot
from client.services.report_dates import BEIJING
from client.services.report_positions import save_position_snapshot
from client.services.report_review_archive import (
    CREATE_REVIEW_ARCHIVE, PUBLIC_REVIEW_SCHEMA, read_public_review_archive, read_review_archive,
    review_dates_in_range, save_first_historical_review,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def days() -> Iterator[tuple[date, ...]]:
    """使用专用历史日期并清理用例记录。"""
    selected = tuple(date(2001, 2, n) for n in range(19, 23))
    execute_write(CREATE_REVIEW_ARCHIVE)
    yield selected
    for table in ("review_daily_archive", "review_market_daily", "review_position_daily"):
        execute_write(f"DELETE FROM {table} WHERE trade_date IN (%s,%s,%s,%s)", selected)
    execute_write("DELETE FROM plan_reviews WHERE review_date IN (%s,%s,%s,%s)", selected)


def _report(day: date, metric: int) -> dict:
    return {"trade_date": str(day), "mode": "historical_recalculation", "status": "ready",
            "layers": {"market": {"status": "available", "value": metric},
                       "plans": {"status": "no_effective_plans"}}}


def test_historical_report_stays_frozen_and_legacy_is_never_overwritten(
    days: tuple[date, ...]
) -> None:
    saved, legacy, empty, _ = days
    snapshot = PositionSnapshot(datetime.combine(saved, datetime.min.time(), BEIJING).replace(hour=16),
                                "QMT", (), "test")
    save_position_snapshot(saved, snapshot)
    assert read_review_archive(saved)["status"] == "not_archived"

    first = save_first_historical_review(saved, _report(saved, 2))
    preview = save_first_historical_review(saved, _report(saved, 4))
    assert first["saved"] and preview["status"] == "preview"
    assert preview["report"]["layers"]["market"]["value"] == 4
    frozen = read_review_archive(saved)
    assert frozen["report"]["layers"]["market"]["value"] == 2
    assert frozen["report"]["layers"]["plans"]["status"] == "no_effective_plans"

    execute_write("INSERT INTO review_market_daily (trade_date,tone) VALUES (%s,'旧报告')", (legacy,))
    assert save_first_historical_review(legacy, _report(legacy, 5))["status"] == "preview"
    observed = read_review_archive(legacy)
    assert observed["status"] == "legacy"
    assert observed["layers"]["market"]["data"]["tone"] == "旧报告"
    assert observed["layers"]["plans"]["status"] == "not_generated"
    assert read_review_archive(empty)["status"] == "not_archived"
    assert review_dates_in_range(saved, empty) == {saved: "legacy", legacy: "legacy"}
    assert review_dates_in_range(legacy, empty) == {legacy: "legacy"}


def test_concurrent_historical_builds_cannot_replace_each_other(days: tuple[date, ...]) -> None:
    day = days[-1]
    execute_write(
        "INSERT INTO plan_reviews (review_date,stock_code,verdict,summary) VALUES (%s,%s,%s,%s)",
        (day, "600000.SH", "legacy", "独立计划记录"),
    )
    published = datetime(2001, 2, 22, 18, tzinfo=BEIJING)

    def public_report(value: int) -> dict:
        return {"trade_date": str(day), "mode": "historical_recalculation", "status": "ready",
                "schema_version": PUBLIC_REVIEW_SCHEMA, "generated_at": published.isoformat(),
                "sections": {"market": {"status": "ready", "data": {"value": value}}}}

    with ThreadPoolExecutor(2) as worker:
        results = list(worker.map(lambda value: save_first_historical_review(day, public_report(value)), (10, 20)))
    assert sorted(item["status"] for item in results) == ["archived", "preview"]
    assert read_public_review_archive(day, published)["report"] == next(item["report"] for item in results if item["saved"])
    assert read_public_review_archive(day, published.replace(hour=17)) is None
    assert review_dates_in_range(day, date(2001, 2, 23)) == {day: "archived"}


def test_single_layer_read_failure_remains_visible(
    days: tuple[date, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    day = days[1]
    execute_write("INSERT INTO review_market_daily (trade_date,tone) VALUES (%s,'旧报告')", (day,))

    def query(sql: str, params: tuple = ()) -> list[dict]:
        if "FROM plan_reviews" in sql:
            raise ConnectionError("读计划层失败")
        return execute_query(sql, params)

    monkeypatch.setattr("client.services.report_review_archive.execute_query", query)
    observed = read_review_archive(day)
    assert observed["status"] == "legacy"
    assert observed["layers"]["plans"]["status"] == "read_failed"
    assert observed["layers"]["stocks"]["status"] == "not_generated"


def test_plan_only_legacy_archive_blocks_first_build(days: tuple[date, ...]) -> None:
    day, previous = days[1], days[0]
    execute_write(
        "INSERT INTO plan_reviews (review_date,stock_code,verdict,summary) VALUES (%s,%s,%s,%s)",
        (day, "600000.SH", "legacy", "原始计划复盘"),
    )
    execute_write("INSERT INTO review_market_daily (trade_date,tone) VALUES (%s,'前一日市场')", (previous,))

    observed = read_review_archive(day)

    assert observed["trade_date"] == str(day)
    assert observed["status"] == "legacy"
    assert observed["layers"]["market"]["status"] == "not_generated"
    [item] = observed["layers"]["plans"]["data"]["items"]
    assert item["summary"] == "原始计划复盘" and item["legacy"]
    assert save_first_historical_review(day, _report(day, 2))["status"] == "preview"
    assert read_review_archive(day) == observed


def test_formal_brief_preserves_first_published_observation(days: tuple[date, ...]) -> None:
    """以真实隔离库核对首份晨报与可见时间。"""
    from client.services.report_brief_archive import publish_formal_brief, read_formal_brief

    day = days[1]
    published = datetime(2001, 2, 20, 8, 45, tzinfo=BEIJING)
    report = {"trade_date": str(day), "market_as_of": str(days[0]), "mode": "formal",
              "status": "available", "rotation": {"stages": [{"watch": "原观察"}]}}

    first = publish_formal_brief(report, published)
    try:
        later = {**report, "rotation": {"stages": [{"watch": "后来观察"}]}}
        assert publish_formal_brief(later, published.replace(minute=46)) == first
        assert read_formal_brief(day, published.replace(minute=44)) is None
        assert read_formal_brief(day, published) == first
        assert first["rotation"]["stages"][0]["watch"] == "原观察"
    finally:
        execute_write("DELETE FROM brief_formal_archive WHERE trade_date=%s", (day,))


def test_brief_backfill_keeps_first_market_snapshot_and_uses_it_for_history(
    days: tuple[date, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际数据库重复归档保留首次快照，读取历史晨报时直接取已保存结果。"""
    from types import SimpleNamespace
    from client.services import report_brief, report_brief_archive
    from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

    _, as_of, day, end = days
    report = {"trade_date": str(day), "market_as_of": str(as_of), "mode": "market_recalculation",
              "status": "available", "generated_at": "2026-12-01T23:00:00+08:00", "market": {"signal": 4},
              "rotation": {"trade_date": str(as_of), "groups": {"industry": {"version": "117.2-r1"}}}}
    try:
        assert report_brief_archive.save_brief_archive(day, report)
        assert not report_brief_archive.save_brief_archive(day, {**report, "market": {"signal": 9}})
        assert report_brief_archive.brief_archive_dates_in_range(as_of, end) == {day: str(as_of)}
        calendar = VerifiedTradingDays(VERIFIED_SOURCE, days)
        monkeypatch.setattr(report_brief, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
        monkeypatch.setattr(report_brief, "_now", lambda: datetime(2001, 2, 22, 16, tzinfo=BEIJING))
        monkeypatch.setattr(report_brief, "read_brief_rotation", lambda *_: pytest.fail("已有轮动归档须保留原修订"))
        assert report_brief.build_report_brief(day) == {**report, "archived": True}
    finally:
        execute_write("DELETE FROM brief_market_archive WHERE trade_date=%s", (day,))


def test_manual_brief_calendar_prevents_repeat_backfill(days: tuple[date, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    """无调度记录的正式原稿可在月历查到，补全重试保留原稿。"""
    from flask import Flask
    from client.app.data_center_api import data_center_bp
    from client.services import data_center, report_backfill
    from client.services.report_brief_archive import publish_formal_brief, read_brief_archive
    from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

    day = days[1]
    at = datetime(2001, 2, 20, 8, 45, tzinfo=BEIJING)
    report = {"trade_date": str(day), "market_as_of": str(days[0]), "mode": "formal", "status": "available"}
    cal = VerifiedTradingDays(VERIFIED_SOURCE, days)
    monkeypatch.setattr(data_center, "_verified_days", lambda: cal)
    monkeypatch.setattr(data_center, "_report_runs", lambda *_: {})
    app = Flask(__name__)
    app.register_blueprint(data_center_bp, url_prefix="/api/local/data-center")
    publish_formal_brief(report, at)
    try:
        response = app.test_client().get("/api/local/data-center/reports/brief/calendar?month=2001-02")
        row = next(d for d in response.json["data"]["days"] if d["date"] == str(day))
        assert (row["status"], row["market_as_of"], row["can_backfill"]) == ("generated", str(days[0]), False)
        assert data_center.read_report_days("brief", day, day, now=at.replace(minute=44), calendar=cal)[0]["status"] == "pending"
        for _ in range(2):
            assert report_backfill._fill_day("brief", day, at.replace(hour=17), cal) == {"status": "skipped"}
        assert read_brief_archive(day) is None
    finally:
        execute_write("DELETE FROM brief_formal_archive WHERE trade_date=%s", (day,))
