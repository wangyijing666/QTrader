"""TDX 导入任务、参数透传与健康状态测试（spec 103 Phase 3）。"""
from __future__ import annotations

import struct
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from flask import Flask

from client.app import task_api
from client.services import tdx_import_service as svc
from client.services import task_registry
from client.services import task_history_storage, trading_calendar


def test_run_inventory_does_not_write_database(monkeypatch, tmp_path: Path) -> None:
    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path=str(tmp_path)))
    monkeypatch.setattr(svc, "scan_tdx_files", lambda *a, **k: {
        "daily": {"file_count": 2, "latest_date": "2026-10-23"},
        "minute": {"file_count": 1, "latest_date": "2026-10-23"},
        "errors": [],
    })
    monkeypatch.setattr(svc, "ensure_tdx_schema", lambda **k: (_ for _ in ()).throw(
        AssertionError("inventory 不应执行 DDL")
    ))

    result = service.run({"mode": "inventory"})

    assert result["mode"] == "inventory"
    assert result["daily_files"] == 2


def test_run_all_combines_daily_and_minute() -> None:
    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path="unused"))
    service.import_daily = lambda **kw: {"mode": "daily", "rows_inserted": 2}  # type: ignore[method-assign]
    service.import_minute = lambda **kw: {"mode": "minute", "rows_inserted": 5}  # type: ignore[method-assign]

    result = service.run({"mode": "all", "inventory": {"daily": {}, "minute": {}}})

    assert result["mode"] == "all"
    assert result["daily"]["rows_inserted"] == 2
    assert result["minute"]["rows_inserted"] == 5


def test_tdx_task_registered() -> None:
    task = task_registry.get_task("tdx_import")
    assert task is not None
    assert task["schedule"] == "交易日 17:00"


@pytest.mark.parametrize(("ready", "failed", "expected"), [
    (False, 0, False), (True, 2, False), (True, 0, True),
])
def test_daily_finished_status_controls_minute_dispatch(
    monkeypatch: pytest.MonkeyPatch, ready: bool, failed: int, expected: bool,
) -> None:
    """后台实际完成且覆盖达标才把同一个交易日交给分钟任务。"""
    timestamp = datetime(2026, 11, 16, 17)
    finished = threading.Event()
    calls: list[date] = []

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return timestamp

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, (timestamp.date(),))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: verified))
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(enabled=True))
    monkeypatch.setattr(svc, "is_tdx_running", lambda _path: False)
    monkeypatch.setattr(task_history_storage, "start_run", lambda *args, **kwargs: 123)
    monkeypatch.setattr(task_registry, "_finish_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(task_registry, "_maybe_start_tdx_minute", lambda day, _ctx: calls.append(day))
    task = next(item for item in task_registry.TASKS if item["key"] == "tdx_import")
    result = {"coverage": {"complete": ready, "today_stocks": 10 if ready else 0}, "failed": failed}
    monkeypatch.setitem(task, "collect_fn", lambda _ctx: result)
    state = task_registry._STATE["tdx_import"]
    public_before = dict(state)
    original = task_registry.TaskContext.snapshot

    def snapshot(ctx: task_registry.TaskContext) -> list[dict[str, str]]:
        value = original(ctx)
        finished.set()
        return value

    monkeypatch.setattr(task_registry.TaskContext, "snapshot", snapshot)
    try:
        assert task_registry.trigger_task("tdx_import")["triggered"]
        assert finished.wait(timeout=3)
        assert calls == ([timestamp.date()] if expected else [])
    finally:
        with task_registry._LOCK:
            state.update(public_before)


def test_minute_dispatch_registers_one_run_per_day(monkeypatch: pytest.MonkeyPatch) -> None:
    target = date(2026, 11, 16)
    manual = {"status": "failed", "result": {"target_date": target.isoformat(), "trigger": "minute_backfill"}}
    history: list[dict] = [manual]
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(post_close_minute=True))
    monkeypatch.setattr(task_history_storage, "query_history", lambda **_options: list(history))

    def trigger(key: str, *, linked_date: date) -> dict[str, bool]:
        assert key == "tdx_minute"
        history.append({"result": {"target_date": linked_date.isoformat()}})
        return {"triggered": True}

    monkeypatch.setattr(task_registry, "trigger_task", trigger)
    ctx = task_registry.TaskContext(scheduled_date=target)
    task_registry._maybe_start_tdx_minute(target, ctx)
    task_registry._maybe_start_tdx_minute(target, ctx)
    assert history == [manual, {"result": {"target_date": "2026-11-16"}}]


@pytest.mark.parametrize("auto_download", [False, True])
def test_post_close_minute_downloads_only_missing_stable_files(
    monkeypatch: pytest.MonkeyPatch, auto_download: bool,
) -> None:
    """已有写盘等待，客户端忙重试，下载完成后按真实入库结果结算。"""
    timestamp = datetime(2026, 11, 16, 17)
    missing = "002384.SZ"
    saved = "000063.SZ"
    ctx = task_registry.TaskContext(scheduled_date=timestamp.date())
    monkeypatch.setattr(ctx.cancel, "wait", lambda _seconds: False)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return timestamp

    class Busy(RuntimeError):
        pass

    calls: list[tuple[date, list[str], tuple[str, ...]]] = []

    def download(_path: str, target: date, codes: list[str], *, periods: tuple[str, ...],
                 cancel: threading.Event, progress: object) -> None:
        assert cancel is ctx.cancel
        calls.append((target, codes, periods))
        if len(calls) == 1:
            raise Busy("通达信正在下载")

    pending_done = iter((False, False, True))

    def scan(target: date, codes: list[str], *, cancel: threading.Event) -> dict[str, object]:
        assert target == timestamp.date() and cancel is ctx.cancel
        if codes == [saved, missing]:
            return {
                "saved_codes": [saved], "no_trades": [],
                "pending": {missing: "5m 文件正在写入"}, "waiting_for_write": True,
                "rows_1m": 240, "rows_5m": 48, "download_periods": {missing: ("5m",)},
                "already_complete": [], "blocked": {},
            }
        assert codes == [missing]
        complete = next(pending_done)
        return {
            "saved_codes": [missing] if complete else [], "no_trades": [],
            "pending": {} if complete else {missing: "5m 文件未生成"}, "waiting_for_write": False,
            "rows_1m": 0, "rows_5m": 48 if complete else 0,
            "download_periods": {} if complete else {missing: ("5m",)},
            "already_complete": [], "blocked": {},
        }

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    monkeypatch.setitem(sys.modules, "client.services.tdx_minute_download",
                        SimpleNamespace(download_minute_files=download, TdxDownloadBusy=Busy))
    service = SimpleNamespace(config=svc.TdxImportConfig(post_close_minute_download=auto_download),
                              post_close_watchlist=lambda: [saved, missing],
                              import_post_close_minutes=scan)
    monkeypatch.setattr(svc, "TdxImportService", lambda: service)

    result = task_registry._fn_tdx_minute(ctx)

    assert calls == ([(timestamp.date(), [missing], ("5m",))] * 2 if auto_download else [])
    assert bool(result.get("download_completed")) is auto_download
    assert result["saved_codes"] == [saved, missing]
    assert result["rows_1m"] == 240
    assert result["rows_5m"] == 96


@pytest.mark.parametrize("requests_scan_again", [False, True])
def test_tdx_startup_retries_login_once_after_closing_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, requests_scan_again: bool,
) -> None:
    pytest.importorskip("win32gui")
    from client.services import tdx_minute_download as native

    login, scan, button, main = 10, 20, 30, 40
    events: list[tuple[int, int]] = []
    clicks = 0
    scan_visible = False

    def find(_exe: Path, _class: str, title: str | None = None) -> int:
        if title == native._SCAN_TITLE:
            return scan if scan_visible else 0
        return login if title == native._MAIN_TITLE else 0

    def post(window: int, message: int, _wparam: int, _lparam: int) -> None:
        nonlocal clicks, scan_visible
        events.append((window, message))
        if window == scan:
            scan_visible = False
        else:
            clicks += 1
            scan_visible = clicks == 1 or requests_scan_again

    monkeypatch.setattr(native, "_app_window", find)
    monkeypatch.setattr(native, "_main_window", lambda _: main if clicks == 2 and not requests_scan_again else 0)
    monkeypatch.setattr(native.win32gui, "IsWindowVisible", lambda window: window != scan or scan_visible)
    monkeypatch.setattr(native.win32gui, "IsWindowEnabled", lambda _: True)
    monkeypatch.setattr(native.win32gui, "GetDlgItem", lambda *_: button)
    monkeypatch.setattr(native.win32gui, "GetClassName", lambda _: "Button")
    monkeypatch.setattr(native.win32gui, "GetWindowText", lambda _: "登录")
    monkeypatch.setattr(native.win32gui, "PostMessage", post)
    monkeypatch.setattr(native.win32process, "GetWindowThreadProcessId", lambda _: (1, 2))

    if requests_scan_again:
        with pytest.raises(RuntimeError, match="再次要求扫码"):
            native._wait_for_market_window(tmp_path, None, threading.Event(), None)
    else:
        assert native._wait_for_market_window(tmp_path, None, threading.Event(), None) == main

    assert events == [(login, native.win32con.WM_COMMAND), (scan, native.win32con.WM_CLOSE),
                      (login, native.win32con.WM_COMMAND)]


def test_tdx_startup_reports_early_process_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("win32gui")
    from client.services import tdx_minute_download as native

    monkeypatch.setattr(native, "_main_window", lambda _: 0)
    launched = SimpleNamespace(poll=lambda: 7, returncode=7)

    with pytest.raises(RuntimeError, match="退出码 7"):
        native._wait_for_market_window(tmp_path, launched, threading.Event(), None)


def test_tdx_startup_times_out_without_market_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("win32gui")
    from client.services import tdx_minute_download as native

    timeline = iter((0.0, 36.0))
    monkeypatch.setattr(native, "time", SimpleNamespace(monotonic=lambda: next(timeline)))
    monkeypatch.setattr(native, "_main_window", lambda _: 0)
    monkeypatch.setattr(native, "_app_window", lambda *_: 0)
    launched = SimpleNamespace(poll=lambda: None)

    with pytest.raises(TimeoutError, match="启动或登录超时"):
        native._wait_for_market_window(tmp_path, launched, threading.Event(), None)


def test_tdx_startup_reports_inaccessible_client_directory(tmp_path: Path) -> None:
    pytest.importorskip("win32gui")
    from client.services.tdx_minute_download import download_minute_files

    with pytest.raises(FileNotFoundError, match="通达信程序不存在"):
        download_minute_files(str(tmp_path), date(2026, 11, 13), ["000063.SZ"])


@pytest.mark.parametrize("already_downloading", [False, True])
@pytest.mark.parametrize("multi_day", [False, True])
def test_tdx_daily_download_reads_range_and_all_markets(
    monkeypatch: pytest.MonkeyPatch, already_downloading: bool, multi_day: bool,
) -> None:
    """核对单日和区间下载的起止日，已有同范围下载时等待它完成。"""
    pytest.importorskip("win32gui")
    from client.services import tdx_minute_download as native

    target = date(2026, 11, 16)
    end = date(2026, 11, 20) if multi_day else target
    label = f"{target} 至 {end}" if multi_day else str(target)
    dates: dict[int, date] = {}
    checks = {1420: int(already_downloading), 1424: int(already_downloading)}
    starts: list[str] = []
    tab_calls: list[tuple[int, int, str]] = []
    reads = 0

    def read_label(control: int) -> str:
        nonlocal reads
        if control == 1224:
            reads += 1
            if already_downloading:
                return f"正在下载沪深京日线数据..[{target:%Y%m%d}-{end:%Y%m%d}] 15/90" if reads < 3 else "下载完毕"
            return ""
        return "取消下载" if already_downloading and reads < 3 else "开始下载"

    def get_control(_dialog: int, control: int, *args: str, **options: bool) -> int:
        if already_downloading and control in (1420, 1424):
            assert reads == 1
            assert options["require_visible"] is False
        return control

    def select_tab(tab: int, index: int, label: str, cancel: threading.Event) -> None:
        tab_calls.append((tab, index, label))

    def start(dialog: int, cancel: threading.Event, *, description: str, **options: object) -> None:
        starts.append(description)
        assert checks == {1420: 1, 1424: 1}
        assert dates == {1237: target, 1238: end}

    def send(control: int, message: int, wparam: int = 0, lparam: int = 0) -> int:
        if message == native.win32con.BM_GETCHECK:
            return checks[control]
        if message == native.win32con.BM_SETCHECK:
            checks[control] = wparam
        return 0

    memory = SimpleNamespace(select_tab=select_tab, select_date=dates.__setitem__, date_at=dates.__getitem__)
    monkeypatch.setattr(native, "_control", get_control)
    monkeypatch.setattr(native, "_dialogs", lambda dialog: [])
    monkeypatch.setattr(native.win32gui, "GetWindowText", read_label)
    monkeypatch.setattr(native.win32gui, "IsWindowEnabled", lambda control: True)
    monkeypatch.setattr(native.win32gui, "IsWindowVisible", lambda control: not already_downloading)
    monkeypatch.setattr(native, "_send", send)
    monkeypatch.setattr(native, "_click", lambda control: checks.__setitem__(control, 1))
    monkeypatch.setattr(native, "_start_download", start)

    if multi_day:
        native._download_daily(9, memory, target, threading.Event(), None, end_date=end)
    else:
        native._download_daily(9, memory, target, threading.Event(), None)

    assert starts == ([] if already_downloading else [f"{label} 沪深京日线"])
    assert tab_calls == ([] if already_downloading else [(32954, 0, "沪深京日线")])


def test_daily_download_sets_checks_and_notifies_dialog_without_active_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后台模拟点击无效时仍能按标准复选框协议启用日线及全市场范围。"""
    from client.services import tdx_minute_download as native

    target = date(2026, 11, 17)
    checks = {1424: 0, 1420: 0}
    enabled = {1424: True, 1420: False, 1: True}
    notifications: list[int] = []
    dates: dict[int, date] = {}
    started: list[str] = []
    labels = {1: "开始下载", 1224: "", 1424: "日线和实时行情数据", 1420: "下载所有沪深京品种的日线数据"}

    def send(control: int, message: int, wparam: int = 0, lparam: int = 0) -> int:
        if message == native.win32con.BM_GETCHECK:
            return checks[control]
        if message == native.win32con.BM_SETCHECK:
            assert enabled[control]
            checks[control] = wparam
            return 0
        assert control == 9 and message == native.win32con.WM_COMMAND
        control_id = wparam & 0xFFFF
        assert lparam == control_id and checks[control_id] == 1
        notifications.append(control_id)
        if control_id == 1424:
            enabled[1420] = True
        return 0

    def start(dialog: int, cancel: threading.Event, **options: object) -> None:
        assert checks == {1424: 1, 1420: 1}
        assert dates == {1237: target, 1238: target}
        started.append(str(options["description"]))

    memory = SimpleNamespace(select_tab=lambda *args: None, select_date=dates.__setitem__, date_at=dates.__getitem__)
    monkeypatch.setattr(native, "_control", lambda dialog, control_id, *args, **kwargs: control_id)
    monkeypatch.setattr(native, "_dialogs", lambda dialog: [])
    monkeypatch.setattr(native.win32gui, "GetWindowText", lambda control: labels[control])
    monkeypatch.setattr(native.win32gui, "IsWindowEnabled", lambda control: enabled[control])
    monkeypatch.setattr(native.win32gui, "IsWindowVisible", lambda control: True)
    monkeypatch.setattr(native, "_send", send)
    monkeypatch.setattr(native, "_click", lambda control: None)
    monkeypatch.setattr(native, "_start_download", start)

    native._download_daily(9, memory, target, threading.Event(), None)

    assert notifications == [1424, 1420]
    assert started == ["2026-11-17 沪深京日线"]


@pytest.mark.parametrize(("open_day", "reason"), [
    (True, "tdx_disabled"),
    (False, "not_trading_day"),
])
def test_scheduled_tdx_records_skip_without_creating_a_running_task(
    monkeypatch: pytest.MonkeyPatch, open_day: bool, reason: str,
) -> None:
    """休市不留任务记录；导入开关关闭时持久化跳过结果。"""
    now = datetime(2026, 11, 16, 17)
    days = (date(2026, 11, 13), date(2026, 11, 17))
    if open_day:
        days = (days[0], now.date(), days[1])
    calendar = trading_calendar.TradingCalendar()
    monkeypatch.setattr(calendar, "_verified", trading_calendar.VerifiedTradingDays("test", days))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: calendar)
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(enabled=False))
    skips: list[tuple[str, datetime, dict]] = []

    def no_history(*args: object) -> None:
        pytest.fail("跳过时不应产生运行中的任务历史")

    def record_skip(key: str, name: str, checked_at: datetime, result: dict) -> None:
        skips.append((key, checked_at, result))

    monkeypatch.setattr(task_history_storage, "start_run", no_history)
    monkeypatch.setattr(task_history_storage, "record_skipped_run", record_skip)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    assert task_registry.trigger_task("tdx_import") == {"triggered": False, "reason": reason}
    assert len(skips) == int(open_day)
    if skips:
        key, checked_at, result = skips[0]
        assert (key, checked_at) == ("tdx_import", now)
        assert result["target_date"] == "2026-11-16"
        assert result["reason_code"] == "tdx_disabled"
        assert "导入已停用" in result["reason"]


@pytest.mark.parametrize(("file_date", "volume", "download_writes_target", "expected"), [
    (20261113, 100, True, ["下载", "建表", "入库"]),
    (20261116, 0, False, ["下载"]),
    (20261116, 100, False, ["建表", "入库"]),
])
def test_scheduled_tdx_downloads_missing_daily_data_before_writing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, file_date: int, volume: int,
    download_writes_target: bool, expected: list[str],
) -> None:
    """定时任务复用文件核验和下载，确认目标日文件后仍按原口径增量写库。"""
    pytest.importorskip("win32gui")
    from client.services import tdx_minute_download as native

    target = date(2026, 11, 16)
    days = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, (date(2026, 11, 13), target))
    daily = tmp_path / "vipdoc" / "sh" / "lday"
    daily.mkdir(parents=True)
    file = daily / "sh600519.day"
    file.write_bytes(
        struct.pack("<IIIIIfII", file_date, 100, 110, 90, 105, 100.0, volume, 0)
    )
    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0))
    calls: list[str] = []

    def no_minute(path: Path) -> dict:
        pytest.fail("定时日K不应扫描分钟线")

    def download(path: str, selected: date, **_kwargs: object) -> None:
        assert path == str(tmp_path) and selected == target
        calls.append("下载")
        if download_writes_target:
            file.write_bytes(struct.pack("<IIIIIfII", 20261116, 100, 110, 90, 105, 100.0, 100, 0))

    def import_daily(**kwargs: object) -> dict:
        assert kwargs["start_date"] is None and kwargs["end_date"] == target
        calls.append("入库")
        return {"mode": "daily"}

    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    monkeypatch.setattr(native, "download_daily_files", download)
    monkeypatch.setattr(svc, "_scan_minute", no_minute)
    monkeypatch.setattr(svc, "ensure_tdx_schema", lambda: calls.append("建表"))
    monkeypatch.setattr(service, "import_daily", import_daily)
    result = service.run(scheduled_date=target)
    assert calls == expected
    assert result["target_date"] == target.isoformat()
    assert bool(result.get("postponed")) is ("入库" not in expected)


def test_task_api_passes_tdx_params(monkeypatch) -> None:
    app = Flask(__name__)
    app.register_blueprint(task_api.task_bp, url_prefix="/api/local")
    captured = {}

    monkeypatch.setattr(task_api, "get_task", lambda key: {"key": key})
    def _trigger(key: str, manual: bool, params=None):
        captured.update({"key": key, "manual": manual, "params": params})
        return {"triggered": True, "key": key}
    monkeypatch.setattr(task_api, "trigger_task", _trigger)

    response = app.test_client().post(
        "/api/local/tasks/tdx_import/trigger",
        json={
            "mode": "minute",
            "codes": ["600519.SH", "000001.SZ"],
            "start_date": "2026-10-01",
            "end_date": "2026-10-23",
            "force": True,
        },
    )

    assert response.status_code == 200
    assert captured["params"] == {
        "mode": "minute",
        "codes": ["600519.SH", "000001.SZ"],
        "start_date": "2026-10-01",
        "end_date": "2026-10-23",
        "force": True,
    }


@pytest.mark.parametrize(("body", "error"), [
    ({"gap_month": "2026-1"}, "YYYY-MM"),
    ({"gap_month": None}, "YYYY-MM"),
    ({"gap_month": "2026-12"}, "未来月份"),
    ({"gap_month": "2026-11", "target_date": "2026-11-03"}, "全市场日线"),
    ({"gap_month": "2026-11", "mode": "minute"}, "全市场日线"),
])
def test_daily_gap_import_rejects_invalid_scope_before_launch(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], error: str,
) -> None:
    """月份格式、日期范围和导入模式在创建后台任务之前校验。"""
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return cls(2026, 11, 6, 12)

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    monkeypatch.setattr(task_history_storage, "start_run", lambda *a, **kw: pytest.fail("非法参数创建了任务"))
    app = Flask(__name__)
    app.register_blueprint(task_api.task_bp, url_prefix="/api/local")

    response = app.test_client().post("/api/local/tasks/tdx_import/trigger", json=body)

    assert response.status_code == 400
    assert error in response.json["msg"]


def test_daily_gap_import_repairs_only_closed_incomplete_days_and_verifies_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已达标与盘中日期不写库，单日未就绪不丢失其它日期的处理结果。"""
    from client.services import data_center

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return cls(2026, 11, 6, 12, tzinfo=tz)

    sessions = tuple(date(2026, 10, day) for day in range(26, 31)) + tuple(
        date(2026, 11, day) for day in range(2, 7)
    )
    counts = {date(2026, 10, 30): 100, date(2026, 11, 2): 99, date(2026, 11, 3): 50}
    attempted: list[tuple[str, str | None]] = []

    def query(sql: str, params: tuple[date, date]) -> list[dict[str, Any]]:
        start, end = params
        return [{"trade_date": day, "n": count} for day, count in counts.items() if start <= day < end]

    def run_import(self: svc.TdxImportService, params: dict[str, Any], **options: Any) -> dict[str, Any]:
        target = params["target_date"]
        attempted.append((target, params.get("download_end")))
        if target == "2026-11-04":
            return {"postponed": True, "reason": "下载后仍缺少有效日线"}
        counts[date.fromisoformat(target)] = 98
        return {"rows_inserted": 98, "min_date": target, "max_date": target,
                "download_completed": target == "2026-11-05"}

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    monkeypatch.setattr(data_center, "_verified_days", lambda: trading_calendar.VerifiedTradingDays(
        trading_calendar.VERIFIED_SOURCE, sessions))
    monkeypatch.setattr(data_center, "execute_query", query)
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig())
    monkeypatch.setattr(svc.TdxImportService, "run", run_import)
    reconciled: list[date] = []
    def archive_day(ctx: task_registry.TaskContext, day: date) -> dict[str, str]:
        reconciled.append(day)
        return {"status": "archived"}
    monkeypatch.setattr(task_registry, "_archive_imported_day", archive_day)
    rotations: list[tuple[list[str], list[str]]] = []
    monkeypatch.setattr(task_registry, "_dispatch_sector_rotation",
                        lambda _ctx, dates, rechecks: rotations.append((dates, rechecks)))
    ctx = task_registry.TaskContext({"mode": "daily", "gap_month": "2026-11"})

    result = task_registry._fn_tdx_import(ctx)

    assert attempted == [
        ("2026-11-03", "2026-11-05"), ("2026-11-04", "2026-11-05"), ("2026-11-05", None),
    ]
    assert result["gap_month"] == "2026-11"
    assert (result["completed_days"], result["failed"], result["rows_inserted"]) == (2, 1, 196)
    assert result["day_results"]["2026-11-03"]["coverage"]["valid_count"] == 98
    assert result["day_results"]["2026-11-04"]["status"] == "postponed"
    assert result["day_results"]["2026-11-05"]["download_completed"] is True
    assert sorted(reconciled) == [date(2026, 11, d) for d in (2, 3, 5)]
    assert rotations == [(["2026-11-02", "2026-11-03", "2026-11-05"], ["2026-11-03", "2026-11-05"])]


@pytest.mark.parametrize(("target", "mode", "error"), [
    ("20261116", "daily", "YYYY-MM-DD"),
    ("2026-11-15", "daily", "不是交易日"),
    ("2026-11-17", "daily", "尚未收盘"),
    ("2026-11-18", "daily", "未来日期"),
    ("2026-11-16", "minute", "全市场日线"),
    ("2026-11-16", "daily", ""),
])
def test_manual_daily_trigger_validates_date_and_records_selected_day(
    monkeypatch: pytest.MonkeyPatch, target: str, mode: str, error: str,
) -> None:
    """从任务 API 触发选中日线；非法日期不进入执行历史。"""
    from client.services import report_market_data

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return cls(2026, 11, 17, 12)

    days = trading_calendar.VerifiedTradingDays(
        trading_calendar.VERIFIED_SOURCE, (date(2026, 11, 13), date(2026, 11, 16), date(2026, 11, 17)),
    )
    recorded: list[dict] = []
    results: list[tuple[str, dict]] = []
    published: list[tuple[str, str, dict[str, int] | None, dict[str, int] | None]] = []
    written = threading.Event()

    def start_run(key: str, name: str, *, metadata: dict) -> int:
        recorded.append(metadata)
        return 12

    def finish_run(run_id: int, status: str, *, result: dict, error: str | None = None) -> bool:
        assert run_id == 12 and error is None
        results.append((status, result))
        written.set()
        return True

    def run_import(self: svc.TdxImportService, params: dict, **options: Any) -> dict:
        assert params["target_date"] == target and options["scheduled_date"] is None
        options["phase_cb"]("importing_mysql")
        options["file_progress_cb"](50, 100)
        record_progress()
        options["phase_cb"]("saving_mysql")
        options["write_progress_cb"](40, 200)
        record_progress()
        return {"mode": "daily", "rows_inserted": 96}

    def record_progress() -> None:
        reply = app.test_client().get("/api/local/tasks")
        current = next(item for item in reply.json["data"]["tasks"] if item["key"] == "tdx_import")
        published.append((current["phase"], current["target_date"], current["file_progress"], current["write_progress"]))

    def coverage(*args: Any) -> SimpleNamespace:
        record_progress()
        return SimpleNamespace(count=96, baseline=100, ratio=0.96, ready=True)

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig())
    monkeypatch.setattr(svc.TdxImportService, "run", run_import)
    monkeypatch.setattr(report_market_data, "report_coverage", coverage)
    reconciled: list[date] = []
    def archive_day(ctx: task_registry.TaskContext, day: date) -> dict[str, str]:
        reconciled.append(day)
        return {"status": "archived"}
    monkeypatch.setattr(task_registry, "_archive_imported_day", archive_day)
    monkeypatch.setattr(task_registry, "_maybe_trigger_plan_review", lambda *a, **kw: pytest.fail("手动导入触发了定时复盘任务"))
    monkeypatch.setattr(task_registry, "_maybe_start_tdx_minute", lambda *a: pytest.fail("手动导入触发了分钟任务"))
    rotations: list[tuple[list[str], list[str]]] = []
    monkeypatch.setattr(task_registry, "_dispatch_sector_rotation",
                        lambda _ctx, dates, rechecks: rotations.append((dates, rechecks)))
    monkeypatch.setattr(task_history_storage, "start_run", start_run)
    monkeypatch.setattr(task_registry, "_finish_run", finish_run)
    monkeypatch.setitem(task_registry._STATE, "tdx_import", dict(task_registry._STATE["tdx_import"]))
    app = Flask(__name__)
    app.register_blueprint(task_api.task_bp, url_prefix="/api/local")

    response = app.test_client().post("/api/local/tasks/tdx_import/trigger", json={"target_date": target, "mode": mode})

    if error:
        assert response.status_code == 400 and error in response.json["msg"]
        assert not recorded and not reconciled
        assert not rotations
    else:
        assert response.status_code == 200 and response.json["data"]["triggered"]
        assert written.wait(3)
        assert recorded == [{"mode": "daily", "trigger": "manual", "target_date": target}]
        status, result = results[0]
        assert status == "completed" and result["target_date"] == target
        assert reconciled == [date.fromisoformat(target)] and result["review_archive"] == {"status": "archived"}
        assert rotations == [([target], [target])]
        assert result["coverage"]["today_stocks"] == 96
        assert published == [
            ("importing_mysql", target, {"processed": 50, "total": 100}, None),
            ("saving_mysql", target, None, {"processed": 40, "total": 200}),
            ("verifying_mysql", target, None, None),
        ]


@pytest.mark.parametrize(("local", "downloaded", "will_download", "will_write"), [
    (0, True, True, True),
    (0, False, True, False),
    (1, True, True, True),
    (2, False, False, True),
])
@pytest.mark.parametrize("later_files", ["absent", "ready", "partial"])
def test_manual_daily_downloads_and_rescans_when_target_files_are_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, local: int, downloaded: bool,
    will_download: bool, will_write: bool, later_files: str,
) -> None:
    """本机覆盖不足才下载，合并区间以各日有效文件覆盖为准。"""
    pytest.importorskip("win32gui")
    from client.services import tdx_minute_download as native

    reference, target = date(2026, 11, 13), date(2026, 11, 16)
    end = date(2026, 11, 20)
    sessions = (reference, target) + tuple(date(2026, 11, day) for day in range(17, 21))
    days = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, sessions)
    folder = tmp_path / "vipdoc" / "sh" / "lday"
    folder.mkdir(parents=True)

    def write_files(available: int) -> None:
        for index, code in enumerate(("sh600519", "sh600000")):
            stamps = (20261113, 20261116) if index < available else (20261113,)
            if later_files == "ready" or (later_files == "partial" and index == 0):
                stamps += (20261117,)
            (folder / f"{code}.day").write_bytes(b"".join(
                struct.pack("<IIIIIfII", stamp, 100, 110, 90, 105, 100.0, 100, 0) for stamp in stamps
            ))

    write_files(local)
    events: list[str] = []
    phases: list[str] = []

    def download(tdx_path: str, selected: date, **options: object) -> None:
        assert selected == target and tdx_path == str(tmp_path)
        assert options.get("end_date", target) == (target if later_files == "ready" else end)
        events.append("下载")
        if downloaded:
            write_files(2)

    def write_daily(**options: Any) -> dict[str, int]:
        assert options["start_date"] == options["end_date"] == target
        assert options["inventory"]["daily"]["target_files"] == 2
        events.append("入库")
        return {"rows_inserted": 2}

    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    monkeypatch.setattr(native, "download_daily_files", download)
    monkeypatch.setattr(svc, "ensure_tdx_schema", lambda: events.append("建表"))
    monkeypatch.setattr(service, "import_daily", write_daily)
    monkeypatch.setattr(svc, "_scan_minute", lambda path: pytest.fail("选日导入扫描了分钟线"))

    result = service.run({"target_date": target.isoformat(), "download_end": end.isoformat()}, phase_cb=phases.append)

    assert events == (["下载"] if will_download else []) + (["建表", "入库"] if will_write else [])
    assert result["target_date"] == target.isoformat()
    assert result.get("download_completed", False) is will_download
    assert result.get("postponed", False) is not will_write
    assert phases == (["checking_files"] + (["downloading", "verifying_files"] if will_download else [])
                      + (["importing_mysql"] if will_write else []))


@pytest.mark.parametrize(("params", "ready", "error"), [
    ({"start_date": "2026-11-12"}, True, None),
    ({}, True, "请选择要补齐的交易日"),
    ({"start_date": "20261112"}, True, "YYYY-MM-DD"),
    ({"start_date": "2026-11-15"}, True, "无交易日"),
    ({"start_date": "2026-11-16"}, True, "未来日期"),
    ({"start_date": "2026-11-12", "end_date": "2026-11-13"}, True, "只接受一个交易日"),
    ({"start_date": "2026-11-12"}, False, "日线覆盖未达标"),
])
def test_manual_minute_api_validates_date_and_runs_same_task(
    monkeypatch: pytest.MonkeyPatch, params: dict[str, str], ready: bool, error: str | None,
) -> None:
    """只为合法的收盘交易日登记手动分钟任务，并保留历史上的触发来源。"""
    from client.services import report_market_data

    target = date(2026, 11, 12)
    now = datetime(2026, 11, 15, 18, tzinfo=task_registry.BEIJING)
    days = trading_calendar.VerifiedTradingDays("测试", (target, date(2026, 11, 13), date(2026, 11, 16)))
    recorded: list[dict] = []
    finished = threading.Event()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    def start_run(key: str, name: str, *, metadata: dict) -> int:
        assert key == "tdx_minute"
        recorded.append(metadata)
        return 1

    def collect(ctx: task_registry.TaskContext) -> dict:
        assert ctx.scheduled_date == target
        assert ctx.params == {"minute_backfill": True}
        return {"rows_1m": 0, "rows_5m": 0}

    def finish_run(run_id: int, status: str, **kwargs: object) -> None:
        assert status == "completed"
        finished.set()

    monkeypatch.setattr(task_registry, "datetime", FixedDateTime)
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    monkeypatch.setattr(report_market_data, "report_coverage", lambda day, cal: SimpleNamespace(ready=ready))
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(enabled=True))
    monkeypatch.setattr(task_history_storage, "start_run", start_run)
    monkeypatch.setattr(task_registry, "_finish_run", finish_run)
    task = next(item for item in task_registry.TASKS if item["key"] == "tdx_minute")
    monkeypatch.setitem(task, "collect_fn", collect)
    monkeypatch.setitem(task_registry._STATE, "tdx_minute", dict(task_registry._STATE["tdx_minute"]))

    app = Flask(__name__)
    app.register_blueprint(task_api.task_bp, url_prefix="/api/local")
    response = app.test_client().post("/api/local/tasks/tdx_minute/trigger", json=params)

    if error:
        assert response.status_code == 400
        assert error in response.json["msg"]
        assert not recorded
    else:
        assert response.status_code == 200 and response.json["data"]["triggered"]
        assert finished.wait(3)
        assert recorded == [{"target_date": "2026-11-12", "trigger": "minute_backfill"}]


def test_health_status_reports_dates_and_sources(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "new_tdx"
    cache = root / "T0002" / "hq_cache"
    cache.mkdir(parents=True)
    (cache / "base.dbf").write_bytes(b"x")
    (cache / "infoharbor_ex.code").write_bytes(b"x")
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(tdx_path=str(root)))

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        if "trade_stock_daily" in sql:
            return [{"latest": date(2026, 10, 23)}]
        if "trade_stock_minute" in sql:
            return [{"latest": date(2026, 10, 23)}]
        if "task_run_history" in sql:
            return [{"status": "completed", "finished_at": "2026-10-24 20:00:00"}]
        return []

    health = svc.get_tdx_health_status(query_fn=_query)

    assert health["enabled"] is True
    assert health["daily_latest_date"] == "2026-10-23"
    assert health["minute_latest_date"] == "2026-10-23"
    assert health["hq_cache_available"] is True
    assert health["name_cache_available"] is True
    assert health["last_import_status"] == "completed"



@pytest.mark.parametrize("status, reason, already_checked, should_run", [
    ("skipped", "tdx_not_running", False, True),
    ("postponed", "", False, True),
    ("skipped", "tdx_disabled", False, False),
    ("completed", "", False, False),
    ("postponed", "", True, False),
])
def test_scheduled_daily_recovery_checks_only_deferred_today(
    monkeypatch: pytest.MonkeyPatch, status: str, reason: str, already_checked: bool, should_run: bool,
) -> None:
    """同日的延迟补检复用定时导入，成功或已补检的日期不重复派发。"""
    from datetime import datetime
    from client.services import task_history_storage, task_registry
    from client.services.report_dates import BEIJING

    now = datetime(2026, 12, 4, 19, 15, tzinfo=BEIJING)
    recorded = {"target_date": now.date().isoformat(), "trigger": "scheduled", "reason_code": reason,
                "readiness_retry": already_checked}
    history = [{"status": status, "result": recorded}]
    monkeypatch.setattr(task_history_storage, "query_history", lambda *_args: history)
    calls: list[tuple[str, bool]] = []

    def trigger(key: str, *, readiness_retry: bool) -> dict:
        calls.append((key, readiness_retry))
        return {"triggered": True}

    monkeypatch.setattr(task_registry, "trigger_task", trigger)
    task_registry.recheck_scheduled_tdx_import(now)
    assert calls == ([("tdx_import", True)] if should_run else [])
    recorded["target_date"] = "2026-12-03"
    calls.clear()
    task_registry.recheck_scheduled_tdx_import(now)
    assert not calls
