"""通达信只读文件检测的后台任务生命周期契约。"""
from collections.abc import Iterator
from datetime import date
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from flask import Flask
from flask.testing import FlaskClient

from client.app.task_api import task_bp
from client.services import data_center, task_history_storage, task_registry, tdx_import_service, trading_calendar
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

pytestmark = pytest.mark.unit
KEY = "tdx_file_check"
TARGET = "2000-09-04"


def wait_finished() -> None:
    """等待检测线程释放运行位，超时直接使测试失败。"""
    deadline = monotonic() + 3
    while task_registry._STATE[KEY]["running"] and monotonic() < deadline:
        sleep(0.01)
    assert not task_registry._STATE[KEY]["running"]


@pytest.fixture
def check_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[FlaskClient]:
    """隔离任务状态和历史存储，仅允许明确核验过的两个交易日。"""
    assert task_registry.get_task(KEY) is not None
    monkeypatch.setitem(task_registry._STATE, KEY, {
        "running": False, "last_started_at": None, "last_run_at": None,
        "last_result": None, "last_error": None, "cancel_requested": False,
        "cancelled": False, "log": [], "_ctx": None,
    })
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (date(2000, 9, 1), date(2000, 9, 4)))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    monkeypatch.setattr(tdx_import_service, "load_tdx_config", lambda: tdx_import_service.TdxImportConfig())
    monkeypatch.setattr(task_history_storage, "start_run", Mock(return_value=71))
    monkeypatch.setattr(task_history_storage, "finish_run", Mock())
    app = Flask(__name__)
    app.register_blueprint(task_bp, url_prefix="/api/local")
    yield app.test_client()
    task_registry.stop_task(KEY)
    wait_finished()


def task_from(client: FlaskClient) -> dict[str, Any]:
    """通过新的状态请求读取后台检测，不依赖启动请求的连接。"""
    tasks = client.get("/api/local/tasks").get_json()["data"]["tasks"]
    return next(task for task in tasks if task["key"] == KEY)


def test_check_survives_start_request_and_retains_date_progress_and_result(
    check_api: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动连接结束后仍可查询原日期和进度，完成后保留真实结果。"""
    entered, release = Event(), Event()
    result = {"date": TARGET, "status": "ready", "valid_count": 100, "reference_count": 100,
              "latest_date": TARGET, "checked_at": "2000-09-04T18:00:00+08:00"}

    def read(day: date, *, cancel: Event, file_progress_cb: Any) -> dict[str, Any]:
        assert day.isoformat() == TARGET
        file_progress_cb(20, 100)
        entered.set()
        assert release.wait(3)
        assert not cancel.is_set()
        file_progress_cb(100, 100)
        return result

    monkeypatch.setattr(data_center, "read_kline_files", read)
    response = check_api.post(f"/api/local/tasks/{KEY}/trigger", json={"target_date": TARGET})
    response.close()
    try:
        assert entered.wait(1)
        running = task_from(check_api)
        repeated = check_api.post(f"/api/local/tasks/{KEY}/trigger", json={"target_date": "2000-09-01"})
        assert running["running"] and running["target_date"] == TARGET
        assert running["file_progress"] == {"processed": 20, "total": 100}
        assert repeated.get_json()["data"] == {"triggered": False, "reason": "running"}
    finally:
        release.set()
        wait_finished()

    completed = task_from(check_api)
    assert not completed["running"] and not completed["cancelled"]
    assert completed["target_date"] == TARGET
    assert completed["file_progress"] == {"processed": 100, "total": 100}
    assert completed["last_result"] == result and completed["last_error"] is None
    assert task_history_storage.start_run.call_args.kwargs["metadata"]["target_date"] == TARGET
    task_history_storage.finish_run.assert_called_once_with(
        71, "completed", result={"target_date": TARGET, "trigger": "manual", **result}, error=None,
    )


def test_manual_stop_cancels_scan_without_marking_it_failed(
    check_api: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """手动停止使扫描协作退出，保留已处理数并记录中断终态。"""
    entered = Event()

    def read(day: date, *, cancel: Event, file_progress_cb: Any) -> dict[str, Any]:
        file_progress_cb(20, 100)
        entered.set()
        assert cancel.wait(3)
        raise InterruptedError("已停止核验通达信日线文件")

    monkeypatch.setattr(data_center, "read_kline_files", read)
    check_api.post(f"/api/local/tasks/{KEY}/trigger", json={"target_date": TARGET})
    assert entered.wait(1)

    stopped = check_api.post(f"/api/local/tasks/{KEY}/stop").get_json()["data"]
    wait_finished()

    task = task_from(check_api)
    assert stopped == {"stopped": True, "key": KEY}
    assert task["cancelled"] and not task["running"] and task["last_error"] is None
    assert task["target_date"] == TARGET and task["file_progress"] == {"processed": 20, "total": 100}
    assert task_history_storage.finish_run.call_args.args[1] == "cancelled"
    assert check_api.post(f"/api/local/tasks/{KEY}/stop").get_json()["data"]["reason"] == "not_running"


def test_failure_keeps_target_and_does_not_reuse_previous_result(
    check_api: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扫描异常向用户暴露，上一轮成功不能冒充本轮结果。"""
    task_registry._STATE[KEY]["last_result"] = {"date": "2000-09-01", "status": "ready"}

    def read(day: date, **kwargs: Any) -> dict[str, Any]:
        raise OSError("通达信目录无法读取")

    monkeypatch.setattr(data_center, "read_kline_files", read)
    check_api.post(f"/api/local/tasks/{KEY}/trigger", json={"target_date": TARGET})
    wait_finished()

    task = task_from(check_api)
    assert task["target_date"] == TARGET and task["last_error"] == "通达信目录无法读取"
    assert task["last_result"] is None
    assert task_history_storage.finish_run.call_args.args[1] == "failed"


@pytest.mark.parametrize("body", [
    {}, {"target_date": None}, {"target_date": "20000904"}, {"target_date": "2000-09-03"},
    {"target_date": "2100-01-01"}, {"target_date": TARGET, "mode": "minute"},
])
def test_check_rejects_invalid_targets_before_starting(
    check_api: FlaskClient, body: dict[str, Any],
) -> None:
    """无效、休市和未来日期须在提交时明确拒绝。"""
    response = check_api.post(f"/api/local/tasks/{KEY}/trigger", json=body)
    assert response.status_code == 400
    assert not task_from(check_api)["running"]
    task_history_storage.start_run.assert_not_called()


def test_check_is_manual_and_excluded_from_data_inventory(check_api: FlaskClient) -> None:
    """只读检测不参与自动采集调度及库内覆盖统计。"""
    from client.services.data_inventory import NON_COLLECTOR_TASKS, TASK_DATA_META

    assert task_registry.trigger_task(KEY) == {"triggered": False, "reason": "maintenance_only"}
    assert KEY in NON_COLLECTOR_TASKS and KEY not in TASK_DATA_META
    task_history_storage.start_run.assert_not_called()
