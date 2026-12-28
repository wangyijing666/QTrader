"""通达信日线核验结果仅在原始文件未变化时复用。"""
import struct
from datetime import date
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import tdx_import_service as svc, trading_calendar

pytestmark = pytest.mark.unit
TARGET = date(2000, 9, 4)


@pytest.fixture
def daily_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[svc.TdxImportConfig, Path]:
    """用实际日线文件和已核验日历隔离检查范围。"""
    days = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, (date(2000, 9, 1), TARGET))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    path = tmp_path / "vipdoc" / "sh" / "lday" / "sh600001.day"
    path.parent.mkdir(parents=True)
    path.write_bytes(struct.pack("<IIIIIfII", 20000901, 1000, 1100, 900, 1050, 10000.0, 100000, 0))
    return svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0), path


def test_import_reuses_completed_check_when_all_file_signatures_match(
    daily_files: tuple[svc.TdxImportConfig, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立检测后的缺数结果也能复用，避免导入前重新读取全部记录。"""
    config, _ = daily_files
    first = svc.check_tdx_daily_files(config, TARGET)
    first["errors"].append("调用方的临时备注")
    counts: list[tuple[int, int]] = []
    monkeypatch.setattr(svc, "scan_tdx_files", lambda *args, **kwargs: pytest.fail("未变化的文件被重新扫描"))

    reused = svc.check_tdx_daily_files(config, TARGET, reuse=True,
                                       file_progress_cb=lambda processed, total: counts.append((processed, total)))

    assert first["file_status"] == reused["file_status"] == "missing"
    assert reused["reused"] is True and reused["target_files"] == 0
    assert reused["errors"] == []
    assert counts == [(1, 1)]


@pytest.mark.parametrize("change", ["append", "add", "remove", "modify"])
def test_changed_files_require_a_fresh_record_scan(
    daily_files: tuple[svc.TdxImportConfig, Path], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """新增、删除、修改及追加日线文件均不得复用旧核验结果。"""
    config, path = daily_files
    svc.check_tdx_daily_files(config, TARGET)
    record = struct.pack("<IIIIIfII", 20000904, 1000, 1100, 900, 1050, 10000.0, 100000, 0)
    if change == "append":
        path.write_bytes(path.read_bytes() + record)
    elif change == "add":
        path.with_name("sh600002.day").write_bytes(record)
    elif change == "remove":
        path.unlink()
    else:
        path.write_bytes(record)
    calls: list[date] = []
    original = svc.scan_tdx_files

    def scan(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["target_date"])
        return original(*args, **kwargs)

    monkeypatch.setattr(svc, "scan_tdx_files", scan)
    result = svc.check_tdx_daily_files(config, TARGET, reuse=True)

    assert calls == [TARGET] and not result.get("reused")
    assert result["target_files"] == int(change != "remove")


def test_explicit_check_always_scans_and_other_dates_are_not_reused(
    daily_files: tuple[svc.TdxImportConfig, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用户主动检测须重新核验；缓存只对应同一目标和参照日。"""
    config, _ = daily_files
    svc.check_tdx_daily_files(config, TARGET)
    calls: list[date] = []
    original = svc.scan_tdx_files

    def scan(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["target_date"])
        return original(*args, **kwargs)

    monkeypatch.setattr(svc, "scan_tdx_files", scan)
    svc.check_tdx_daily_files(config, TARGET)
    svc.check_tdx_daily_files(config, date(2000, 9, 1), reuse=True)
    assert calls == [TARGET, date(2000, 9, 1)]


def test_cancelled_check_cannot_return_a_cached_success(
    daily_files: tuple[svc.TdxImportConfig, Path],
) -> None:
    """收到停止请求后，即使缓存仍有效也须立即中断。"""
    config, _ = daily_files
    svc.check_tdx_daily_files(config, TARGET)
    cancel = Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        svc.check_tdx_daily_files(config, TARGET, reuse=True, cancel=cancel)


def test_writing_or_changed_during_scan_results_are_not_reused(
    daily_files: tuple[svc.TdxImportConfig, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写盘中与扫描期间变化的结果不能作为后续导入的核验依据。"""
    config, path = daily_files
    original = svc.scan_tdx_files
    calls: list[date] = []

    def scan(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["target_date"])
        result = original(*args, **kwargs)
        if len(calls) == 1:
            result["daily"]["download_in_progress"] = True
        elif len(calls) == 2:
            path.write_bytes(path.read_bytes() + path.read_bytes())
        return result

    monkeypatch.setattr(svc, "scan_tdx_files", scan)
    svc.check_tdx_daily_files(config, TARGET)
    svc.check_tdx_daily_files(config, TARGET, reuse=True)
    third = svc.check_tdx_daily_files(config, TARGET, reuse=True)
    assert calls == [TARGET, TARGET, TARGET] and not third.get("reused")


def test_selected_day_import_consumes_the_completed_check(
    daily_files: tuple[svc.TdxImportConfig, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式导入编排确实复用核验，并仍然进入原有写库接口。"""
    from unittest.mock import Mock

    config, path = daily_files
    path.write_bytes(path.read_bytes() + struct.pack("<IIIIIfII", 20000904, 1000, 1100, 900, 1050, 10000.0, 100000, 0))
    svc.check_tdx_daily_files(config, TARGET)
    monkeypatch.setattr(svc, "scan_tdx_files", lambda *args, **kwargs: pytest.fail("导入重复扫描了未变化的文件"))
    monkeypatch.setattr(svc, "ensure_tdx_schema", lambda: None)
    service = svc.TdxImportService(config)
    importer = Mock(return_value={"rows_inserted": 1})
    monkeypatch.setattr(service, "import_daily", importer)
    messages: list[str] = []

    result = service.run({"target_date": TARGET.isoformat()}, progress_cb=messages.append)

    assert result["rows_inserted"] == 1
    assert importer.call_args.kwargs["start_date"] == TARGET
    assert importer.call_args.kwargs["inventory"]["daily"]["reused"] is True
    assert any("复用上次完整核验结果" in message for message in messages)
