"""通达信日K导入编排测试（spec 103 Phase 1）。"""
from __future__ import annotations

import struct
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from client.services import tdx_import_service as svc
from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar, MinuteBar


def test_股票与同码指数分时均价按交易所区分() -> None:
    """同码的上证指数不使用股票均价公式，个股按股数计算。"""
    bars = [MinuteBar(datetime(2026, 11, 26, 9, 31), 10, 11, 10, 11, 1000, 10500)]

    index = svc._minute_intraday("000001.SH", "20261126", bars, None)
    stock = svc._minute_intraday("000001.SZ", "20261126", bars, None)

    assert index["avg_prices"] == [None] and stock["avg_prices"] == [10.5]
    assert index["volumes"] == stock["volumes"] == [10]


def _bar(day: str, close: float = 10.0) -> DailyBar:
    return DailyBar(
        trade_date=date.fromisoformat(day),
        open_price=10.0,
        high_price=10.5,
        low_price=9.8,
        close_price=close,
        volume_hand=1000,
        amount=100000.0,
    )


def _make_day(path: Path, rows: list[tuple[int, int, int, int, int, float, int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(
        struct.pack("<IIIIIfII", d, o, h, low, c, amount, volume, 0)
        for d, o, h, low, c, amount, volume in rows
    ))


def test_select_daily_bars_incremental_and_backfill() -> None:
    bars = [_bar("2026-10-20"), _bar("2026-10-21"), _bar("2026-10-22")]

    incremental = svc.select_daily_bars(
        bars, start_date=date(2023, 1, 1), end_date=None,
        max_date=date(2026, 10, 21), existing_dates=set(), backfill=False,
    )
    assert [b.trade_date for b in incremental] == [date(2026, 10, 22)]

    backfill = svc.select_daily_bars(
        bars, start_date=date(2026, 10, 20), end_date=date(2026, 10, 22),
        max_date=date(2026, 10, 21), existing_dates={date(2026, 10, 21)},
        backfill=True,
    )
    assert [b.trade_date for b in backfill] == [date(2026, 10, 20), date(2026, 10, 22)]


def test_build_daily_row_uses_turnover_and_null_when_float_missing() -> None:
    bar = _bar("2026-10-23")
    row = svc.build_daily_row("600519.SH", bar, 1_000_000)
    assert row[-2] == pytest.approx(10.0)
    assert row[-1] == "tdx"

    missing = svc.build_daily_row("600519.SH", bar, None)
    assert missing[-2] is None


def test_import_daily_incremental_writes_tdx_rows_with_qfq(
    tmp_path: Path, monkeypatch,
) -> None:
    root = tmp_path / "new_tdx"
    _make_day(
        root / "vipdoc" / "sh" / "lday" / "sh600519.day",
        [(20261022, 1000, 1050, 980, 1020, 100000.0, 100000)],
    )
    config = svc.TdxImportConfig(tdx_path=str(root), stable_seconds=0)
    written: list[list[tuple]] = []

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        if "MAX(trade_date)" in sql and "GROUP BY" in sql:
            return [{"stock_code": "600519.SH", "max_date": date(2026, 10, 21)}]
        return []

    def _write(rows: list[tuple]) -> int:
        written.append(rows)
        return len(rows)

    calls = {"xdxr": 0}

    def _xdxr(code: str, market: str) -> list[dict]:
        calls["xdxr"] += 1
        return []

    service = svc.TdxImportService(
        config=config, query_fn=_query, write_daily_fn=_write, xdxr_fetcher=_xdxr,
    )
    result = service.import_daily(inventory={
        "download_in_progress": False,
        "daily": {"download_in_progress": False},
    })

    assert result["rows_inserted"] == 1
    assert result["codes_imported"] == 1
    assert calls["xdxr"] == 1
    assert written[0][0][0] == "600519.SH"
    assert written[0][0][1] == date(2026, 10, 22)
    assert written[0][0][-1] == "tdx"


def test_import_daily_qfq_failure_skips_stock(
    tmp_path: Path, monkeypatch,
) -> None:
    root = tmp_path / "new_tdx"
    _make_day(
        root / "vipdoc" / "sh" / "lday" / "sh600519.day",
        [(20261022, 1000, 1050, 980, 1020, 100000.0, 100000)],
    )
    config = svc.TdxImportConfig(tdx_path=str(root), stable_seconds=0)
    written: list[list[tuple]] = []

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        return []

    def _write(rows: list[tuple]) -> int:
        written.append(rows)
        return len(rows)

    def _xdxr(code: str, market: str) -> list[dict]:
        raise RuntimeError("除权主站不可达")

    service = svc.TdxImportService(
        config=config, query_fn=_query, write_daily_fn=_write, xdxr_fetcher=_xdxr,
    )
    result = service.import_daily(inventory={
        "download_in_progress": False,
        "daily": {"download_in_progress": False},
    })

    assert result["rows_inserted"] == 0
    assert result["failed_codes"] == 1
    assert not written
    assert "除权主站不可达" in result["errors"][0]["error"]


def test_import_daily_rejects_download_in_progress(tmp_path: Path) -> None:
    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path=str(tmp_path)))

    result = service.import_daily(inventory={
        "download_in_progress": True,
        "daily": {"download_in_progress": True},
    })

    assert result["skipped"] is True
    assert "下载" in result["reason"]


def test_scheduled_daily_import_writes_only_valid_bars_through_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停机期间的有效新数据一并补入；停牌占位及晚于目标日的数据不入库。"""
    root = tmp_path / "new_tdx"
    daily = root / "vipdoc" / "sh" / "lday"
    _make_day(daily / "sh600519.day", [
        (20261112, 1000, 1050, 980, 1020, 100000.0, 100000),
        (20261113, 1020, 1080, 1010, 1070, 100000.0, 100000),
        (20261116, 1070, 1080, 1060, 1070, 100000.0, 100000),
    ])
    _make_day(daily / "sh600000.day", [
        (20261113, 1000, 1000, 1000, 1000, 0.0, 0),
        (20261117, 1000, 1050, 980, 1020, 100000.0, 100000),
    ])
    latest = {code: date(2026, 11, 12) for code in ("600519.SH", "600000.SH")}
    written: list[tuple] = []
    stored = {("600519.SH", date(2026, 11, 12)): (10, 10.5, 9.8, 10.2, 1000, 100000.0)}

    def query(sql: str, params: tuple = ()) -> list[dict]:
        if "MAX(trade_date)" in sql:
            return [{"stock_code": code, "max_date": day} for code, day in latest.items()]
        if "data_source='tdx'" in sql:
            fields = ("open_price", "high_price", "low_price", "close_price", "volume", "amount")
            return [{"stock_code": code, "trade_date": day, **dict(zip(fields, values))}
                    for (code, day), values in stored.items()]
        return []

    def write(rows: list[tuple]) -> int:
        written.extend(rows)
        latest.update({row[0]: row[1] for row in rows})
        stored.update({(row[0], row[1]): row[2:8] for row in rows})
        return len(rows)

    monkeypatch.setattr(svc, "ensure_tdx_schema", lambda: None)
    monkeypatch.setattr(svc, "_report_import_days", lambda day: (date(2026, 11, 12), date(2026, 11, 13), day))
    service = svc.TdxImportService(
        config=svc.TdxImportConfig(tdx_path=str(root), stable_seconds=0),
        query_fn=query, write_daily_fn=write, xdxr_fetcher=lambda *_: [], write_proofs_fn=lambda *_: 1,
    )

    target = date(2026, 11, 16)
    assert service.run(scheduled_date=target)["rows_inserted"] == 2
    assert [(row[0], row[1]) for row in written] == [
        ("600519.SH", date(2026, 11, 13)), ("600519.SH", target),
    ]
    assert service.run(scheduled_date=target)["rows_inserted"] == 0



def test_daily_upsert_selects_tdx_as_authority() -> None:
    """股票和指数日线由通达信写入，分钟线继续沿用已有归档规则。"""
    assert "data_source=VALUES(data_source)" in svc.DEFAULT_DAILY_SQL
    assert "available_at=VALUES(available_at)" in svc.DEFAULT_DAILY_SQL
    assert "data_source IN ('qmt_http','qmt_shared')" in svc.DEFAULT_MINUTE_SQL
    assert "COALESCE(data_source,'qmt_shared')" in svc.DEFAULT_MINUTE_SQL


def test_daily_inventory_only_reads_daily_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """补足日线的报表凭据时不盘点分钟目录。"""
    def unexpected(vipdoc: Path) -> dict[str, Any]:
        pytest.fail(f"日线任务读取了分时目录：{vipdoc}")

    monkeypatch.setattr(svc, "_scan_minute", unexpected)
    inventory = svc.scan_tdx_files(tmp_path, check_stability=False, daily_only=True)
    assert set(inventory) == {"daily"}
    assert inventory["daily"]["file_count"] == 0


@pytest.mark.parametrize(("failed_writer", "expected_counts"), [
    (None, [0, 2, 3, 4, 6, 7]),
    ("daily", [0]),
    ("index", [0, 2, 3]),
    ("proofs", [0, 2, 3, 4]),
])
def test_daily_final_write_progress_counts_only_committed_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    failed_writer: str | None, expected_counts: list[int],
) -> None:
    """日线、指数和完整凭据逐批提交，失败时不提前推进写入进度。"""
    # 准备：真实日线文件，写入边界控制为每批两条。
    target = date(2026, 11, 13)
    for digits in ("600000", "600001", "600519", "000300"):
        _make_day(tmp_path / "vipdoc" / "sh" / "lday" / f"sh{digits}.day", [
            (20261113, 1000, 1050, 980, 1020, 100000.0, 100000),
        ])
    monkeypatch.setattr(svc, "_FINAL_WRITE_BATCH", 2)
    committed: list[tuple[str, int]] = []
    counts: list[tuple[int, int]] = []
    phases: list[str] = []
    proofs: dict[str, AdjustedDailySeries] = {}
    proof_stamps: list[datetime] = []

    def write_rows(kind: str, rows: list[tuple[Any, ...]]) -> int:
        assert phases[-1] == "saving_mysql"
        assert counts[-1][0] == sum(count for _, count in committed)
        if kind == failed_writer:
            raise RuntimeError("数据库写入失败")
        committed.append((kind, len(rows)))
        return len(rows)

    def write_proofs(batch: dict[str, AdjustedDailySeries], stamp: datetime) -> int:
        count = write_rows("proofs", list(batch.items()))
        proofs.update(batch)
        proof_stamps.append(stamp)
        return count

    service = svc.TdxImportService(
        svc.TdxImportConfig(tdx_path=str(tmp_path)), query_fn=lambda *_: [],
        write_daily_fn=lambda rows: write_rows("daily", rows),
        write_index_fn=lambda rows: write_rows("index", rows),
        write_proofs_fn=write_proofs, xdxr_fetcher=lambda *_: [],
    )

    # 执行：失败由调用方接收，成功结果保留三类写入统计。
    if failed_writer:
        with pytest.raises(RuntimeError, match="数据库写入失败"):
            service.import_daily(end_date=target, report_days=(target,), inventory={"daily": {}},
                                 phase_cb=phases.append, write_progress_cb=lambda done, total: counts.append((done, total)))
    else:
        result = service.import_daily(
            end_date=target, report_days=(target,), inventory={"daily": {}},
            phase_cb=phases.append, write_progress_cb=lambda done, total: counts.append((done, total)),
        )
        assert (result["rows_inserted"], result["index_rows"], result["proof_codes"]) == (3, 1, 3)
        assert len(proofs) == 3 and all(s.closes == {target: Decimal("10.2")} and s.anchor == target for s in proofs.values())
        assert len(proof_stamps) == 2 and len(set(proof_stamps)) == 1

    # 断言：总数固定，只有已经提交的批次会推进计数。
    assert counts == [(done, 7) for done in expected_counts]


def test_daily_final_write_progress_with_no_pending_records(tmp_path: Path) -> None:
    """空日线目录没有数据库写入，不产生虚假的已完成记录。"""
    # 准备
    counts: list[tuple[int, int]] = []
    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path)), query_fn=lambda *_: [])

    # 执行
    result = service.import_daily(inventory={"daily": {}},
                                  write_progress_cb=lambda done, total: counts.append((done, total)))

    # 断言
    assert counts == [(0, 0)]
    assert result["rows_inserted"] == result["index_rows"] == result["proof_codes"] == 0


def test_import_writes_only_closed_index_days_and_uses_same_tdx_stock_basis(tmp_path: Path) -> None:
    from decimal import Decimal

    folder = tmp_path / "vipdoc" / "sh" / "lday"
    first, invalid, last, future = tuple(date(2026, 11, day) for day in (11, 12, 13, 16))
    _make_day(folder / "sh000300.day", [
        (20261111, 400000, 411000, 398000, 405000, 100000.0, 100000),
        (20261112, 400000, 411000, 398000, 405000, 1.0, 0),
        (20261113, 402000, 408000, 395000, 401000, 100000.0, 100000),
        (20261116, 401000, 408000, 395000, 403000, 100000.0, 100000),
    ])
    _make_day(folder / "sh600519.day", [
        (20261111, 1000, 1050, 980, 1020, 100000.0, 100000),
        (20261113, 920, 925, 900, 915, 100000.0, 100000),
    ])
    indices: list[tuple] = []
    stocks: list[tuple] = []
    proofs: dict = {}
    service = svc.TdxImportService(
        svc.TdxImportConfig(tdx_path=str(tmp_path)), query_fn=lambda *_: [],
        write_index_fn=lambda rows: (indices.extend(rows) or len(rows)),
        write_daily_fn=lambda rows: (stocks.extend(rows) or len(rows)),
        write_proofs_fn=lambda batch, _: (proofs.update(batch) or len(batch)),
        xdxr_fetcher=lambda code, market: [dict(category=1, year=2026, month=11, day=13, fenhong=10)],
    )

    result = service.import_daily(end_date=last, report_days=(first, invalid, last, future), inventory={"daily": {}})

    assert result["index_rows"] == 2
    assert {row[0] for row in indices} == {first, last}
    assert {row[1] for row in indices} == {"000300.SH"}
    assert {c: s.closes for c, s in proofs.items()} == {"600519.SH": {first: Decimal("9.2"), last: Decimal("9.15")}}
    assert proofs["600519.SH"].bars[first].volume_shares == 100000
    assert [row[5] for row in stocks] == [9.2, 9.15]

    stocks.clear()
    indices.clear()
    proofs.clear()
    service.import_daily(start_date=last, end_date=last, report_days=(first, invalid, last, future),
                         inventory={"daily": {}})
    assert [row[1] for row in stocks] == [last]
    assert [row[0] for row in indices] == [last]
    assert {c: s.closes for c, s in proofs.items()} == {"600519.SH": {first: Decimal("9.2"), last: Decimal("9.15")}}
