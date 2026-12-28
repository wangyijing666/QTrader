"""验证日 K 就绪后的复盘补跑与去重。"""
from datetime import date, datetime
from unittest.mock import Mock

import pytest

from client.services import task_registry

pytestmark = pytest.mark.unit

COV_EMPTY = {"today": "2026-10-20", "today_stocks": 0, "prev_date": "2026-10-17",
             "prev_stocks": 6900, "ratio": 0.0, "complete": False}
COV_OK = {"today": "2026-10-20", "today_stocks": 6900, "prev_date": "2026-10-17",
          "prev_stocks": 6900, "ratio": 1.0, "complete": True}
COV_PARTIAL = {"today": "2026-10-20", "today_stocks": 2311, "prev_date": "2026-10-17",
               "prev_stocks": 6923, "ratio": 0.3338, "complete": False}


def test_monthly_import_reconciles_today_even_if_daily_bars_were_already_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import data_center, report_review, report_review_archive
    from client.services.report_dates import BEIJING

    day = date(2026, 12, 1)
    now = datetime(2026, 12, 1, 18, tzinfo=BEIJING)
    monkeypatch.setattr(task_registry, "datetime", Mock(now=Mock(return_value=now)))
    monkeypatch.setattr(data_center, "read_kline_calendar", lambda *_args, **_kw: {"days": [
        {"date": str(day), "can_import": True, "status": "ready", "valid_count": 99, "baseline_count": 100}]})
    archives: set[date] = set()
    monkeypatch.setattr(report_review_archive, "has_review_archive", archives.__contains__)
    def generate(target: date, **kwargs: object) -> dict:
        assert target not in archives
        archives.add(target)
        return {"status": "archived", "saved": True}
    monkeypatch.setattr(report_review, "generate_review_report", generate)
    ctx = task_registry.TaskContext({"gap_month": "2026-12"})
    for _ in range(2):
        result = task_registry._repair_tdx_daily_gaps(ctx, Mock(side_effect=AssertionError("覆盖已达标")))
        assert result["rows_inserted"] == 0
    assert archives == {day}


def test_daily_publication_metrics_observe_due_day_and_pending_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import data_gap_alert, report_market_data, report_review_archive, trading_calendar
    from client.services.report_dates import BEIJING, Coverage

    days = (date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2))
    calendar = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, days)
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: Mock(verified_days=lambda: calendar))
    ready = {days[1]}
    archived = {days[1]}
    monkeypatch.setattr(report_market_data, "report_coverage", lambda day, _:
                        Coverage(99, 100, .99, None) if day in ready else Coverage(0, 100, 0, "missing_dates"))
    monkeypatch.setattr(report_review_archive, "has_review_archive", archived.__contains__)
    when = datetime(2026, 12, 1, 16, tzinfo=BEIJING)
    assert data_gap_alert.daily_publication_status(when) == (True, False)
    assert data_gap_alert.daily_publication_status(when.replace(hour=17)) == (False, False)
    ready.add(days[2])
    assert data_gap_alert.daily_publication_status(when) == (True, True)
    archived.add(days[2])
    assert data_gap_alert.daily_publication_status(when.replace(hour=18)) == (True, False)


class TestMaybeTriggerPlanReview:
    def _run(self, monkeypatch: pytest.MonkeyPatch, now: datetime, history: list[dict],
             trading: bool = True, coverage: dict | None = None) -> list[tuple]:
        calls = []
        monkeypatch.setattr("client.services.task_history_storage.query_history",
                            lambda **k: history)
        monkeypatch.setattr(task_registry, "trigger_task",
                            lambda *a, **k: calls.append((a, k)))
        task_registry._maybe_trigger_plan_review(
            trading=trading, now=now, coverage=COV_OK if coverage is None else coverage)
        return calls

    def test_triggers_after_1950(self, monkeypatch):
        calls = self._run(monkeypatch, datetime(2026, 10, 20, 20, 0), [])
        assert len(calls) == 1
        assert calls[0][0][0] == "plan_review"

    def test_no_trigger_before_1950(self, monkeypatch):
        calls = self._run(monkeypatch, datetime(2026, 10, 20, 15, 0), [])
        assert calls == []

    def test_no_duplicate_when_completed(self, monkeypatch):
        history = [{"started_at": "2026-10-20 15:50:00", "status": "completed", "result": {"date": "2026-10-20"}}]
        calls = self._run(monkeypatch, datetime(2026, 10, 20, 20, 0), history)
        assert calls == []

    @pytest.mark.parametrize("row", [
        {"status": "completed", "result": {"skipped": True}},
        {"status": "completed", "result": {"error": "日K查询失败"}},
        {"status": "postponed", "result": {"postponed": True}},
    ])
    def test_retries_review_that_did_not_run(
            self, monkeypatch: pytest.MonkeyPatch, row: dict) -> None:
        history = [{"started_at": "2026-10-20 15:50:00", **row}]
        calls = self._run(monkeypatch, datetime(2026, 10, 20, 20, 0), history)
        assert [args[0] for args, _ in calls] == ["plan_review"]

    @pytest.mark.parametrize("coverage", [
        COV_PARTIAL,
        {**COV_OK, "today_stocks": 0, "ratio": None},
        {**COV_OK, "today": "2026-10-19"},
    ])
    def test_does_not_retry_without_current_day_data(
            self, monkeypatch: pytest.MonkeyPatch, coverage: dict) -> None:
        assert self._run(monkeypatch, datetime(2026, 10, 20, 20, 0), [],
                         coverage=coverage) == []

    def test_review_postpones_until_daily_bars_arrive(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services.report_dates import BEIJING, Coverage
        from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

        now = datetime(2026, 10, 20, 15, 50, tzinfo=BEIJING)
        calendar = VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 10, 19), now.date()))
        capture = Mock()
        monkeypatch.setattr(task_registry, "datetime", Mock(now=Mock(return_value=now)))
        monkeypatch.setattr("client.services.trading_calendar.get_calendar", lambda: Mock(verified_days=lambda: calendar))
        monkeypatch.setattr("client.services.report_positions.capture_position_snapshot", capture)
        monkeypatch.setattr("client.services.report_market_data.report_coverage", lambda *_: Coverage(0, 6900, 0, "missing_dates"))
        result = task_registry._fn_plan_review()
        capture.assert_not_called()
        assert result["postponed"] is True
        assert "等待盘后导入" in result["reason"]

    def test_no_trigger_non_trading_day(self, monkeypatch):
        calls = self._run(monkeypatch, datetime(2026, 10, 20, 20, 0), [], trading=False)
        assert calls == []
