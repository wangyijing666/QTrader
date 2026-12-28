"""通达信文件清单与下载稳定性测试（spec 103 Phase 0）。"""
from __future__ import annotations

import struct
from datetime import date
from pathlib import Path

from client.services import tdx_import_service as svc


def _pack_tdx_date(year: int, month: int, day: int) -> int:
    return (year - 2004) * 2048 + month * 100 + day


def _make_day(path: Path, day: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack(
        "<IIIIIfII", int(day.strftime("%Y%m%d")), 1000, 1100, 900, 1050,
        10000.0, 100000, 0,
    ))


def _make_minute(path: Path, day: date, minute: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack(
        "<HHfffffII", _pack_tdx_date(day.year, day.month, day.day), minute,
        10.0, 10.5, 9.8, 10.2, 5000.0, 10000, 0,
    ))


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "new_tdx"
    _make_day(root / "vipdoc" / "sh" / "lday" / "sh600519.day", date(2026, 10, 23))
    _make_day(root / "vipdoc" / "sz" / "lday" / "sz000001.day", date(2026, 10, 22))
    _make_minute(
        root / "vipdoc" / "sh" / "minline" / "sh600519.lc1",
        date(2026, 10, 23), 900,
    )
    aux = root / "T0002" / "hq_cache"
    aux.mkdir(parents=True)
    (aux / "base.dbf").write_bytes(b"x")
    (aux / "infoharbor_ex.code").write_bytes("600519|贵州茅台".encode("gbk"))
    (aux / "block_zs.dat").write_bytes(b"x")
    return root


def test_scan_reports_daily_minute_and_aux_channels(
    tmp_path: Path, monkeypatch,
) -> None:
    root = _make_root(tmp_path)
    monkeypatch.setattr(svc.time, "sleep", lambda _seconds: None)

    inv = svc.scan_tdx_files(root, stable_seconds=0)

    assert inv["download_in_progress"] is False
    assert inv["daily"]["file_count"] == 2
    assert inv["daily"]["parsed_files"] == 2
    assert inv["daily"]["earliest_date"] == "2026-10-22"
    assert inv["daily"]["latest_date"] == "2026-10-23"
    assert inv["daily"]["markets"]["sh"] == 1
    assert inv["daily"]["markets"]["sz"] == 1
    assert inv["minute"]["file_count"] == 1
    assert inv["minute"]["earliest_date"] == "2026-10-23"
    assert inv["minute"]["latest_date"] == "2026-10-23"
    assert inv["minute"]["latest_time"] == "15:00"
    assert inv["aux"]["base_dbf"]["available"] is True
    assert inv["aux"]["name_cache"]["available"] is True
    assert inv["aux"]["block_files"] >= 1
    assert inv["online"]["configured"] is True


def test_scan_detects_file_growth_during_window(tmp_path: Path, monkeypatch) -> None:
    root = _make_root(tmp_path)
    target = root / "vipdoc" / "sh" / "lday" / "sh600519.day"
    original = target.read_bytes()

    def _grow(_seconds: float) -> None:
        target.write_bytes(original + struct.pack(
            "<IIIIIfII", 20261024, 1050, 1150, 1000, 1100, 11000.0, 110000, 0,
        ))

    monkeypatch.setattr(svc.time, "sleep", _grow)

    inv = svc.scan_tdx_files(root, stable_seconds=1)

    assert inv["download_in_progress"] is True
    assert inv["daily"]["download_in_progress"] is True
    assert inv["minute"]["download_in_progress"] is False


def test_scan_empty_path_reports_actionable_error(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "new_tdx"
    root.mkdir()
    monkeypatch.setattr(svc.time, "sleep", lambda _seconds: None)

    inv = svc.scan_tdx_files(root, stable_seconds=0)

    assert inv["daily"]["available"] is False
    assert inv["minute"]["available"] is False
    assert any("vipdoc" in e for e in inv["errors"])
