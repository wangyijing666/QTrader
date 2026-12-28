"""定时任务中心 API 测试（task_api + task_registry，spec 17）

覆盖：
- GET  /api/local/tasks：返回全部任务清单+ 字段齐全 + 状态字段
- POST /api/local/tasks/<key>/trigger：触发成功 / 未知 key 404 / 同 key 运行中防重入

任务测试使用固定采集输入和隔离 MySQL；通达信核验使用临时目录。
"""
from collections.abc import Callable, Iterator
from pathlib import Path
import threading
import time

import pytest

pytestmark = pytest.mark.e2e


def _check_trade_stock_daily_table():
    """检查 trade_stock_daily 表是否存在"""
    try:
        from client.services.db_pool import execute_query
        rows = execute_query("SHOW TABLES LIKE 'trade_stock_daily'")
        return len(rows) > 0
    except Exception:
        return False


requires_trade_stock_daily = pytest.mark.skipif(
    not _check_trade_stock_daily_table(),
    reason="需要 trade_stock_daily 表"
)
from flask import Flask
from flask.testing import FlaskClient
from unittest.mock import MagicMock

from client.app.task_api import task_bp
from client.services import task_registry
from client.services.task_registry import TASKS

KNOWN_KEYS = ["tdx_import", "tdx_file_check", "tdx_minute", "financial", "news", "macro", "report", "calendar", "catalyst",
              "morning_brief",       # 盘前晨报（54-SPEC，工作日 08:45）
              "plan_review", "report_backfill", "sector_rotation_daily", "sector_rotation_fund_daily", "sector_rotation_backfill",
              "factor_research", "industry_factor_replay", "close_factors"]


def test_news_maintenance_is_exposed_and_rejects_automatic_trigger(client) -> None:
    """维护入口能被页面识别，非手动调用不能开始全市场补采。"""
    response = client.get("/api/local/tasks")
    tasks = response.get_json()["data"]["tasks"]
    assert next(task for task in tasks if task["key"] == "news")["maintenance_only"] is True
    assert task_registry.trigger_task("news") == {"triggered": False, "reason": "maintenance_only"}
    assert task_registry.get_task("news")["running"] is False


def test_active_factor_task_reuses_only_the_same_factor_selection(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from client.services import task_registry

    dates = {"start_date": "2026-09-21", "end_date": "2026-11-19", "out_of_sample_start": "2026-10-28"}
    run_id = "a" * 32
    state = task_registry._STATE[task_registry.FACTOR_RESEARCH]
    active = task_registry.TaskContext(params={
        **dates, "factor_keys": ["momentum_20d", "rsi_14d"], "factor_run_id": run_id,
    })
    monkeypatch.setitem(state, "running", True)
    monkeypatch.setitem(state, "_ctx", active)
    endpoint = "/api/local/tasks/factor_research/trigger"

    same = client.post(endpoint, json={**dates, "factor_keys": ["rsi_14d", "momentum_20d"]})
    different = client.post(endpoint, json={**dates, "factor_keys": ["momentum_20d", "mfi_14d"]})

    assert same.get_json()["data"] == {
        "triggered": False, "reused": True, "status": "running", "run_id": run_id,
    }
    assert different.get_json()["data"] == {"triggered": False, "reason": "running"}


def test_report_backfill_accepts_only_one_kind_and_has_a_targeted_status(client: FlaskClient) -> None:
    """入口只接受报表品种，最近三十日范围始终由后端确定。"""
    key = "report_backfill"
    route = f"/api/local/tasks/{key}"
    response = client.get(route)
    assert response.status_code == 200
    assert response.get_json()["data"]["maintenance_only"] is True
    assert client.get("/api/local/tasks/not_a_task").status_code == 404
    for body in ({}, {"scope": {"report_kind": "news"}}, {"scope": {"report_kind": "brief", "month": "2026-10"}}):
        assert client.post(f"{route}/trigger", json=body).status_code == 400
    assert task_registry.trigger_task(key) == {"triggered": False, "reason": "maintenance_only"}


def test_report_backfill_preserves_scope_progress_and_history_after_stop(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从手动 API 到后台进度、互斥、停止和隔离库的终态记录。"""
    from client.services import report_backfill, task_history_storage

    entered = threading.Event()
    release = threading.Event()
    key = "report_backfill"
    route = f"/api/local/tasks/{key}"
    scope = {"report_kind": "brief"}

    def execute(ctx: task_registry.TaskContext) -> dict:
        assert ctx.params == {"scope": scope}
        ctx.set_collection_progress({
            "phase": "补全缺少报表的交易日", "unit": "天", "done": 1, "total": 2, "current": "2026-11-30",
            "batch": "2026-11-02 至 2026-12-01", "metrics": {"已补全": (1, "天")},
        })
        entered.set()
        assert release.wait(5)
        return {"done": 1, "total": 2, "filled": 1, "day_results": {"2026-11-27": {"status": "filled"}}}

    monkeypatch.setattr(report_backfill, "run_report_backfill", execute)
    try:
        assert client.post(f"{route}/trigger", json={"scope": scope}).get_json()["data"]["triggered"]
        assert entered.wait(5)
        state = client.get(route).get_json()["data"]
        assert state["scope"] == scope and state["collection_progress"]["current"] == "2026-11-30"
        other = client.post(f"{route}/trigger", json={"scope": {"report_kind": "review"}})
        assert other.get_json()["data"]["reason"] == "running"
        assert client.post(f"{route}/stop").get_json()["data"]["stopped"]
    finally:
        release.set()
        _wait(lambda: not task_registry.get_task(key)["running"], timeout=5)

    latest = task_history_storage.query_latest_report_backfill("brief")
    assert latest["status"] == "cancelled" and latest["result"]["filled"] == 1
    assert latest["result"]["scope"] == scope



@pytest.fixture(autouse=True)
def _reset_state():
    """每个用例前重置注册表状态，保证隔离"""
    for t in TASKS:
        task_registry._STATE[t["key"]] = {
            "running": False, "last_started_at": None, "last_run_at": None,
            "last_result": None, "last_error": None,
            "cancel_requested": False, "cancelled": False,
            "log": [], "_ctx": None,
        }
    yield


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(task_bp, url_prefix="/api/local")
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def captured_runs(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """保留真实历史自增 ID，结束后只清理本用例的记录。"""
    from client.services import task_history_storage as history
    from client.services.db_pool import execute_write

    runs: list[int] = []
    start = history.start_run

    def capture(task_key: str, task_name: str, *, metadata: dict | None = None) -> int:
        """写入原历史记录并保留其标识。"""
        run_id = start(task_key, task_name, metadata=metadata)
        runs.append(run_id)
        return run_id

    monkeypatch.setattr(history, "start_run", capture)
    yield runs
    for run_id in reversed(runs):
        execute_write("DELETE FROM agent_trace_run WHERE task_run_id=%s", (run_id,))
        execute_write("DELETE FROM task_run_history WHERE id=%s", (run_id,))


def _replace_collect_fn(key, fn):
    """临时替换某任务的 collect_fn，返回原函数（测后恢复）"""
    for t in TASKS:
        if t["key"] == key:
            orig = t["collect_fn"]
            t["collect_fn"] = fn
            return orig
    raise KeyError(key)


@pytest.mark.parametrize(("key", "scope"), [
    ("financial", {"stock_code": "510300.SH"}),
    ("news", {"stock_code": "600519.SZ"}),
    ("report", {}),
    ("macro", {"indicator": "unknown"}),
    ("calendar", {"start_date": "2026-11-01", "end_date": "2026-12-09"}),
    ("calendar", {"start_date": "2026-02-30", "end_date": "2026-03-01"}),
    ("catalyst", {"source": "unknown"}),
    ("tdx_import", {"stock_code": "600519.SH"}),
])
def test_invalid_collection_scope_creates_no_run(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, key: str, scope: dict[str, str],
) -> None:
    """无效范围在启动前拒绝，不能误触发整项采集。"""
    start = MagicMock()
    task = next(item for item in TASKS if item["key"] == key)
    monkeypatch.setitem(task, "collect_fn", MagicMock())
    monkeypatch.setattr("client.services.task_history_storage.start_run", start)
    response = client.post(f"/api/local/tasks/{key}/trigger", json={"scope": scope})
    assert response.status_code == 400
    start.assert_not_called()


def test_scoped_calendar_stays_visible_until_it_finishes(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, captured_runs: list[int],
) -> None:
    """日期区间传到采集器，同一个任务阻止重入，采集范围随状态和历史保留。"""
    from datetime import date
    from client.services.calendar_collector import CalendarCollector
    from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress

    release = threading.Event()
    ready = threading.Event()

    def collect(
        collector: CalendarCollector, start: date, end: date, *,
        progress_update: CollectionProgressCallback, **kwargs: object,
    ) -> dict[str, int]:
        assert (start, end) == (date(2026, 11, 2), date(2026, 11, 3))
        publish_collection_progress(progress_update, "逐日核验事件", "天", done=1, total=2, current=end.isoformat())
        ready.set()
        release.wait(5)
        return {"checked_days": 2, "collected": 7}

    monkeypatch.setattr(CalendarCollector, "collect_range", collect)
    scope = {"start_date": "2026-11-02", "end_date": "2026-11-03"}
    assert client.post("/api/local/tasks/calendar/trigger", json={"scope": scope}).get_json()["data"]["triggered"]
    try:
        assert ready.wait(3)
        data = client.get("/api/local/tasks/collection-status").get_json()["data"]["tasks"]
        status = next(task for task in data if task["key"] == "calendar")
        assert status["running"] and status["scope"] == scope
        full = client.get("/api/local/tasks").get_json()["data"]["tasks"]
        progress = next(task for task in full if task["key"] == "calendar")["collection_progress"]
        assert progress["done"] == 1 and progress["total"] == 2
        assert progress["current"] == "2026-11-03" and status["collection_progress"] == progress
        assert client.post("/api/local/tasks/calendar/trigger").get_json()["data"]["reason"] == "running"
    finally:
        release.set()
        _wait(lambda: not task_registry._STATE["calendar"]["running"])
    data = client.get("/api/local/tasks/collection-status").get_json()["data"]["tasks"]
    status = next(task for task in data if task["key"] == "calendar")
    assert status["last_attempt"]["status"] == "completed"
    assert status["last_attempt"]["result"]["scope"] == scope
    assert status["last_attempt"]["result"]["checked_days"] == 2
    assert status["collection_progress"] is None
    assert len(captured_runs) == 1


@pytest.mark.parametrize("key", ["financial", "news", "report"])
def test_stock_scope_calls_only_the_selected_stock(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, key: str,
) -> None:
    """按单股调用对应采集器，历史保留规范化代码。"""
    finish = MagicMock()
    start = MagicMock(return_value=123)
    monkeypatch.setattr("client.services.task_history_storage.start_run", start)
    monkeypatch.setattr("client.services.task_history_storage.finish_run", finish)
    args: dict[str, object] = {}
    if key == "financial":
        source = MagicMock()
        collect = source.collect_financial
        collect.return_value = 4
        args = {"strict": True}
        monkeypatch.setattr("client.services.data_source.DataSourceManager.get_active", lambda self: source)
        monkeypatch.setattr(task_registry, "_skip_if_qmt_disabled", lambda ctx: None)
    elif key == "news":
        collect = MagicMock(return_value=3)
        args = {"page_size": 10, "recent_overlap": True}
        monkeypatch.setattr("client.services.news_storage.fetch_and_store_stock_news", collect)
    else:
        collect = MagicMock(return_value={"recommend": 1, "forecast": 1})
        monkeypatch.setattr("client.services.report_collector.ReportDataCollector.collect_for_stock", collect)

    response = client.post(f"/api/local/tasks/{key}/trigger", json={"scope": {"stock_code": "000001"}})
    assert response.get_json()["data"]["triggered"] is True
    _wait(lambda: not task_registry._STATE[key]["running"])
    collect.assert_called_once_with("000001.SZ", **args)
    scope = {"stock_code": "000001.SZ"}
    assert start.call_args.kwargs["metadata"] == {"scope": scope, "trigger": "manual"}
    assert finish.call_args.args == (123, "completed")
    assert finish.call_args.kwargs["result"]["scope"] == scope


@pytest.mark.parametrize("payload", [b'{"start_date":"2026-12-09"}', b'{"stock_code":"600519"}',
                                    b'{"scope":null}', b'{"scope":', b'null'])
def test_news_invalid_scope_never_starts_market(client: FlaskClient, payload: bytes) -> None:
    """缺失范围层或请求破损时拒绝启动全市场任务。"""
    response = client.post("/api/local/tasks/news/trigger", data=payload, content_type="application/json")
    assert response.status_code == 400


@pytest.mark.parametrize("key", ["calendar", "catalyst"])
def test_market_collection_shares_task_run(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """行情页启动的采集能在任务中心看到，任务运行中不能重复启动。"""
    from client.app.market_api import market_bp

    app = Flask(__name__)
    app.register_blueprint(task_bp, url_prefix="/api/local")
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    api = app.test_client()
    release = threading.Event()
    finish = MagicMock()
    result: dict[str, int | str] = {"collected": 1}
    if key == "calendar":
        result.update(failed_days=1, reason="1/38 天请求失败，HTTP 403")

    def _collect(ctx: task_registry.TaskContext) -> dict[str, int | str]:
        release.wait(5)
        return result

    task = next(t for t in TASKS if t["key"] == key)
    monkeypatch.setitem(task, "collect_fn", _collect)
    monkeypatch.setattr("client.services.task_history_storage.start_run", lambda *args: 123)
    monkeypatch.setattr("client.services.task_history_storage.finish_run", finish)
    try:
        market_result = api.post(f"/api/local/market/{key}/collect").get_json()["data"]
        assert market_result == {"status": "collecting", "triggered": True, "key": key}
        repeated = api.post(f"/api/local/tasks/{key}/trigger").get_json()["data"]
        assert repeated == {"triggered": False, "reason": "running"}
    finally:
        release.set()
        _wait(lambda: not task_registry._STATE[key]["running"])
    status = "failed" if key == "calendar" else "completed"
    finish.assert_called_once_with(123, status, result=result, error=result.get("reason"))


# ── GET /api/local/tasks ─────────────────────────────

class TestListTasks:
    def test_returns_all_tasks(self, client):
        """返回全部已注册的采集与报表任务。"""
        resp = client.get("/api/local/tasks")
        assert resp.status_code == 200
        data = resp.get_json()
        keys = [t["key"] for t in data["data"]["tasks"]]
        assert keys == KNOWN_KEYS

    def test_task_fields_complete(self, client):
        """每个任务字段齐全（元数据 + 状态字段）"""
        resp = client.get("/api/local/tasks")
        task = resp.get_json()["data"]["tasks"][0]
        for field in ("key", "name", "desc", "schedule", "source",
                      "running", "last_run_at", "last_result", "last_error"):
            assert field in task

    def test_initial_state_idle(self, client):
        """初始状态：未运行、无上次结果"""
        task = client.get("/api/local/tasks").get_json()["data"]["tasks"][0]
        assert task["running"] is False
        assert task["last_run_at"] is None
        assert task["last_result"] is None


# ── POST /api/local/tasks/<key>/trigger ──────────────

class TestTrigger:
    def test_legacy_financial_start_uses_task_center(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from client.app.market_api import market_bp

        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        trigger = MagicMock(return_value={"triggered": False, "reason": "running"})
        monkeypatch.setattr(task_registry, "trigger_task", trigger)
        response = app.test_client().post("/api/local/market/financial/collect-all")
        assert response.get_json()["data"] == {"collecting": True}
        trigger.assert_called_once_with("financial", manual=True)

    def test_financial_skip_is_not_completed(
        self, client: Flask, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finish = MagicMock()
        monkeypatch.setattr(task_registry, "_skip_if_qmt_disabled",
                            lambda ctx: {"skipped": True, "reason": "QMT 已手动停用"})
        monkeypatch.setattr("client.services.task_history_storage.start_run", lambda *args: 123)
        monkeypatch.setattr("client.services.task_history_storage.finish_run", finish)
        assert client.post("/api/local/tasks/financial/trigger").get_json()["data"]["triggered"]
        _wait(lambda: not task_registry._STATE["financial"]["running"])
        assert finish.call_args.args[:2] == (123, "skipped")
        assert finish.call_args.kwargs["result"]["reason"] == "QMT 已手动停用"

    @pytest.mark.parametrize(("result", "status"), [
        ({"mode": "daily", "rows_inserted": 42, "failed_codes": 1}, "failed"),
        ({"skipped": True, "reason": "等待通达信日线下载完成"}, "postponed"),
    ])
    def test_tdx_导入未完成写入真实状态(
        self, client: Flask, monkeypatch: pytest.MonkeyPatch,
        result: dict[str, object], status: str,
    ) -> None:
        from client.services.tdx_import_service import TdxImportService

        finish = MagicMock()
        monkeypatch.setattr(TdxImportService, "run", MagicMock(return_value=result))
        start = MagicMock(return_value=123)
        monkeypatch.setattr("client.services.task_history_storage.start_run", start)
        monkeypatch.setattr("client.services.task_history_storage.finish_run", finish)
        assert client.post("/api/local/tasks/tdx_import/trigger").get_json()["data"]["triggered"]
        _wait(lambda: not task_registry._STATE["tdx_import"]["running"])
        assert start.call_args.kwargs["metadata"] == {"mode": "daily", "trigger": "manual"}
        assert finish.call_args.args[:2] == (123, status)
        assert finish.call_args.kwargs["result"]["trigger"] == "manual"

    def test_trigger_rejects_invalid_tdx_mode(self, client):
        resp = client.post(
            "/api/local/tasks/tdx_import/trigger",
            json={"mode": "invalid"},
        )
        assert resp.status_code == 400
        assert "mode" in resp.get_json()["msg"]

    @pytest.mark.parametrize("key", ["nonexistent", "kline_probe", "kline"])
    def test_trigger_unknown_key_404(self, client: FlaskClient, key: str) -> None:
        """未知任务 key → 404"""
        resp = client.post(f"/api/local/tasks/{key}/trigger")
        assert resp.status_code == 404

    def test_trigger_success_records_result(self, client):
        """触发成功：返回 triggered:true，状态表记录结果"""
        fn = MagicMock(return_value={"collected": 5, "skipped": 10})
        orig = _replace_collect_fn("report", fn)
        try:
            resp = client.post("/api/local/tasks/report/trigger")
            assert resp.status_code == 200
            assert resp.get_json()["data"] == {"triggered": True, "key": "report"}
            # 等后台线程完成
            _wait(lambda: not task_registry._STATE["report"]["running"])
            st = task_registry._STATE["report"]
            assert st["last_result"] == {"collected": 5, "skipped": 10}
            assert st["last_run_at"] is not None
            assert st["last_error"] is None
        finally:
            _replace_collect_fn("report", orig)

    def test_partial_failure_marks_task_error(self, client, monkeypatch):
        """采集结果含 failed 时不能显示为成功完成。"""
        import client.services.alert_router as ar
        monkeypatch.setattr(ar, "alert", lambda *a, **k: {})
        fn = MagicMock(return_value={"total": 10, "done": 10, "failed": 2})
        orig = _replace_collect_fn("report", fn)
        try:
            resp = client.post("/api/local/tasks/report/trigger")
            assert resp.status_code == 200
            _wait(lambda: not task_registry._STATE["report"]["running"])
            st = task_registry._STATE["report"]
            assert st["last_result"]["failed"] == 2
            assert "2 只处理失败" in (st["last_error"] or "")
        finally:
            _replace_collect_fn("report", orig)

    def test_trigger_exception_records_error(self, client):
        """触发执行抛异常：状态表记录错误，运行中标志复位"""
        def _boom(ctx=None):
            raise RuntimeError("boom")

        orig = _replace_collect_fn("report", _boom)
        try:
            resp = client.post("/api/local/tasks/report/trigger")
            assert resp.status_code == 200
            _wait(lambda: not task_registry._STATE["report"]["running"])
            st = task_registry._STATE["report"]
            assert "boom" in (st["last_error"] or "")
            assert st["running"] is False
        finally:
            _replace_collect_fn("report", orig)

    def test_告警慢不得阻塞状态翻转(self, client, monkeypatch):
        """回归（实测）：失败路径曾"先发告警再翻 running"，而告警首次 import 飞书 SDK
        要 ~12s，导致 running 迟迟不翻（前端一直"运行中"、等待型测试 3s 超时）。
        契约：告警可以慢，状态必须立刻翻。"""
        import client.services.alert_router as ar

        def _slow_alert(*a, **kw):
            time.sleep(1.5)          # 模拟外部渠道慢
            return {}

        monkeypatch.setattr(ar, "alert", _slow_alert)

        def _boom(ctx=None):
            raise RuntimeError("boom")

        orig = _replace_collect_fn("report", _boom)
        try:
            client.post("/api/local/tasks/report/trigger")
            t0 = time.time()
            _wait(lambda: not task_registry._STATE["report"]["running"], timeout=1.0)
            assert time.time() - t0 < 1.0, "状态翻转被告警阻塞"
            assert "boom" in (task_registry._STATE["report"]["last_error"] or "")
        finally:
            _replace_collect_fn("report", orig)

    def test_trigger_while_running_guard(self, client):
        """同 key 运行中再次触发 → triggered:false + reason running"""
        gate = threading.Event()
        release = threading.Event()

        def _blocking(ctx=None):
            gate.set()
            release.wait(5)
            return {"ok": True}

        orig = _replace_collect_fn("macro", _blocking)
        try:
            first = client.post("/api/local/tasks/macro/trigger")
            assert first.get_json()["data"]["triggered"] is True
            # 等第一个进入阻塞
            assert gate.wait(2)
            second = client.post("/api/local/tasks/macro/trigger")
            assert second.get_json()["data"] == {"triggered": False, "reason": "running"}
            release.set()
            _wait(lambda: not task_registry._STATE["macro"]["running"])
        finally:
            release.set()
            _replace_collect_fn("macro", orig)

    def test_重入被拒时不写历史记录(self, client, monkeypatch):
        """重入被拒不得写 task_run_history

        否则会留下一条永不 finish 的 running 孤儿行，下次启动被
        reconcile_orphan_runs 收敛成 cancelled —— 表现为「任务老中断」，
        实为假记录（09-25 G-H8）。
        """
        import client.services.task_history_storage as ths
        calls: list[str] = []
        orig_start = ths.start_run
        monkeypatch.setattr(ths, "start_run",
                            lambda k, n: (calls.append(k), orig_start(k, n))[1])

        gate, release = threading.Event(), threading.Event()

        def _blocking(ctx=None):
            gate.set()
            release.wait(5)
            return {"ok": True}

        orig = _replace_collect_fn("macro", _blocking)
        try:
            first = client.post("/api/local/tasks/macro/trigger")
            assert first.get_json()["data"]["triggered"] is True
            assert gate.wait(2)
            assert calls == ["macro"]  # 首次触发写了 1 条

            second = client.post("/api/local/tasks/macro/trigger")
            assert second.get_json()["data"]["reason"] == "running"
            assert calls == ["macro"]  # 重入被拒：不再写记录（无孤儿行）

            release.set()
            _wait(lambda: not task_registry._STATE["macro"]["running"])
        finally:
            release.set()
            _replace_collect_fn("macro", orig)


# ── POST /api/local/tasks/<key>/stop ─────────────────

class TestStop:
    @pytest.mark.parametrize("key", ["nonexistent", "kline_probe", "kline"])
    def test_stop_unknown_key_404(self, client: FlaskClient, key: str) -> None:
        """未知任务 stop → 404"""
        resp = client.post(f"/api/local/tasks/{key}/stop")
        assert resp.status_code == 404

    def test_stop_not_running(self, client):
        """未运行任务 stop → stopped:false + not_running"""
        resp = client.post("/api/local/tasks/report/stop")
        assert resp.status_code == 200
        assert resp.get_json()["data"] == {"stopped": False, "reason": "not_running"}

    def test_stop_running_task_sets_cancel(self, client):
        """运行中任务 stop → stopped:true，collect_fn 收到 cancel 信号，状态记录中断"""
        gate = threading.Event()
        release = threading.Event()
        saw_cancel = threading.Event()

        def _blocking(ctx=None):
            gate.set()
            release.wait(5)
            if ctx and ctx.check_cancel():
                saw_cancel.set()
            return {"ok": True}

        orig = _replace_collect_fn("news", _blocking)
        try:
            first = client.post("/api/local/tasks/news/trigger")
            assert first.get_json()["data"]["triggered"] is True
            assert gate.wait(2)
            resp = client.post("/api/local/tasks/news/stop")
            assert resp.status_code == 200
            assert resp.get_json()["data"] == {"stopped": True, "key": "news"}
            release.set()
            _wait(lambda: not task_registry._STATE["news"]["running"])
            assert saw_cancel.wait(1)
            st = task_registry._STATE["news"]
            assert st["cancel_requested"] is True
            assert st["cancelled"] is True
        finally:
            release.set()
            _replace_collect_fn("news", orig)


# ── 进度日志 ─────────────────────────────────────────

class TestLog:
    def test_ctx_log_recorded_in_task(self, client):
        """collect_fn 内 ctx.log() 的日志写入状态，tasks 返回 log"""
        def _with_log(ctx=None):
            if ctx:
                ctx.log("开始")
                ctx.log("完成")
            return {"ok": True}

        orig = _replace_collect_fn("calendar", _with_log)
        try:
            client.post("/api/local/tasks/calendar/trigger")
            _wait(lambda: not task_registry._STATE["calendar"]["running"])
            tasks = client.get("/api/local/tasks").get_json()["data"]["tasks"]
            cal = next(t for t in tasks if t["key"] == "calendar")
            msgs = [l["msg"] for l in cal["log"]]
            assert "开始" in msgs and "完成" in msgs
            assert "ts" in cal["log"][0]
        finally:
            _replace_collect_fn("calendar", orig)


def _wait(cond, timeout=3.0):
    """轮询等待条件成立（后台线程状态翻转）"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("等待状态翻转超时")


def _wait_for_task_evidence(run_id: int) -> None:
    """从独立连接等待指定任务的执行证据和任务历史均已终结。"""
    from client.services.db_pool import execute_query

    _wait(lambda: bool(execute_query(
        "SELECT t.trace_id FROM agent_trace_run t JOIN task_run_history h ON h.id=t.task_run_id "
        "WHERE h.id=%s AND t.status<>'running' AND h.status<>'running'", (run_id,),
    )), timeout=8.0)


@pytest.mark.parametrize("stop_after", [None, 0, 1])
def test_tdx_file_task_evidence_uses_real_counts_and_stop(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    captured_runs: list[int], stop_after: int | None,
) -> None:
    """走真实后台路径和日线解析，文件计数与有效股票数分别回读。"""
    from datetime import date
    import json
    import struct
    from types import SimpleNamespace

    from client.infra import execution_evidence as observe
    from client.services import execution_evidence_storage as storage, tdx_import_service as tdx, trading_calendar
    from client.services.db_pool import execute_query

    reference, target = date(2000, 9, 1), date(2000, 9, 4)
    verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, (reference, target))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: verified))
    config = tdx.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0)
    monkeypatch.setattr(tdx, "load_tdx_config", lambda: config)
    monkeypatch.setattr(tdx, "_last_daily_file_check", None)
    daily = tmp_path / "vipdoc" / "sh" / "lday"
    daily.mkdir(parents=True)
    (daily / "sh600001.day").write_bytes(b"".join(
        struct.pack("<IIIIIfII", day, 1000, 1100, 900, 1050, 10000.0, 100000, 0)
        for day in (20000901, 20000904)
    ))
    (daily / "sh600002.day").touch()
    (daily / "sh600003.day").write_bytes(b"invalid")

    entered, resume = threading.Event(), threading.Event()
    files_with_progress = tdx._files_with_progress

    def controlled(files: list[Path], report: tdx.FileProgressCallback | None) -> Iterator[Path]:
        """暂停下一份文件，让测试在确定的处理边界发出停止。"""
        for index, file in enumerate(files_with_progress(files, report)):
            if index == (stop_after or 0):
                entered.set()
                resume.wait(5)
            yield file

    monkeypatch.setattr(tdx, "_files_with_progress", controlled)
    key = "tdx_file_check"
    try:
        response = client.post(f"/api/local/tasks/{key}/trigger", json={"target_date": target.isoformat()})
        assert response.status_code == 200 and response.get_json()["data"]["triggered"]
        assert entered.wait(3)
        progress = task_registry.get_task(key)
        assert progress is not None
        assert progress["target_date"] == target.isoformat()
        assert progress["file_progress"] == {"processed": 0, "total": 3}
        if stop_after is not None:
            assert client.post(f"/api/local/tasks/{key}/stop").get_json()["data"]["stopped"]
    finally:
        resume.set()
        if captured_runs:
            _wait_for_task_evidence(captured_runs[0])

    [run_id] = captured_runs
    [history] = execute_query("SELECT status,result FROM task_run_history WHERE id=%s", (run_id,))
    [root] = execute_query(
        "SELECT trace_id,status FROM agent_trace_run WHERE task_run_id=%s AND entrypoint='task.tdx_file_check'",
        (run_id,),
    )
    events = storage.event_page(observe.default_principal(), root["trace_id"], limit=50, after_seq=0)
    positions = [(event["data"]["processed"], event["data"]["total"])
                 for event in events if event["event_type"] == "task.files.progress"]
    assert positions == ([(0, 3), (3, 3)] if stop_after is None
                         else [(0, 3), (1, 3)] if stop_after == 1 else [(0, 3)])
    [terminal] = [event["data"] for event in events if event["event_type"] == "task.history.terminal"]
    assert terminal == {"task_run_id": run_id, "status": history["status"], "committed": True}
    if stop_after is not None:
        assert root["status"] == history["status"] == "cancelled"
        observed_stop = next(event["data"] for event in events if event["event_type"] == "task.stop.observed")
        assert observed_stop["phase"] == "checking_files" and observed_stop["requested_at"]
        assert observed_stop["file_progress"] == {"processed": stop_after, "total": 3}
        spans = storage.span_page(observe.default_principal(), root["trace_id"], limit=30)
        [scan] = [span for span in spans if span["name"] == "tdx.check_daily_files"]
        assert scan["status"] == "cancelled"
    else:
        assert root["status"] == "succeeded" and history["status"] == "completed"
        assert json.loads(history["result"])["valid_count"] == 1
        captured = next(event["payload_id"] for event in events if event["payload_label"] == "tdx_daily_file_coverage")
        body = storage.read_chunk(observe.default_principal(), root["trace_id"], captured, 0)
        inventory = json.loads(body["text"])
        assert inventory["file_count"] == 3 and inventory["empty_files"] == 1 and inventory["damaged_files"] == 1
        assert len(inventory["errors"]) == 1 and "sh600003.day" in inventory["errors"][0]


@pytest.mark.parametrize("mode", ["ready", "download", "stop_download"])
def test_tdx_selected_import_archives_scan_source_phases_and_committed_batches(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, captured_runs: list[int],
    mode: str,
) -> None:
    """以真实后台任务、原始文件与测试库回读首次核验、复用、复核与写入。"""
    from datetime import date, timedelta
    import json
    import struct
    from types import SimpleNamespace
    from typing import Any
    from uuid import uuid4

    from client.infra import execution_evidence as observe
    from client.services import execution_evidence_storage as storage, tdx_import_service as tdx
    from client.services import tdx_minute_download, trading_calendar
    from client.services.db_pool import execute_query, execute_write

    reference, target = date(2000, 9, 1), date(2000, 9, 4)
    sessions = tuple(reference - timedelta(days=offset) for offset in range(4, -1, -1)) + (target,)
    verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, sessions)
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: verified))
    config = tdx.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0, online=False, use_local_hq_cache=False)
    service = tdx.TdxImportService(config, xdxr_fetcher=lambda _code, _market: [])
    monkeypatch.setattr(tdx, "load_tdx_config", lambda: config)
    monkeypatch.setattr(tdx, "TdxImportService", lambda: service)
    monkeypatch.setattr(tdx, "_last_daily_file_check", None)
    rotation_dispatches: list[tuple[list[str], list[str]]] = []
    monkeypatch.setattr(task_registry, "_dispatch_sector_rotation",
                        lambda _ctx, days, rechecks: rotation_dispatches.append((days, rechecks)))
    digits = f"600{uuid4().int % 1000:03d}"
    code = f"{digits}.SH"
    file = tmp_path / "vipdoc" / "sh" / "lday" / f"sh{digits}.day"
    file.parent.mkdir(parents=True)
    previous_bar = struct.pack("<IIIIIfII", 20000901, 1000, 1100, 900, 1050, 10000.0, 100000, 0)
    target_bar = struct.pack("<IIIIIfII", 20000904, 1000, 1100, 900, 1050, 10000.0, 100000, 0)
    download_needed = mode != "ready"
    stop_download = mode == "stop_download"
    file.write_bytes(previous_bar if download_needed else previous_bar + target_bar)
    download_calls: list[date] = []
    download_entered = threading.Event()
    parse_scans: list[date] = []
    scan_files = tdx.scan_tdx_files

    def record_scan(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """记录实际发起文件内容扫描的次数。"""
        day = kwargs["target_date"]
        assert isinstance(day, date)
        parse_scans.append(day)
        return scan_files(*args, **kwargs)

    def download_fixture(
        path: str, day: date, *, cancel: threading.Event | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        """用临时文件中的新增日线代替外部客户端，其他步骤仍走真实任务。"""
        assert download_needed and Path(path) == tmp_path and day == target
        download_calls.append(day)
        if stop_download:
            download_entered.set()
            assert cancel is not None and cancel.wait(5)
            raise InterruptedError("已停止盘后下载")
        file.write_bytes(file.read_bytes() + target_bar)

    monkeypatch.setattr(tdx, "scan_tdx_files", record_scan)
    monkeypatch.setattr(tdx_minute_download, "download_daily_files", download_fixture)
    tdx.ensure_tdx_schema()
    assert not execute_query(
        "SELECT id FROM trade_stock_daily WHERE stock_code=%s AND trade_date IN (%s,%s)", (code, reference, target),
    )
    assert not execute_query(
        "SELECT stock_code FROM report_price_evidence WHERE stock_code=%s AND start_date=%s AND end_date=%s",
        (code, target, target),
    )
    principal = observe.default_principal()
    params = {"target_date": target.isoformat()}
    try:
        assert tdx._write_daily_rows([(code, reference, 10, 11, 9, 10.5, 100, 1000, None, "tdx")]) == 1
        for key in ("tdx_file_check", "tdx_import"):
            assert client.post(f"/api/local/tasks/{key}/trigger", json=params).get_json()["data"]["triggered"]
            if stop_download and key == "tdx_import":
                assert download_entered.wait(3)
                assert client.post(f"/api/local/tasks/{key}/stop").get_json()["data"]["stopped"]
            _wait_for_task_evidence(captured_runs[-1])
        check_id, import_id = captured_runs
        [check] = execute_query("SELECT trace_id FROM agent_trace_run WHERE task_run_id=%s", (check_id,))
        source = storage.event_page(principal, check["trace_id"], limit=60, after_seq=0)
        [original] = [event for event in source if event["payload_label"] == "tdx_daily_file_coverage"]
        [imported] = execute_query("SELECT trace_id,evidence_state FROM agent_trace_run WHERE task_run_id=%s", (import_id,))
        [history] = execute_query("SELECT status,result,error FROM task_run_history WHERE id=%s", (import_id,))
        assert history["status"] == ("cancelled" if stop_download else "completed"), history["error"]
        assert imported["evidence_state"] == "complete"
        events = storage.event_page(principal, imported["trace_id"], limit=70, after_seq=0)
        [reuse] = [event["data"] for event in events if (event["data"] or {}).get("reused") is True]
        assert reuse["cache_source_state"] == "available"
        assert reuse["verified_at"] == original["data"]["verified_at"]
        assert reuse["source_trace_id"] == check["trace_id"] and reuse["source_payload_id"] == original["payload_id"]
        linked = storage.read_chunk(principal, imported["trace_id"], reuse["reference_payload_id"], 0)
        assert linked["source_trace_id"] == check["trace_id"] and linked["source_payload_id"] == original["payload_id"]
        origin_body = storage.read_chunk(principal, check["trace_id"], original["payload_id"], 0)
        assert linked["text"] == origin_body["text"] and linked["sha256"] == origin_body["sha256"]
        assert json.loads(linked["text"])["target_files"] == int(not download_needed)
        [terminal] = [event["data"] for event in events if event["event_type"] == "task.history.terminal"]
        assert terminal == {"task_run_id": import_id, "status": history["status"], "committed": True}
        phases = [event["data"]["phase"] for event in events if event["event_type"] == "task.phase.entered"]
        assert download_calls == ([target] if download_needed else [])
        daily_rows = execute_query(
            "SELECT id FROM trade_stock_daily WHERE stock_code=%s AND trade_date=%s AND data_source='tdx'", (code, target),
        )
        if stop_download:
            assert not rotation_dispatches
            assert not daily_rows and file.read_bytes() == previous_bar
            assert phases == ["checking_files", "downloading"] and parse_scans == [target]
            [download] = [span for span in storage.span_page(principal, imported["trace_id"], limit=30)
                          if span["name"] == "tdx.download_daily"]
            assert download["status"] == "cancelled"
            [stop] = [event["data"] for event in events if event["event_type"] == "task.stop.observed"]
            assert stop["phase"] == "downloading" and stop["requested_at"]
            assert not any(event["event_type"] == "task.mysql.progress" for event in events)
            return
        results = json.loads(history["result"])
        assert rotation_dispatches == [([target.isoformat()], [target.isoformat()])]
        assert results["rows_inserted"] == results["proof_codes"] == len(daily_rows) == 1
        expected_download = ["downloading", "verifying_files"] if download_needed else []
        assert phases == ["checking_files", *expected_download, "importing_mysql", "saving_mysql", "verifying_mysql"]
        assert parse_scans == ([target, target] if download_needed else [target])
        assert [event["data"]["processed"] for event in events
                if event["event_type"] == "task.mysql.progress"] == [0, 1, 2]
        assert [event["data"]["client_download_completed"] for event in events
                if "client_download_completed" in (event["data"] or {})] == ([True] if download_needed else [])
        [verified_coverage] = [event for event in events if event["payload_label"] == "tdx_mysql_coverage"]
        assert results["coverage"] == json.loads(storage.read_chunk(
            principal, imported["trace_id"], verified_coverage["payload_id"], 0,
        )["text"])
    finally:
        execute_write(
            "DELETE FROM report_price_evidence WHERE stock_code=%s AND start_date=%s AND end_date=%s",
            (code, target, target),
        )
        execute_write(
            "DELETE FROM trade_stock_daily WHERE stock_code=%s AND trade_date IN (%s,%s)", (code, reference, target),
        )


@pytest.mark.parametrize("break_receipt", [False, True])
def test_tdx_batch_progress_requires_a_commit_and_stops_after_evidence_failure(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, captured_runs: list[int], break_receipt: bool,
) -> None:
    """首批业务提交后断开实际证据事务，核对回滚和后续派发门禁。"""
    from datetime import date, datetime
    from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar
    import json
    from typing import Any
    from uuid import uuid4

    from client.infra import execution_evidence as observe
    from client.services import execution_evidence_storage as storage, report_evidence, tdx_import_service as tdx
    from client.services.db_pool import execute_query, execute_write
    from client.services.report_dates import BEIJING

    code = "T" + uuid4().hex[:16]
    target = date(2000, 9, 4)
    append_event = storage._append_event
    rolled_back: list[str] = []

    def disconnect_before_commit(
        cur: Any, trace_id: str, event_id: str, event_type: str, occurred_at: datetime,
        span_id: str | None, payload_id: str | None, data: dict[str, Any] | None,
    ) -> storage.Receipt:
        """只关闭当前测试库中持有目标证据事务的驱动连接。"""
        receipt = append_event(cur, trace_id, event_id, event_type, occurred_at, span_id, payload_id, data)
        if (break_receipt and data and data.get("table") == "trade_stock_daily"
                and data.get("effect_status") == "committed"):
            cur.execute("SELECT DATABASE()")
            assert cur.fetchone()[0].casefold() == "qtrader_test"
            rolled_back.append(event_id)
            cur.connection.close()
        return receipt

    tdx.ensure_tdx_schema()
    monkeypatch.setattr(storage, "_append_event", disconnect_before_commit)

    def collect(ctx: task_registry.TaskContext) -> dict[str, int]:
        """用固定批次通过原写库与进度回调。"""
        ctx.set_phase("saving_mysql")
        ctx.set_write_progress(0, 2)
        rows = tdx._write_daily_rows([(code, target, 10, 11, 9, 10, 100, 1000, None, "tdx")])
        ctx.set_write_progress(rows, 2)
        series = AdjustedDailySeries(target, {target: DailyBar(target, 10, 11, 9, 10, 100, 1000, 10000)})
        proofs = report_evidence.save_proofs({code: series}, datetime.now(BEIJING))
        ctx.set_write_progress(rows + proofs, 2)
        return {"rows_inserted": rows, "proof_codes": proofs}

    task = next(t for t in TASKS if t["key"] == "tdx_import")
    monkeypatch.setitem(task, "collect_fn", collect)
    try:
        assert client.post("/api/local/tasks/tdx_import/trigger").get_json()["data"]["triggered"]
        [run_id] = captured_runs
        _wait_for_task_evidence(run_id)
        [history] = execute_query("SELECT status,result FROM task_run_history WHERE id=%s", (run_id,))
        [root] = execute_query(
            "SELECT trace_id,outcome,evidence_state FROM agent_trace_run WHERE task_run_id=%s", (run_id,),
        )
        events = storage.event_page(observe.default_principal(), root["trace_id"], limit=50, after_seq=0)
        assert len(execute_query("SELECT id FROM trade_stock_daily WHERE stock_code=%s", (code,))) == 1
        proofs = execute_query("SELECT stock_code FROM report_price_evidence WHERE stock_code=%s", (code,))
        positions = [event["data"]["processed"] for event in events if event["event_type"] == "task.mysql.progress"]
        if break_receipt:
            assert history["status"] == "failed" and root["outcome"] == "partial" and root["evidence_state"] == "failed"
            [attempted_event] = rolled_back
            assert not execute_query("SELECT event_id FROM agent_trace_event WHERE event_id=%s", (attempted_event,))
            [effect] = json.loads(history["result"])["business_effects"]
            assert effect["effect_status"] == "committed" and effect["row_count"] == 1
            assert positions == [0] and proofs == []
        else:
            assert not rolled_back
            assert history["status"] == "completed" and root["outcome"] == "completed"
            assert positions == [0, 1, 2] and len(proofs) == 1
            assert [event["data"]["submitted_rows"] for event in events
                    if (event["data"] or {}).get("effect_status") == "committed"] == [1, 1]
    finally:
        execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s", (code,))
        execute_write("DELETE FROM trade_stock_daily WHERE stock_code=%s", (code,))


# ── 执行历史持久化 ─────────────────────────────────

class TestHistory:
    @staticmethod
    def _clean_history():
        from client.services.task_history_storage import ensure_table
        from qmt_collect.db_config import get_connection
        ensure_table()
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM task_run_history")
            conn.commit()
            cur.close()
        finally:
            conn.close()

    def test_trigger_records_history(self, client):
        """触发任务后，task_run_history 记录 running→completed + 开始/结束时间 + 结果"""
        from client.services.task_history_storage import query_history
        self._clean_history()

        def _ok(ctx=None):
            return {"collected": 5, "skipped": 10}

        orig = _replace_collect_fn("report", _ok)
        try:
            resp = client.post("/api/local/tasks/report/trigger")
            assert resp.get_json()["data"]["triggered"] is True
            _wait(lambda: not task_registry._STATE["report"]["running"])
            rows = query_history(limit=10)
            assert len(rows) == 1
            r = rows[0]
            assert r["task_key"] == "report"
            assert r["status"] == "completed"
            assert r["started_at"] and r["finished_at"]
            assert r["result"] == {"collected": 5, "skipped": 10}
        finally:
            _replace_collect_fn("report", orig)
            self._clean_history()

    def test_cancelled_and_failed_status(self, client):
        """中断 → cancelled；异常 → failed，历史记录正确标记"""
        from client.services.task_history_storage import query_history

        # 中断
        self._clean_history()
        gate = threading.Event()
        release = threading.Event()

        def _blocking(ctx=None):
            gate.set()
            release.wait(5)
            return {"ok": True}

        orig = _replace_collect_fn("news", _blocking)
        try:
            client.post("/api/local/tasks/news/trigger")
            assert gate.wait(2)
            client.post("/api/local/tasks/news/stop")
            release.set()
            _wait(lambda: not task_registry._STATE["news"]["running"])
            rows = query_history(task_key="news", limit=10)
            assert rows[0]["status"] == "cancelled"
        finally:
            release.set()
            _replace_collect_fn("news", orig)
            self._clean_history()

        # 异常
        def _boom(ctx=None):
            raise RuntimeError("boom")

        orig = _replace_collect_fn("report", _boom)
        try:
            client.post("/api/local/tasks/report/trigger")
            _wait(lambda: not task_registry._STATE["report"]["running"])
            rows = query_history(task_key="report", limit=10)
            assert rows[0]["status"] == "failed"
            assert "boom" in (rows[0]["error"] or "")
        finally:
            _replace_collect_fn("report", orig)
            self._clean_history()
