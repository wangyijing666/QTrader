"""通达信导入 MySQL 集成测试（spec 103 Phase 1/2）。"""
from __future__ import annotations

import struct
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from client.services.db_pool import execute_query, execute_write
from client.services.tdx_import_service import (
    TdxImportConfig,
    TdxImportService,
    ensure_tdx_schema,
)

pytestmark = pytest.mark.integration


def _pack_tdx_date(year: int, month: int, day: int) -> int:
    return (year - 2004) * 2048 + month * 100 + day


def test_daily_and_minute_import_roundtrip(tmp_path: Path) -> None:
    code = "600001.SH"
    root = tmp_path / "new_tdx"
    day_path = root / "vipdoc" / "sh" / "lday" / "sh600001.day"
    day_path.parent.mkdir(parents=True)
    day_path.write_bytes(struct.pack(
        "<IIIIIfII", 20261023, 1000, 1100, 900, 1050, 10000.0, 100000, 0,
    ))
    minute_path = root / "vipdoc" / "sh" / "minline" / "sh600001.lc1"
    minute_path.parent.mkdir(parents=True)
    rows = []
    current = datetime(2026, 10, 23, 9, 31)
    while len(rows) < 240:
        minute_of_day = current.hour * 60 + current.minute
        rows.append((
            _pack_tdx_date(2026, 10, 23), minute_of_day,
            10.0, 10.2, 9.9, 10.1, 1000.0, 10000, 0,
        ))
        current += timedelta(minutes=1)
        if current.hour == 11 and current.minute == 31:
            current = current.replace(hour=13, minute=1)
    minute_path.write_bytes(b"".join(struct.pack("<HHfffffII", *row) for row in rows))
    ensure_tdx_schema()
    execute_write("DELETE FROM trade_stock_daily WHERE stock_code=%s", (code,))
    execute_write("DELETE FROM trade_stock_minute WHERE stock_code=%s", (code,))
    execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s", (code,))
    write_counts: list[tuple[int, int, int]] = []

    def record_committed(processed: int, total: int) -> None:
        """使用其他连接回读，验证只有已提交记录才出现在进度中。"""
        daily_count = execute_query("SELECT COUNT(*) AS n FROM trade_stock_daily WHERE stock_code=%s", (code,))[0]["n"]
        proof_count = execute_query("SELECT COUNT(*) AS n FROM report_price_evidence WHERE stock_code=%s", (code,))[0]["n"]
        write_counts.append((processed, total, daily_count + proof_count))
    service = TdxImportService(
        config=TdxImportConfig(tdx_path=str(root), stable_seconds=0),
        xdxr_fetcher=lambda _code, _market: [],
    )
    try:
        daily = service.import_daily(
            codes=[code],
            inventory={"daily": {"download_in_progress": False}},
            report_days=(date(2026, 10, 23),), write_progress_cb=record_committed,
        )
        minute = service.import_minute(
            codes=[code],
            inventory={"minute": {"download_in_progress": False}},
        )
        assert daily["rows_inserted"] == 1
        assert daily["proof_codes"] == 1
        assert write_counts == [(0, 2, 0), (1, 2, 1), (2, 2, 2)]
        assert minute["rows_inserted"] == 240
        daily_rows = execute_query(
            "SELECT trade_date, close_price, data_source FROM trade_stock_daily "
            "WHERE stock_code=%s", (code,),
        )
        assert daily_rows == [{
            "trade_date": date(2026, 10, 23),
            "close_price": pytest.approx(10.5),
            "data_source": "tdx",
        }]
        minute_rows = execute_query(
            "SELECT COUNT(*) AS n, MIN(period) AS period, MIN(data_source) AS source "
            "FROM trade_stock_minute WHERE stock_code=%s", (code,),
        )
        assert minute_rows[0]["n"] == 240
        assert minute_rows[0]["period"] == "1m"
        assert minute_rows[0]["source"] == "tdx"
    finally:
        execute_write("DELETE FROM trade_stock_daily WHERE stock_code=%s", (code,))
        execute_write("DELETE FROM trade_stock_minute WHERE stock_code=%s", (code,))
        execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s", (code,))


def test_manual_daily_import_writes_only_selected_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """较早的缺口仍可补录，前复权和新日线保持同一口径。"""
    from types import SimpleNamespace
    from client.services import trading_calendar

    code = "600001.SH"
    target = date(2026, 10, 22)
    days = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, (date(2026, 10, 21), target))
    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    daily = tmp_path / "vipdoc" / "sh" / "lday"
    daily.mkdir(parents=True)
    (daily / "sh600001.day").write_bytes(b"".join(
        struct.pack("<IIIIIfII", day, 1000, 1100, 900, 1050, 10000.0, 100000, 0)
        for day in (20261021, 20261022, 20261023)
    ))
    service = TdxImportService(
        config=TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0),
        xdxr_fetcher=lambda _code, _market: [{"category": 1, "year": 2026, "month": 10, "day": 23, "fenhong": 5}],
        write_proofs_fn=lambda proofs, stamp: 0,
    )
    phases: list[str] = []
    file_counts: list[tuple[str, int, int]] = []
    execute_write("DELETE FROM trade_stock_daily WHERE stock_code=%s", (code,))
    try:
        first = service.run(
            {"target_date": target.isoformat()}, phase_cb=phases.append,
            file_progress_cb=lambda processed, total: file_counts.append((phases[-1], processed, total)),
        )
        second = service.run({"target_date": target.isoformat()})
        rows = execute_query(
            "SELECT trade_date, close_price, data_source FROM trade_stock_daily WHERE stock_code=%s", (code,),
        )

        assert first["rows_inserted"] == 1 and first["target_date"] == target.isoformat()
        assert file_counts == [
            ("checking_files", 0, 1), ("checking_files", 1, 1),
            ("importing_mysql", 0, 1), ("importing_mysql", 1, 1),
        ]
        assert phases == ["checking_files", "importing_mysql", "saving_mysql"]
        assert second["rows_inserted"] == 0
        assert [(row["trade_date"], float(row["close_price"]), row["data_source"]) for row in rows] == [
            (target, 10.0, "tdx"),
        ]
    finally:
        execute_write("DELETE FROM trade_stock_daily WHERE stock_code=%s", (code,))
