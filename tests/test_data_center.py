"""数据中心月历与通达信导入历史的只读契约。"""
import json
import struct
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from flask import Flask

from client.app import data_center_api
from client.services import data_center
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


def test_calendar_compares_to_exact_prior_sessions_and_keeps_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """月初向前取开市日基准，跳过节假日；没有记录的开市日仍有格子。"""
    open_dates = tuple(date.fromisoformat(value) for value in (
        "2026-10-23", "2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30",
        "2026-11-02", "2026-11-03", "2026-11-05", "2026-11-06", "2026-11-09",
    ))
    monkeypatch.setattr(data_center, "_verified_days", lambda: VerifiedTradingDays(VERIFIED_SOURCE, open_dates))

    def query(sql: str, params: tuple[date, date]) -> list[dict[str, Any]]:
        assert params == (date(2026, 10, 26), date(2026, 11, 7))
        assert "close_price > 0" in sql
        return [{"trade_date": date.fromisoformat(day), "n": count} for day, count in (
            ("2026-10-27", 100), ("2026-11-02", 95), ("2026-11-03", 72),
        )]

    monkeypatch.setattr(data_center, "execute_query", query)
    result = data_center.read_kline_calendar(date(2026, 11, 1), now=datetime(2026, 11, 6, 16, 59, tzinfo=BEIJING))
    days = {day["date"]: day for day in result["days"]}

    assert len(days) == 30
    assert result["latest_trade_date"] == "2026-11-06"
    assert days["2026-11-02"] == {
        "date": "2026-11-02", "status": "ready", "valid_count": 95, "baseline_count": 100,
        "coverage_ratio": 0.95, "reason": None, "can_import": True,
    }
    assert days["2026-11-03"]["status"] == "partial"
    assert days["2026-11-04"]["status"] == "closed"
    assert days["2026-11-05"]["status"] == "missing"
    assert days["2026-11-06"]["status"] == "pending"
    assert days["2026-11-09"]["status"] == "future"
    assert days["2026-11-05"]["can_import"] and days["2026-11-06"]["can_import"]
    assert not days["2026-11-04"]["can_import"] and not days["2026-11-09"]["can_import"]

    before_close = data_center.read_kline_calendar(now=datetime(2026, 11, 6, 14, 59, tzinfo=BEIJING))
    assert not before_close["days"][5]["can_import"]

    after = data_center.read_kline_calendar(date(2026, 11, 1), now=datetime(2026, 11, 6, 17, tzinfo=BEIJING))
    assert after["days"][5]["status"] == "missing"


def test_calendar_does_not_guess_when_calendar_or_baseline_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即便查到真实入库数，缺少参照时也不标绿或编出覆盖率。"""
    target = date(2026, 11, 2)
    monkeypatch.setattr(data_center, "execute_query", lambda *args: [{"trade_date": target, "n": 123}])
    now = datetime(2026, 11, 2, 17, 10, tzinfo=BEIJING)
    for calendar in (
        None,
        VerifiedTradingDays(VERIFIED_SOURCE, tuple(
            date(2026, 10, day) for day in (26, 27, 28, 29, 30)
        ) + (target,)),
    ):
        monkeypatch.setattr(data_center, "_verified_days", lambda: calendar)
        entry = data_center.read_kline_calendar(target.replace(day=1), now=now)["days"][1]
        assert (entry["status"], entry["valid_count"], entry["coverage_ratio"]) == ("unknown", 123, None)
        assert entry["can_import"] is (calendar is not None)


def test_latest_trade_day_can_be_in_the_previous_month(monkeypatch: pytest.MonkeyPatch) -> None:
    """月初休市时，最近交易日按日历取上月最后一个开市日。"""
    sessions = (date(2026, 10, 30), date(2026, 11, 2))
    monkeypatch.setattr(data_center, "_verified_days", lambda: VerifiedTradingDays(VERIFIED_SOURCE, sessions))
    monkeypatch.setattr(data_center, "execute_query", lambda *args: [])

    result = data_center.read_kline_calendar(now=datetime(2026, 11, 1, 12, tzinfo=BEIJING))

    assert result["month"] == "2026-11"
    assert result["latest_trade_date"] == "2026-10-30"
    assert result["days"][0]["status"] == "closed"


def test_minute_coverage_keeps_exact_sessions_and_task_blockers(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨月核对五个收盘日，持续使用补录任务的库内缺口与准入条件。"""
    from client.services import report_market_data, tdx_import_service as tdx

    dates = tuple(date.fromisoformat(value) for value in (
        "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02",
        "2026-12-03", "2026-12-04", "2026-12-07",
    ))
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, dates)
    codes = ["000063.SZ", "002384.SZ"]
    checked: list[date] = []

    def gaps(day: date, requested_codes: list[str]) -> tdx.PostCloseMinuteGaps:
        assert requested_codes == codes
        checked.append(day)
        first = datetime.combine(day, datetime.min.time()) + timedelta(hours=9, minutes=31)
        if day == date(2026, 11, 30):
            return tdx.PostCloseMinuteGaps({codes[0]: {"1m": {first, first + timedelta(minutes=1)}},
                                           codes[1]: {"5m": {first + timedelta(minutes=4)}}}, {})
        if day == date(2026, 12, 1):
            conflict = {codes[0]: {"1m": {first}}}
            return tdx.PostCloseMinuteGaps(conflict, conflict)
        if day in (date(2026, 12, 2), date(2026, 12, 4)):
            return tdx.PostCloseMinuteGaps({codes[0]: {"1m": {first}}}, {})
        return tdx.PostCloseMinuteGaps({}, {})

    monkeypatch.setattr(data_center, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    monkeypatch.setattr(tdx, "TdxImportService", lambda: SimpleNamespace(
        config=SimpleNamespace(enabled=True), post_close_watchlist=lambda: codes, post_close_minute_gaps=gaps,
    ))
    monkeypatch.setattr(report_market_data, "report_coverage",
                        lambda day, _calendar: SimpleNamespace(ready=day != date(2026, 12, 2)))

    before = data_center.read_kline_minute_coverage(now=datetime(2026, 12, 4, 14, 59, tzinfo=BEIJING))
    checked.clear()
    result = data_center.read_kline_minute_coverage(now=datetime(2026, 12, 4, 15, 30, tzinfo=BEIJING))

    assert [row["date"] for row in before["days"]] == [value.isoformat() for value in reversed(dates[1:6])]
    assert result["codes"] == codes and checked == list(reversed(dates[2:7]))
    days = {row["date"]: row for row in result["days"]}
    assert days["2026-11-30"] == {"date": "2026-11-30", "missing_1m": 2, "missing_5m": 1,
                                  "conflict_codes": [], "can_backfill": True, "blocked_reason": None}
    assert days["2026-12-01"]["conflict_codes"] == [codes[0]] and not days["2026-12-01"]["can_backfill"]
    assert "日线覆盖未达标" in days["2026-12-02"]["blocked_reason"]
    assert days["2026-12-03"]["missing_1m"] == 0 and not days["2026-12-03"]["can_backfill"]
    assert "15:45" in days["2026-12-04"]["blocked_reason"]


def test_minute_coverage_route_exposes_calendar_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少可信日历时，接口明确提示无法核对日期。"""
    def no_verified_days() -> VerifiedTradingDays:
        raise ValueError("交易日历尚未核验")

    monkeypatch.setattr(data_center, "get_calendar", lambda: SimpleNamespace(verified_days=no_verified_days))
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp, url_prefix="/api/local/data-center")

    response = app.test_client().get("/api/local/data-center/kline/minute-coverage")

    assert response.status_code == 503
    assert "交易日历尚未核验" in response.get_json()["msg"]


def test_review_calendar_includes_trading_days_without_an_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    """按已核验交易日对账，归档、旧版、未归档与尚未收盘分别返回。"""
    sessions = tuple(date(2026, 11, day) for day in (2, 3, 5, 6, 9))
    monkeypatch.setattr(data_center, "_verified_days", lambda: VerifiedTradingDays(VERIFIED_SOURCE, sessions))
    monkeypatch.setattr(data_center, "execute_query", lambda *_: [])
    monkeypatch.setattr("client.services.report_review_archive.review_dates_in_range",
                        lambda start, end: {sessions[0]: "archived", sessions[1]: "legacy"})

    result = data_center.read_report_calendar("review", now=datetime(2026, 11, 6, 14, tzinfo=BEIJING))
    days = {day["date"]: day for day in result["days"]}

    assert len(days) == 30 and result["month"] == "2026-11"
    assert days["2026-11-02"]["status"] == "archived" and not days["2026-11-02"]["can_run"]
    assert days["2026-11-03"]["status"] == "legacy" and not days["2026-11-03"]["can_run"]
    assert days["2026-11-04"]["status"] == "closed" and not days["2026-11-04"]["can_run"]
    assert days["2026-11-05"]["status"] == "missing" and days["2026-11-05"]["can_run"]
    assert days["2026-11-06"]["status"] == "pending" and not days["2026-11-06"]["can_run"]
    assert days["2026-11-09"]["status"] == "future" and not days["2026-11-09"]["can_run"]


def test_brief_calendar_keeps_confirmed_generation_and_reports_actual_missing_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅正式任务的同日报表结果证明已生成，晚于它的失败不抹去实际完成。"""
    sessions = tuple(date(2026, 11, day) for day in (2, 3, 4, 5, 6, 9))
    monkeypatch.setattr(data_center, "_verified_days", lambda: VerifiedTradingDays(VERIFIED_SOURCE, sessions))

    def runs(sql: str, params: tuple[str, date, date]) -> list[dict[str, Any]]:
        assert params == ("morning_brief", date(2026, 11, 1), date(2026, 11, 7))
        assert "ORDER BY started_at DESC, id DESC" in sql
        return [
            {"started_at": datetime(2026, 11, 4, 8, 45), "finished_at": None, "status": "postponed",
             "error": None, "result": '{"reason":"缺少上一交易日行情"}'},
            {"started_at": datetime(2026, 11, 3, 9, 15), "finished_at": None, "status": "failed",
             "error": "重试失败", "result": "{}"},
            {"started_at": datetime(2026, 11, 3, 8, 45), "finished_at": datetime(2026, 11, 3, 8, 46),
             "status": "completed", "error": None, "result": '{"date":"2026-11-03","market_as_of":"2026-11-02"}'},
            {"started_at": datetime(2026, 11, 2, 8, 45), "finished_at": None, "status": "completed",
             "error": None, "result": '{"date":"2026-10-30"}'},
            {"started_at": datetime(2026, 11, 5, 8, 45), "finished_at": None, "status": "completed",
             "error": None, "result": '{"date":"2026-11-04","advancers":1,"decliners":2,'
                                      '"picks":0,"pushed":0,"suspicious":false}'},
        ]

    monkeypatch.setattr(data_center, "execute_query", runs)
    result = data_center.read_report_calendar("brief", now=datetime(2026, 11, 6, 8, tzinfo=BEIJING))
    days = {day["date"]: day for day in result["days"]}

    assert days["2026-11-02"]["status"] == "missing"
    assert days["2026-11-03"]["status"] == "generated"
    assert days["2026-11-03"]["market_as_of"] == "2026-11-02"
    assert days["2026-11-04"]["status"] == "postponed"
    assert days["2026-11-04"]["reason"] == "缺少上一交易日行情"
    assert days["2026-11-05"]["status"] == "legacy"
    assert days["2026-11-05"]["market_as_of"] == "2026-11-04"
    assert days["2026-11-06"]["status"] == "pending"
    assert not any(day["can_run"] for day in result["days"])


def test_report_calendar_route_validates_scope_and_marks_unverified_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """月历查询只读，未取得可信日历时不把自然日记为缺报。"""
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp, url_prefix="/api/local/data-center")
    client = app.test_client()
    monkeypatch.setattr(data_center, "_verified_days", lambda: None)
    monkeypatch.setattr(data_center, "execute_query", lambda *_: [])

    def read_calendar(kind: str, month: date | None) -> dict[str, Any]:
        return data_center.read_report_calendar(kind, month, now=datetime(2026, 11, 6, 12, tzinfo=BEIJING))

    monkeypatch.setattr(data_center_api, "read_report_calendar", read_calendar)
    assert client.get("/api/local/data-center/reports/brief/calendar?month=2026-13").status_code == 400
    assert client.get("/api/local/data-center/reports/news/calendar").status_code == 404
    response = client.get("/api/local/data-center/reports/brief/calendar?month=2026-11")
    assert response.status_code == 200
    assert response.json["data"]["days"][4]["status"] == "unverified"


def test_review_backfill_uses_rolling_range_and_only_retries_unfilled_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨月核对最近三十天，首次归档后的交易日不重复处理。"""
    from client.services import report_backfill, report_review, report_review_archive
    from client.services.task_registry import TaskContext

    before, saved, old, missing, waiting, today, future = map(date.fromisoformat, (
        "2026-10-30", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-30", "2026-12-01", "2026-12-02",
    ))
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (before, saved, old, missing, waiting, today, future))
    archives = {before: "archived", saved: "archived", old: "legacy"}
    monkeypatch.setattr(report_backfill, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    monkeypatch.setattr(data_center, "_report_runs", lambda *_: {})
    monkeypatch.setattr(report_review_archive, "review_dates_in_range",
                        lambda start, end: {day: value for day, value in archives.items() if start <= day < end})
    monkeypatch.setattr(report_review_archive, "has_review_archive", lambda day: day in archives)
    calls: list[date] = []

    def generate(day: date, **_: Any) -> dict[str, Any]:
        calls.append(day)
        if day == waiting:
            return {"status": "unavailable", "report": {"reason": "missing_dates", "coverage": {"count": 0, "baseline": 100}}}
        archives[day] = "archived"
        return {"status": "archived", "saved": True}

    monkeypatch.setattr(report_review, "generate_review_report", generate)
    now = datetime(2026, 12, 1, 14, 59, tzinfo=BEIJING)
    ctx = TaskContext(params={"scope": {"report_kind": "review"}})
    result = report_backfill.run_report_backfill(ctx, now=now)

    assert (result["start_date"], result["end_date"]) == ("2026-11-02", "2026-12-01")
    assert calls == [missing, waiting]
    assert (result["done"], result["total"], result["filled"], result["failed"]) == (2, 2, 1, 1)
    assert result["day_results"][str(waiting)]["reason"] == "该交易日缺少有效日 K（0 / 100 只）"
    assert ctx.collection_progress_snapshot()["done"] == 2
    calls.clear()
    result = report_backfill.run_report_backfill(TaskContext(params=ctx.params), now=now)
    assert calls == [waiting]
    assert result["total"] == 1
    archives[waiting] = "archived"
    calls.clear()
    result = report_backfill.run_report_backfill(TaskContext(params=ctx.params), now=now)
    assert calls == [] and result["total"] == 0


def test_brief_backfill_skips_live_and_archived_days_and_stops_between_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘前仍可生成正式晨报时只补历史，停止在交易日切换处生效。"""
    from client.services import report_backfill, report_brief, report_brief_archive
    from client.services.task_registry import TaskContext

    earliest, generated, archived, first, second, today, future = map(date.fromisoformat, (
        "2026-10-30", "2026-11-02", "2026-11-03", "2026-11-26", "2026-11-30", "2026-12-01", "2026-12-02",
    ))
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (earliest, generated, archived, first, second, today, future))
    monkeypatch.setattr(report_backfill, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    monkeypatch.setattr(data_center, "_report_runs", lambda *_: {generated: {"status": "generated"}})
    snapshots = {archived: str(generated)}
    monkeypatch.setattr(report_brief_archive, "brief_archive_dates_in_range", lambda *_: snapshots)
    monkeypatch.setattr(report_brief_archive, "read_brief_archive", lambda _: None)
    ctx = TaskContext(params={"scope": {"report_kind": "brief"}})
    calls: list[date] = []

    def calculate(day: date, *_: Any) -> dict[str, Any]:
        calls.append(day)
        return {"trade_date": str(day), "mode": "market_recalculation", "status": "available"}

    def save(day: date, payload: dict[str, Any]) -> bool:
        assert day == generated and payload["mode"] == "market_recalculation"
        snapshots[day] = str(earliest)
        ctx.cancel.set()
        return True

    monkeypatch.setattr(report_brief, "build_historical_brief", calculate)
    monkeypatch.setattr(report_brief_archive, "save_brief_archive", save)
    now = datetime(2026, 12, 1, 9, 10, tzinfo=BEIJING)
    result = report_backfill.run_report_backfill(ctx, now=now)

    assert calls == [generated]
    assert result["day_results"] == {str(generated): {"status": "filled"}}
    assert (result["done"], result["total"], result["filled"]) == (1, 3, 1)
    days = {row["date"]: row for row in data_center.read_report_days(
        "brief", generated, today, now=now, calendar=calendar,
    )}
    assert days[str(generated)]["status"] == "generated" and not days[str(generated)]["can_backfill"]
    assert days[str(archived)]["status"] == "backfilled" and not days[str(archived)]["can_backfill"]
    assert days[str(first)]["can_backfill"] and days[str(second)]["can_backfill"]
    assert not days[str(today)]["can_backfill"]


def test_read_only_routes_validate_the_month_and_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法参数不进入数据库，合法查询使用精确日期。"""
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp, url_prefix="/api/local/data-center")
    client = app.test_client()

    def read_imports(day: date) -> list[dict[str, Any]]:
        assert day == date(2026, 11, 13)
        return [{"status": "skipped", "reason": "通达信未运行，未启动导入"}]

    monkeypatch.setattr(data_center_api, "read_kline_imports", read_imports)
    assert client.get("/api/local/data-center/kline/calendar?month=2026-13").status_code == 400
    assert client.get("/api/local/data-center/kline/calendar?month=2026-1").status_code == 400
    assert client.get("/api/local/data-center/kline/imports?date=20261113").status_code == 400
    response = client.get("/api/local/data-center/kline/imports?date=2026-11-13")
    assert response.status_code == 200
    assert response.json["data"]["imports"][0]["status"] == "skipped"


@pytest.mark.parametrize(("count", "writing", "expected"), [
    (96, False, "ready"), (94, False, "partial"), (0, False, "missing"), (96, True, "writing"),
])
def test_kline_files_route_reports_local_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, count: int, writing: bool, expected: str,
) -> None:
    """按目标及上一交易日检查原始日线，不进入入库流程。"""
    from types import SimpleNamespace
    from client.services import tdx_import_service as tdx, trading_calendar

    reference, target = date(2000, 9, 1), date(2000, 9, 4)
    days = VerifiedTradingDays(VERIFIED_SOURCE, (reference, target))

    def scan(path: str, stable_seconds: int, **options: Any) -> dict[str, Any]:
        assert stable_seconds == 30
        assert options["target_date"] == target and options["reference_date"] == reference
        return {"daily": {"download_in_progress": writing, "target_files": count,
                          "reference_files": 100, "latest_date": target.isoformat()}}

    monkeypatch.setattr(tdx, "load_tdx_config", lambda: tdx.TdxImportConfig(tdx_path=str(tmp_path)))
    monkeypatch.setattr(tdx, "scan_tdx_files", scan)
    monkeypatch.setattr(tdx, "ensure_tdx_schema", lambda: pytest.fail("文件检测访问了写库流程"))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp)
    client = app.test_client()

    assert client.get("/kline/files?date=20000904").status_code == 400
    assert client.get("/kline/files?date=2000-09-03").status_code == 400
    result = client.get("/kline/files?date=2000-09-04").get_json()["data"]

    assert result["date"] == target.isoformat() and result["status"] == expected
    assert result["valid_count"] == count and result["reference_count"] == 100
    assert result["latest_date"] == target.isoformat() and result["checked_at"].endswith("+08:00")


def test_kline_file_check_stream_counts_processed_files_and_reports_real_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件扫描报告实际进度，包括已检查但无效的文件。"""
    from types import SimpleNamespace
    from client.services import tdx_import_service as tdx, trading_calendar

    days = VerifiedTradingDays(VERIFIED_SOURCE, (date(2000, 9, 1), date(2000, 9, 4)))
    daily = tmp_path / "vipdoc" / "sh" / "lday"
    daily.mkdir(parents=True)
    (daily / "sh600001.day").write_bytes(b"".join(
        struct.pack("<IIIIIfII", day, 1000, 1100, 900, 1050, 10000.0, 100000, 0)
        for day in (20000901, 20000904)
    ))
    (daily / "sh600002.day").touch()
    (daily / "sh600003.day").write_bytes(b"invalid")
    monkeypatch.setattr(tdx, "load_tdx_config", lambda: tdx.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp)

    client = app.test_client()
    response = client.get("/kline/files?date=2000-09-04&stream=1", buffered=True)
    messages = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines()
                if line.startswith("data: ")]
    error = client.get("/kline/files?date=2000-09-03&stream=1", buffered=True)

    assert response.mimetype == "text/event-stream"
    assert messages[:-1] == [{"progress": {"processed": 0, "total": 3}},
                            {"progress": {"processed": 3, "total": 3}}]
    result = messages[-1]["result"]
    assert result["code"] == 200
    assert result["data"]["status"] == "ready" and result["data"]["valid_count"] == 1
    error_data = next(line[6:] for line in error.get_data(as_text=True).splitlines() if line.startswith("data: "))
    assert json.loads(error_data)["result"]["code"] == 400


def test_closing_file_check_stream_cancels_read_only_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """浏览器离开页面后停止扫描，避免旧请求继续占用磁盘。"""
    stopped = Event()

    def read(day: date, *, cancel: Event, **kwargs: Any) -> dict[str, Any]:
        if cancel.wait(3):
            stopped.set()
        raise InterruptedError("扫描已取消")

    monkeypatch.setattr(data_center_api, "read_kline_files", read)
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp)

    response = app.test_client().get("/kline/files?date=2000-09-04&stream=1", buffered=False)
    response.close()

    assert stopped.wait(1)


def test_news_calendar_includes_weekends_and_does_not_read_future_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """发布日期按北京自然日计数，未收录和未来日有不同含义。"""
    now = datetime(2026, 11, 15, 1, tzinfo=BEIJING)

    def query(sql: str, params: tuple[date, date]) -> list[dict[str, Any]]:
        assert params == (date(2026, 11, 1), date(2026, 11, 16))
        return [{"day": date(2026, 11, 14), "articles": 2, "stocks": 3}]

    monkeypatch.setattr(data_center, "execute_query", query)
    report = data_center.read_news_calendar(now=now)
    assert report["today"] == "2026-11-15"
    assert report["days"][13:16] == [
        {"date": "2026-11-14", "article_count": 2, "stock_count": 3},
        {"date": "2026-11-15", "article_count": 0, "stock_count": 0},
        {"date": "2026-11-16", "article_count": None, "stock_count": None},
    ]


def test_news_calendar_route_rejects_invalid_month_and_distinguishes_query_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法请求和数据库失败都不能显示为零篇。"""
    app = Flask(__name__)
    app.register_blueprint(data_center_api.data_center_bp)

    def fail(month: date | None) -> dict[str, Any]:
        assert month == date(2026, 11, 1)
        raise RuntimeError("数据库不可用")

    monkeypatch.setattr(data_center_api, "read_news_calendar", fail)
    client = app.test_client()
    assert client.get("/news/calendar?month=2026-00").status_code == 400
    assert client.get("/news/calendar?month=2026-11").status_code == 503


def test_news_calendar_deduplicates_originals_and_additional_stocks_in_mysql() -> None:
    """同一篇新闻涉及多只股票时，文章只计一次；股票也按日去重。"""
    from client.services.db_pool import execute_write
    from client.services.news_storage import _ensure_stock_links

    _ensure_stock_links()
    urls = ("test://news-calendar/a", "test://news-calendar/b")
    now = datetime(2001, 9, 9, 20, tzinfo=BEIJING)
    execute_write("DELETE FROM trade_stock_news WHERE source_url IN (%s, %s)", urls)
    try:
        execute_write(
            "INSERT INTO trade_stock_news (stock_code, news_type, title, source_url, published_at) "
            "VALUES ('600519.SH', 'news', '第一篇', %s, %s), "
            "('000001.SZ', 'news', '第二篇', %s, %s)",
            (urls[0], now.replace(tzinfo=None), urls[1], now.replace(tzinfo=None)),
        )
        execute_write(
            "INSERT INTO trade_stock_news_link (news_id, stock_code) "
            "SELECT id, %s FROM trade_stock_news WHERE source_url = %s", ("000001.SZ", urls[0]),
        )
        execute_write(
            "INSERT INTO trade_stock_news_link (news_id, stock_code) "
            "SELECT id, %s FROM trade_stock_news WHERE source_url = %s", ("920002.BJ", urls[0]),
        )
        report = data_center.read_news_calendar(now=now)
        assert report["days"][8] == {"date": "2001-09-09", "article_count": 2, "stock_count": 3}
    finally:
        execute_write("DELETE FROM trade_stock_news WHERE source_url IN (%s, %s)", urls)


def test_calendar_counts_valid_bars_in_mysql(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实查询排除占位及无效价格，不能用行数把缺口涂绿。"""
    from client.services.db_pool import execute_write

    sessions = tuple(date(2000, 1, 3) + timedelta(days=i) for i in range(5)) + (date(2000, 1, 10),)
    target = sessions[-1]
    monkeypatch.setattr(data_center, "_verified_days", lambda: VerifiedTradingDays(VERIFIED_SOURCE, sessions))
    codes = ("TDC0001.SH", "TDC0002.SH", "TDC0003.SH")
    execute_write("DELETE FROM trade_stock_daily WHERE stock_code IN (%s, %s, %s)", codes)
    try:
        execute_write(
            "INSERT INTO trade_stock_daily "
            "(stock_code, trade_date, open_price, high_price, low_price, close_price, volume) "
            "VALUES (%s, %s, 10, 11, 9, 10, 100), (%s, %s, 10, 11, 9, 10, 100), "
            "(%s, %s, 10, 11, 9, 10, 100), (%s, %s, 10, 10, 10, 10, 0), "
            "(%s, %s, 0, 0, 0, 0, 100)",
            (codes[0], sessions[0], codes[1], sessions[0],
             codes[0], target, codes[1], target, codes[2], target),
        )
        now = datetime(2000, 1, 10, 18, tzinfo=BEIJING)
        day = data_center.read_kline_calendar(target, now=now)["days"][9]
        assert (day["valid_count"], day["baseline_count"], day["coverage_ratio"], day["status"]) == (1, 2, 0.5, "partial")
    finally:
        execute_write("DELETE FROM trade_stock_daily WHERE stock_code IN (%s, %s, %s)", codes)
