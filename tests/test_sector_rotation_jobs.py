"""行业轮动定时、历史补全与月历接口契约。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from flask import Flask

from client.app.market_api import market_bp
from client.app.task_api import task_bp
from client.services import report_market_data, sector_rotation, sector_rotation_jobs as jobs, task_registry, task_scheduler
from client.services.report_dates import BEIJING, Coverage
from client.services.sector_rotation_fund_jobs import FUND_ROTATION_DAILY
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


@pytest.fixture
def app() -> Flask:
    """注册行情和任务入口，保留生产路径。"""
    flask = Flask(__name__)
    flask.register_blueprint(market_bp, url_prefix="/api/local/market")
    flask.register_blueprint(task_bp, url_prefix="/api/local")
    return flask


@pytest.fixture
def calendar(monkeypatch: pytest.MonkeyPatch) -> VerifiedTradingDays:
    """固定跨月交易日及休市边界。"""
    dates = tuple(date.fromisoformat(value) for value in (
        "2026-10-30", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-31",
    ))
    result = VerifiedTradingDays(VERIFIED_SOURCE, dates)
    monkeypatch.setattr(jobs, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: result))
    monkeypatch.setattr("client.services.sector_rotation_tdx.repair_rotation_price_proofs", lambda *_, **__: {})
    return result


def test_backfill_reuses_archives_and_preserves_each_outcome(monkeypatch: pytest.MonkeyPatch,
                                                      calendar: VerifiedTradingDays) -> None:
    """只处理已收盘缺口和部分结果，显示每个日期的实际进度。"""
    calls: list[date] = []
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: {
        "2026-11-27": {"status": "ready"}, "2026-11-30": {"status": "partial"},
    })

    def compute(day: date, evidence: VerifiedTradingDays, *, now: datetime, group: str,
                windows: tuple[int, ...]) -> dict[str, Any]:
        assert group == "industry"
        assert evidence is calendar and now.hour == 12
        calls.append(day)
        if day == date(2026, 11, 30):
            return {"status": "ready", "archived": True, "version": "v2"}
        return {"status": "unavailable", "reason_code": "missing_benchmark", "reason": "同期指数缺失"}

    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)
    ctx = task_registry.TaskContext()

    result = jobs.run_rotation_job(ctx, recovery=False, now=datetime(2026, 12, 2, 12, tzinfo=BEIJING))

    assert calls == [date(2026, 11, 30), date(2026, 12, 1)]
    assert (result["done"], result["filled"], result["skipped"], result["blocked"]) == (2, 1, 1, 1)
    assert result["day_results"]["2026-12-01"]["reason"] == "同期指数缺失"
    assert ctx.collection_progress_snapshot()["done"] == 2


def test_builtin_rotation_tasks_enable_industry_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据中心和定时任务都在项目内启用行业行情缺口核验。"""
    def record(_ctx: task_registry.TaskContext, **options: Any) -> dict[str, Any]:
        return options

    monkeypatch.setattr(jobs, "run_rotation_job", record)
    scheduled = task_registry._fn_rotation_daily(task_registry.TaskContext())
    manual = task_registry._fn_rotation_backfill(task_registry.TaskContext(params={"group": "industry"}))

    assert scheduled == {"recovery": True, "group": "all", "repair_inputs": True}
    assert manual == {"recovery": False, "repair_inputs": True}


def test_recovery_leaves_complete_windows_after_import(monkeypatch: pytest.MonkeyPatch,
                                                     calendar: VerifiedTradingDays) -> None:
    """新导入触发缺口核对，完整窗口不再重算。"""
    calls: list[date] = []
    corrected = date(2026, 10, 30)
    monkeypatch.setattr(jobs, "_pending_imports", lambda: {corrected})
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: {
        "2026-10-30": {"status": "ready"}, "2026-11-27": {"status": "ready"},
        "2026-11-30": {"status": "ready"}, "2026-12-01": {"status": "ready"},
    })

    def compute(day: date, evidence: VerifiedTradingDays, *, now: datetime, group: str,
                windows: tuple[int, ...]) -> dict[str, Any]:
        assert group == "industry"
        assert evidence is calendar and now.hour == 18
        calls.append(day)
        return {"status": "ready", "archived": True}

    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)

    result = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True,
                                   now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))

    assert calls == [date(2026, 12, 2)]
    assert result["filled"] == 1


@pytest.mark.parametrize(("missing_market", "missing_index", "should_defer"), [
    (True, True, True), (True, False, True), (False, True, True), (False, False, False),
])
def test_recovery_rechecks_shared_blockers_before_individual_repairs(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays,
    missing_market: bool, missing_index: bool, should_defer: bool,
) -> None:
    """两个归档的所有待修窗口均缺同一天时只查一次，补齐后恢复核验。"""
    gap = date(2026, 11, 30)
    days = [date(2026, 12, 2), date(2026, 12, 1)]
    diagnostics = {"missing_market_dates": [str(gap)], "missing_benchmark_dates": [str(gap)]}
    partial = {"status": "partial", "version": "117.3-r19", "window_status": {
        "1": {"status": "ready"}, "3": {"status": "partial", "diagnostics": diagnostics},
    }}
    archives = {str(day): partial if day in days else {"status": "ready"} for day in calendar.days}
    checked: list[date] = []
    benchmarks: list[tuple[date, ...]] = []
    computed: list[date] = []
    proofs: list[list[date]] = []

    def coverage(day: date, sessions: VerifiedTradingDays) -> Coverage:
        assert sessions is calendar
        checked.append(day)
        return Coverage(0, 100, 0.0, "missing_dates") if missing_market else Coverage(99, 100, 0.99, None)

    def index(dates: tuple[date, ...], *, known_by: datetime) -> dict[date, Any]:
        assert known_by.date() == days[0]
        benchmarks.append(dates)
        return {} if missing_index else {gap: SimpleNamespace(traded=True)}

    def compute(day: date, *_: Any, **kwargs: Any) -> dict[str, Any]:
        computed.append(day)
        assert kwargs["repair"] is not None and kwargs["windows"] == (3, 5, 10, 20)
        return {"status": "ready", "archived": True}

    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: archives)
    monkeypatch.setattr(report_market_data, "report_coverage", coverage)
    monkeypatch.setattr(report_market_data, "load_index_bars", index)
    monkeypatch.setattr("client.services.sector_rotation_tdx.repair_rotation_price_proofs",
                        lambda targets, *_, **__: proofs.append(list(targets)) or {})
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)
    result = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True,
                                   now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))

    assert checked == [gap] and benchmarks == [(gap,)]
    assert result["failed"] == 0 and result["done"] == 2
    if should_defer:
        assert not computed and not proofs
        assert result["partial"] == 2 and result["filled"] == 0 and result["postponed"]
        for outcome in result["day_results"].values():
            assert not outcome["archived"] and outcome["version"] == "117.3-r19"
            assert outcome["reason_code"] == ("market_coverage" if missing_market else "benchmark_unavailable")
            assert str(gap) in outcome["reason"]
            assert ("全市场" in outcome["reason"]) == missing_market
            assert ("沪深 300" in outcome["reason"]) == missing_index
    else:
        assert computed == days and proofs == [days] and result["filled"] == 2


@pytest.mark.parametrize(("source", "gap_key", "label"), [
    ("report_coverage", "missing_market_dates", "通达信"),
    ("load_index_bars", "missing_benchmark_dates", "沪深 300"),
])
def test_共同缺口一次查询失败只影响本轮相关日期(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays, source: str, gap_key: str, label: str,
) -> None:
    """相同来源和缺口不会因瞬时错误在同轮重复取数，新任务可重新复核。"""
    gap, first, second = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)
    partial = {"status": "partial", "version": "117.3-r2", "window_status": {
        "1": {"status": "ready"}, "3": {"status": "partial", "diagnostics": {gap_key: [str(gap)]}},
    }}
    archives = {str(d): partial if d in (first, second) else {"status": "ready"} for d in calendar.days}
    checked: list[date] = []
    computed: list[date] = []

    def read(day: date | tuple[date, ...], *_: Any, **__: Any) -> Any:
        checked.append(day[0] if isinstance(day, tuple) else day)
        if len(checked) == 1:
            raise OSError("internal_query_failure")
        return Coverage(99, 100, 0.99, None) if source == "report_coverage" else {gap: SimpleNamespace(traded=True)}

    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: archives)
    monkeypatch.setattr(report_market_data, source, read)
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation",
                        lambda d, *_, **__: computed.append(d) or {"status": "ready", "archived": True})
    now = datetime(2026, 12, 2, 18, tzinfo=BEIJING)
    failed = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True, now=now)

    assert checked == [gap] and not computed
    assert failed["failed"] == 2 and not failed["postponed"]
    for outcome in failed["day_results"].values():
        assert outcome["reason_code"] == "source_failed" and outcome["version"] == "117.3-r2"
        assert str(gap) in outcome["reason"] and label in outcome["reason"]
        assert "internal_query_failure" not in outcome["reason"]

    recovered = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True, now=now)

    assert checked == [gap, gap] and computed == [second, first]
    assert recovered["filled"] == 2 and recovered["failed"] == 0


def test_复核共同缺口时证据归档异常继续向上抛出(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays,
) -> None:
    day = date(2026, 12, 2)
    archives: dict[str, Any] = {str(d): {"status": "ready"} for d in calendar.days}
    archives[str(day)] = {"status": "partial", "version": "117.3-r3", "window_status": {
        "1": {"status": "partial", "diagnostics": {"missing_market_dates": [str(day)]}},
    }}
    failure = jobs.observe.EvidenceError()

    def fail(*_: Any) -> None:
        raise failure

    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: archives)
    monkeypatch.setattr(report_market_data, "report_coverage", fail)
    with pytest.raises(jobs.observe.EvidenceError) as caught:
        jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True,
                              now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))

    assert caught.value is failure


def test_recheck_failure_is_not_a_market_gap(monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays) -> None:
    """复核失败不误报缺行情，也不能阻止其他交易日计算。"""
    broken, other = date(2026, 12, 2), date(2026, 12, 1)
    archives: dict[str, Any] = {str(d): {"status": "ready"} for d in calendar.days if d != other}
    archives[str(broken)] = {"status": "partial", "version": "117.3-r2", "window_status": {
        "1": {"status": "partial", "diagnostics": {"missing_market_dates": [str(other)]}},
    }}

    def unavailable(*_: Any) -> Coverage:
        raise OSError("日线查询中断")

    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: archives)
    monkeypatch.setattr(report_market_data, "report_coverage", unavailable)
    monkeypatch.setattr("client.services.db_pool.execute_query", lambda *_: [{"present": 1}])
    calls: list[date] = []
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation",
                        lambda d, *_, **__: calls.append(d) or {"status": "ready", "archived": True})
    result = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True,
                                   now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))
    assert calls == [other] and result["filled"] == 1 and result["failed"] == 1
    assert result["blocked"] == result["partial"] == 0 and not result["postponed"]
    assert result["day_results"][str(broken)]["reason_code"] == "source_failed"


def test_自动恢复仅在无日线时延后首次行业归档_不妨碍概念与后续补录(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays,
) -> None:
    day = date(2026, 12, 2)
    ready = {str(d): {"status": "ready"} for d in calendar.days if d != day}
    rows: list[dict[str, int]] = []
    inspected: list[date] = []
    proofs: list[date] = []
    calculated: list[str] = []

    def lookup(sql: str, params: tuple[date]) -> list[dict[str, int]]:
        assert "trade_stock_daily" in sql and "data_source='tdx'" in sql
        assert "trade_date=%s" in sql and "LIMIT 1" in sql
        inspected.extend(params)
        return rows

    def compute(target: date, *_: Any, group: str, **kwargs: Any) -> dict[str, Any]:
        assert target == day and kwargs["windows"] == sector_rotation.WINDOWS
        calculated.append(group)
        return {"status": "ready", "archived": True}

    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: ready)
    monkeypatch.setattr("client.services.db_pool.execute_query", lookup)
    monkeypatch.setattr("client.services.sector_rotation_tdx.repair_rotation_price_proofs",
                        lambda plan, *_, **__: proofs.extend(plan) or {})
    monkeypatch.setattr("client.services.sector_rotation_concepts.prepare_concept_rotation", lambda *_, **__: object())
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)
    now = datetime(2026, 12, 2, 18, tzinfo=BEIJING)

    first = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, group="all", repair_inputs=True, now=now)

    assert inspected == [day] and proofs == [] and calculated == ["concept"]
    assert first["postponed"] and first["blocked"] == 1 and first["reason"] == "1 项所需证据未就绪"
    assert first["filled"] == 1 and first["failed"] == first["partial"] == 0
    outcome = first["group_day_results"]["industry"][str(day)]
    assert outcome["status"] == "unavailable" and outcome["reason_code"] == "market_coverage"
    assert not outcome["archived"] and str(day) in outcome["reason"] and "通达信" in outcome["reason"]
    rows.append({"present": 1})
    second = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True, now=now)
    assert inspected == [day, day] and proofs == [day] and calculated == ["concept", "industry"]
    assert second["filled"] == 1 and not second["postponed"]


def test_首次行业归档查无数据与查询异常不能混用(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays,
) -> None:
    from unittest.mock import Mock

    day = date(2026, 12, 2)
    ready = {str(d): {"status": "ready"} for d in calendar.days if d != day}
    fatal = jobs.observe.EvidenceError()
    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: ready)
    monkeypatch.setattr("client.services.db_pool.execute_query", Mock(side_effect=[OSError("internal"), fatal]))
    monkeypatch.setattr("client.services.sector_rotation_tdx.repair_rotation_price_proofs",
                        lambda *_, **__: pytest.fail("查询失败不能触发逐股核验"))
    now = datetime(2026, 12, 2, 18, tzinfo=BEIJING)

    result = jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True, now=now)

    assert result["failed"] == 1 and result["blocked"] == 0 and not result["postponed"]
    outcome = result["day_results"][str(day)]
    assert outcome["reason_code"] == "source_failed" and str(day) in outcome["reason"]
    assert "internal" not in outcome["reason"]
    with pytest.raises(jobs.observe.EvidenceError) as error:
        jobs.run_rotation_job(task_registry.TaskContext(), recovery=True, repair_inputs=True, now=now)
    assert error.value is fatal


@pytest.mark.parametrize(("mode", "existing"), [
    *((mode, flag) for mode in ("manual", "import", "pending", "month") for flag in (True, False)),
    ("legacy", True), ("short", True), ("outside", True), ("first", False),
])
def test_recovery_keeps_explicit_or_actionable_repairs(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays, mode: str, existing: bool,
) -> None:
    """明确任务、首次验收、旧规则或有可修短窗口时，不因长窗口的缺日压掉取证。"""
    day = date(2026, 12, 2)
    gap = "2026-10-30" if mode == "outside" else "2026-11-30"
    blocked = {"status": "partial", "diagnostics": {"missing_market_dates": [gap]}}
    archive = {"status": "partial", "version": "117.2-r2" if mode == "legacy" else "117.3-r2",
               "window_status": {"1": {"status": "partial" if mode == "short" else "ready"}, "3": blocked}}
    archives: dict[str, Any] = {str(d): {"status": "ready"} for d in calendar.days if d != day}
    if existing:
        archives[str(day)] = archive
    monkeypatch.setattr("client.services.db_pool.execute_query", lambda *_: (
        [{"present": 1}] if mode == "first" else pytest.fail("明确任务、待验收日或已有归档不查空日")))
    monkeypatch.setattr(jobs, "_pending_imports", lambda: {day} if mode == "pending" else set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: archives)
    monkeypatch.setattr(report_market_data, "report_coverage", lambda *_: pytest.fail("不应提前判定窗口不可补"))
    calls: list[date] = []
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation",
                        lambda d, *_, **__: calls.append(d) or {"status": "ready", "archived": True})
    params = {"import": {"target_dates": [str(day)]}, "month": {"month": "2026-12"}}.get(mode, {})
    result = jobs.run_rotation_job(task_registry.TaskContext(params=params), recovery=mode != "manual",
                                   repair_inputs=True, now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))
    assert calls == [day] and result["filled"] == 1


def test_recovery_batches_only_missing_concept_sessions(monkeypatch: pytest.MonkeyPatch,
                                                        calendar: VerifiedTradingDays) -> None:
    """定时核对两类归档，已齐的日期跳过，共用一次概念日线读取。"""
    complete = {day.isoformat(): {"status": "ready"} for day in calendar.days[:-1]}
    ready_concept = {"2026-11-27": {"status": "ready"}, "2026-11-30": {"status": "ready"}}
    monkeypatch.setattr(jobs, "_pending_imports", lambda: set())
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives",
                        lambda start, end, group: complete if group == "industry" else ready_concept)
    sources = object()
    batches: list[tuple[date, date]] = []
    calls: list[date] = []

    def prepare(start: date, end: date, evidence: VerifiedTradingDays, *, now: datetime,
                windows: tuple[int, ...]) -> object:
        assert evidence is calendar and now.hour == 18
        assert windows == sector_rotation.WINDOWS
        batches.append((start, end))
        return sources

    def compute(day: date, evidence: VerifiedTradingDays, *, now: datetime, group: str,
                sources: object, windows: tuple[int, ...]) -> dict[str, Any]:
        assert group == "concept" and sources is prepared and evidence is calendar
        calls.append(day)
        return {"status": "ready", "archived": True}

    prepared = sources
    monkeypatch.setattr("client.services.sector_rotation_concepts.prepare_concept_rotation", prepare)
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)
    ctx = task_registry.TaskContext()

    result = jobs.run_rotation_job(ctx, recovery=True, group="all", now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))

    assert batches == [(date(2026, 12, 1), date(2026, 12, 2))]
    assert calls == [date(2026, 12, 2), date(2026, 12, 1)]
    assert result["filled"] == 2 and not result["day_results"]
    assert set(result["group_day_results"]["concept"]) == {"2026-12-01", "2026-12-02"}


def test_backfill_stops_after_committed_date(monkeypatch: pytest.MonkeyPatch,
                                            calendar: VerifiedTradingDays) -> None:
    """停止发生在两个日期之间，已提交结果保持可追踪。"""
    ctx = task_registry.TaskContext({"month": "2026-11"})
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: {})

    def compute(day: date, evidence: VerifiedTradingDays, *, now: datetime, group: str,
                windows: tuple[int, ...]) -> dict[str, Any]:
        assert group == "industry"
        assert day == date(2026, 11, 27) and evidence is calendar and now.hour == 18
        ctx.request_stop()
        return {"status": "ready", "archived": True}

    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)

    result = jobs.run_rotation_job(ctx, recovery=False, now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))

    assert result["cancelled"] and result["total"] == 2 and result["filled"] == 1
    assert ctx.collection_progress_snapshot()["phase"] == "已停止"


def test_backfill_passes_only_missing_retryable_window(monkeypatch: pytest.MonkeyPatch,
                                                       calendar: VerifiedTradingDays) -> None:
    """日状态部分归档时只安排可补证窗，完整和已知源缺口跳过。"""
    day = date(2026, 11, 27)
    ready = {str(window): {"status": "ready"} for window in (1, 3, 5)}
    stored = {day.isoformat(): {"status": "partial", "window_status": {
        **ready, "10": {"status": "partial", "diagnostics": {"retryable": False}},
        "20": {"status": "partial", "diagnostics": {"retryable": True}},
    }}}
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: stored)
    repairs = []
    monkeypatch.setattr("client.services.sector_rotation_tdx.repair_rotation_price_proofs",
                        lambda plan, *_args, **_kwargs: repairs.append(plan) or {"proof_codes": 1})
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", lambda *_, **kwargs: {
        "status": "ready", "archived": kwargs["windows"] == (20,),
    })

    ctx = task_registry.TaskContext({"target_dates": [day.isoformat()]})
    result = jobs.run_rotation_job(ctx, recovery=False, now=datetime(2026, 12, 2, 18, tzinfo=BEIJING))

    assert repairs == [{day: (20,)}]
    assert result["skipped_windows"] == 3 and result["filled"] == 1
    assert result["day_results"][day.isoformat()]["windows"] == [20]


def test_manual_refresh_checks_only_selected_day_and_preserves_complete_windows(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays,
) -> None:
    """日线未达标时只核验覆盖，就绪后只补所选日的一个缺窗。"""
    day = date(2026, 12, 2)
    now = datetime(2026, 12, 2, 17, tzinfo=BEIJING)
    ready = {str(window): {"status": "ready"} for window in (1, 3, 5, 10)}
    stored = {day.isoformat(): {"status": "partial", "window_status": ready}}
    repairs = []

    def archives(start: date, end: date, group: str) -> dict[str, Any]:
        assert (start, end, group) == (day, day + timedelta(days=1), "industry")
        return stored

    def compute(target: date, verified: VerifiedTradingDays, *, now: datetime, group: str,
                windows: tuple[int, ...]) -> dict[str, Any]:
        assert (target, verified, group, windows) == (day, calendar, "industry", (20,))
        return {"status": "ready", "archived": True, "version": "v2"}

    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", archives)
    monkeypatch.setattr(sector_rotation, "compute_sector_rotation", compute)
    monkeypatch.setattr("client.services.sector_rotation_tdx.repair_rotation_price_proofs",
                        lambda plan, *_, **__: repairs.append(plan) or {})
    monkeypatch.setattr(report_market_data, "report_coverage", lambda *_: Coverage(0, 5000, 0, "missing_dates"))
    ctx = task_registry.TaskContext({"target_date": day.isoformat(), "group": "industry"})

    waiting = jobs.run_rotation_job(ctx, recovery=False, now=now)
    assert waiting["postponed"] and waiting["target_date"] == day.isoformat()
    assert waiting["day_results"][day.isoformat()]["reason"] == "等待通达信日 K 达标（有效 0 只，参考 5000）"
    assert not repairs

    monkeypatch.setattr(report_market_data, "report_coverage", lambda *_: Coverage(5000, 5000, 1, None))
    result = jobs.run_rotation_job(ctx, recovery=False, now=now)
    assert set(result["day_results"]) == {day.isoformat()}
    assert result["filled"] == 1 and result["skipped_windows"] == 4
    assert repairs == [{day: (20,)}]

    stored[day.isoformat()]["status"] = "ready"
    ready["20"] = {"status": "ready"}
    complete = jobs.run_rotation_job(ctx, recovery=False, now=now)
    assert complete["day_results"][day.isoformat()]["archived"] is False
    assert complete["skipped"] == 1 and complete["total"] == 0
    assert repairs == [{day: (20,)}]


@pytest.mark.parametrize(("target", "reason"), [
    ("2026-12-02", "market_not_closed"), ("2026-11-28", "not_trading_day"),
])
def test_manual_refresh_does_not_read_unclosed_or_nontrading_dates(
    monkeypatch: pytest.MonkeyPatch, calendar: VerifiedTradingDays, target: str, reason: str,
) -> None:
    """盘中与休市只反馈等待原因，不查询归档。"""
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: pytest.fail("不应读取归档"))
    ctx = task_registry.TaskContext({"target_date": target, "group": "concept"})

    result = jobs.run_rotation_job(ctx, recovery=False, now=datetime(2026, 12, 2, 14, tzinfo=BEIJING))

    assert result["postponed"] and result["day_results"][target]["reason_code"] == reason


def test_rotation_calendar_reports_prerequisites_and_archives(monkeypatch: pytest.MonkeyPatch) -> None:
    """月历区分已发布、部分、待办、日 K 缺口和休市。"""
    sample_days = [
        ("2026-11-23", "ready", True), ("2026-11-24", "ready", True),
        ("2026-11-25", "partial", True), ("2026-11-26", "ready", True),
        ("2026-11-28", "closed", False), ("2026-11-30", "ready", False),
    ]
    monkeypatch.setattr(jobs, "read_kline_calendar", lambda *_, **__: {"days": [
        {"date": day, "status": status, "can_import": can_import, "valid_count": 80,
         "baseline_count": 100, "reason": None} for day, status, can_import in sample_days
    ]})
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda *_: {
        "2026-11-23": {"status": "ready", "version": "v1"},
        "2026-11-24": {"status": "partial", "coverage": {
            "board_count": 10, "window_counts": {"1": 10, "3": 10, "5": 10, "10": 10, "20": 0},
        }, "window_status": {
            "1": {"status": "ready", "reason": None}, "3": {"status": "ready", "reason": None},
            "5": {"status": "ready", "reason": None}, "10": {"status": "ready", "reason": None},
            "20": {"status": "partial", "reason": "该窗口暂无达到正式排行条件的行业"},
        }},
    })
    monkeypatch.setattr(jobs, "_recent_attempts", lambda *_: {
        "2026-11-26": {"reason_code": "missing_benchmark", "reason": "同期指数缺失"},
    })

    payload = jobs.read_rotation_calendar(now=datetime(2026, 11, 30, 12, tzinfo=BEIJING))

    assert [row["status"] for row in payload["days"]] == [
        "ready", "partial", "blocked", "missing", "non_trading", "pending",
    ]
    assert [row["date"] for row in payload["days"] if row["can_backfill"]] == ["2026-11-24", "2026-11-26"]
    assert payload["days"][3]["reason"] == "同期指数缺失"
    assert payload["days"][1]["windows"][2] == {
        "window": 5, "ranked_count": 10, "board_count": 10, "status": "ready", "reason": None,
    }
    assert payload["days"][1]["windows"][-1]["reason"] == "该窗口暂无达到正式排行条件的行业"


def test_calendar_marks_legacy_windows_and_concept_independently(monkeypatch: pytest.MonkeyPatch,
                                                             calendar: VerifiedTradingDays) -> None:
    """旧行业归档可增量升级，概念月历按独立真实交易日列出缺档。"""
    monkeypatch.setattr(jobs, "_recent_attempts", lambda *_: {})
    monkeypatch.setattr(jobs, "read_kline_calendar", lambda *_, **__: {"days": [
        {"date": "2026-11-27", "status": "ready", "can_import": True, "reason": None},
    ]})
    monkeypatch.setattr(sector_rotation, "list_sector_rotation_archives", lambda start, end, group: {
        "2026-11-27": {"status": "ready", "version": "117.1-r1", "coverage": {"window_counts": {"5": 100}}},
    } if group == "industry" else {})
    now = datetime(2026, 12, 2, 12, tzinfo=BEIJING)
    month = date(2026, 11, 1)

    industry = jobs.read_rotation_calendar(month, now=now)
    concept = jobs.read_rotation_calendar(month, now=now, group="concept")

    assert industry["days"][0]["reason_code"] == "window_not_archived" and industry["days"][0]["can_backfill"]
    assert concept["group"] == "concept"
    assert [day["date"] for day in concept["days"] if day["can_backfill"]] == ["2026-11-27", "2026-11-30"]


def test_rest_passes_exact_query_and_backfill_month(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    """页面读取使用完整榜单，历史补全通过已有后台任务协议。"""
    monkeypatch.setattr(sector_rotation, "query_sector_rotation", lambda **kwargs: kwargs)
    monkeypatch.setattr("client.app.task_api.trigger_task", lambda key, **kwargs: {"key": key, **kwargs})
    client = app.test_client()

    result = client.get("/api/local/market/sector-rotation?date=2026-11-30&window=20&version=v2").get_json()["data"]
    response = client.post("/api/local/tasks/sector_rotation_backfill/trigger", json={"month": "2026-11", "group": "concept"})

    assert (result["trade_date"], result["window"], result["version"], result["limit"]) == ("2026-11-30", 20, "v2", None)
    assert response.get_json()["data"]["params"] == {"month": "2026-11", "group": "concept"}
    assert client.get("/api/local/market/sector-rotation/dates?month=2026-1").status_code == 400
    assert client.get("/api/local/market/sector-rotation/dates?group=wrong").status_code == 400


def test_rest_requires_one_exact_refresh_date(app: Flask) -> None:
    """非法日期和混用批次参数在启动后台任务前被拒绝。"""
    client = app.test_client()
    endpoint = "/api/local/tasks/sector_rotation_backfill/trigger"
    future = (datetime.now(BEIJING).date() + timedelta(days=1)).isoformat()

    for params in ({"target_date": "20261202"}, {"target_date": None}, {"target_date": future},
                   {"target_date": "2026-12-02", "month": "2026-12"}):
        assert client.post(endpoint, json=params).status_code == 400


def test_fund_metric_uses_separate_query_and_backfill(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    """资金指标将日期、窗口、方向和版本传给独立归档查询。"""
    for method in ("query_fund_rotation", "query_fund_matrix"):
        monkeypatch.setattr(f"client.services.sector_rotation_fund_archive.{method}", lambda **kwargs: kwargs)
    monkeypatch.setattr("client.services.sector_rotation_fund_jobs.read_fund_calendar",
                        lambda first, *, group: {"month": first.isoformat(), "group": group, "metric": "fund_flow"})
    monkeypatch.setattr("client.app.task_api.trigger_task", lambda key, **kwargs: {"key": key, **kwargs})
    client = app.test_client()
    base = "/api/local/market/sector-rotation"
    query = "?date=2026-12-01&group=concept&window=10&version=fund-r21&metric=fund_flow&direction=down"

    detail = client.get(base + query + "&board_id=concept-BK1128").get_json()["data"]
    matrix = client.get(base + "/matrix" + query).get_json()["data"]
    dates = client.get(base + "/dates?month=2026-12&group=concept&metric=fund_flow").get_json()["data"]
    task = client.post("/api/local/tasks/sector_rotation_backfill/trigger",
                       json={"group": "concept", "metric": "fund_flow"}).get_json()["data"]
    refresh = {"group": "concept", "metric": "fund_flow", "target_date": "2026-12-01"}

    assert matrix == {"trade_date": "2026-12-01", "window": 10, "group": "concept", "version": "fund-r21", "direction": "down"}
    assert detail == {**matrix, "board_id": "concept-BK1128", "limit": None}
    assert dates == {"month": "2026-12-01", "group": "concept", "metric": "fund_flow"}
    assert task["params"] == {"group": "concept", "metric": "fund_flow"}
    assert client.post("/api/local/tasks/sector_rotation_backfill/trigger", json=refresh).get_json()["data"]["params"] == refresh
    assert client.get(base + "?metric=fund_flow&mode=intraday").status_code == 400
    assert client.get(base + "/matrix?metric=bad").status_code == 400


def test_cron_and_startup_recovery_use_shared_task() -> None:
    """北京时间 18:00、21:00 定时运行，重启后补核且手动历史任务没有新班次。"""
    scheduler = task_scheduler.start_scheduler()
    try:
        job = scheduler.get_job(jobs.ROTATION_DAILY)
        assert job is not None and list(job.args) == [jobs.ROTATION_DAILY]
        for hour in (18, 21):
            expected = datetime(2026, 12, 2, hour, tzinfo=BEIJING)
            assert job.trigger.get_next_fire_time(None, expected - timedelta(seconds=1)) == expected
            fund = scheduler.get_job(FUND_ROTATION_DAILY)
            assert fund is not None and fund.args == (FUND_ROTATION_DAILY,)
            fund_time = expected.replace(minute=15)
            assert fund.trigger.get_next_fire_time(None, fund_time - timedelta(seconds=1)) == fund_time
        assert scheduler.get_job("sector_rotation_recovery").args == (jobs.ROTATION_DAILY,)
        assert scheduler.get_job("sector_rotation_fund_recovery").args == (FUND_ROTATION_DAILY,)
        assert scheduler.get_job(jobs.ROTATION_BACKFILL) is None
    finally:
        task_scheduler.shutdown_scheduler()


def test_rest_opts_into_both_rotation_metrics(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    """双指标选项在榜单和矩阵使用同样的参数，原有调用不补读。"""
    monkeypatch.setattr(sector_rotation, "query_sector_rotation", lambda **kwargs: {"rows": []})
    monkeypatch.setattr(sector_rotation, "query_sector_rotation_matrix", lambda **kwargs: {"columns": []})

    def attach(result: dict[str, Any], **kwargs: Any) -> None:
        result["comparison"] = kwargs

    monkeypatch.setattr(sector_rotation, "attach_rotation_comparison", attach)
    client = app.test_client()
    base = "/api/local/market/sector-rotation"
    args = "?group=concept&window=3&with_comparison=1&comparison_version=fund-r2"
    expected = {"group": "concept", "window": 3, "metric": "return", "version": "fund-r2"}

    assert client.get(base + args).get_json()["data"]["comparison"] == expected
    assert client.get(base + "/matrix" + args).get_json()["data"]["comparison"] == expected
    assert client.get(base).get_json()["data"] == {"rows": []}
