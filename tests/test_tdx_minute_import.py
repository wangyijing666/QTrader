"""通达信分钟线按需导入与读取测试（spec 103 Phase 2）。"""
from __future__ import annotations

import struct
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from client.services import tdx_import_service as svc
from client.services.trading_calendar import VerifiedTradingDays


def _pack_tdx_date(year: int, month: int, day: int) -> int:
    return (year - 2004) * 2048 + month * 100 + day


def _minute_rows(day: date, count: int, step: int = 1) -> list[tuple]:
    rows = []
    current = datetime(day.year, day.month, day.day, 9, 30 + step)
    while len(rows) < count:
        minute_of_day = current.hour * 60 + current.minute
        rows.append((
            _pack_tdx_date(day.year, day.month, day.day), minute_of_day,
            10.0, 10.2, 9.9, 10.1, 1000.0, 10000, 0,
        ))
        current += timedelta(minutes=step)
        if current.hour == 11 and current.minute > 30:
            current = current.replace(hour=13, minute=step)
    return rows


def _write_minute(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(struct.pack("<HHfffffII", *row) for row in rows))


def test_select_minute_bars_keeps_last_complete_days() -> None:
    from client.services.tdx_file_parser import MinuteBar
    bars = []
    for day in (date(2026, 10, 21), date(2026, 10, 22), date(2026, 10, 23)):
        count = 240 if day != date(2026, 10, 22) else 100
        for i in range(count):
            bars.append(MinuteBar(
                bar_time=datetime(day.year, day.month, day.day, 9, 31) + timedelta(minutes=i),
                open_price=10, high_price=11, low_price=9, close_price=10.5,
                volume_shares=100, amount=1000.0,
            ))

    selected = svc.select_minute_bars(bars, retention_days=30)

    days = {bar.trade_date for bar in selected}
    assert days == {date(2026, 10, 21), date(2026, 10, 23)}
    assert len(selected) == 480


def test_import_minute_explicit_code_writes_complete_day(tmp_path: Path) -> None:
    root = tmp_path / "new_tdx"
    _write_minute(
        root / "vipdoc" / "sh" / "minline" / "sh600519.lc1",
        _minute_rows(date(2026, 10, 23), 240),
    )
    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path=str(root)))
    written: list[list[tuple]] = []

    result = service.import_minute(
        codes=["600519.SH"],
        inventory={"minute": {"download_in_progress": False}},
        write_minute_fn=lambda rows: written.append(rows) or len(rows),
    )

    assert result["rows_inserted"] == 240
    assert result["codes_imported"] == 1
    assert written[0][0][0] == "600519.SH"
    assert written[0][0][3] == "1m"
    assert written[0][0][-1] == "tdx"


def test_minute_import_and_lookup_keep_the_explicit_exchange(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同六位代码的两市文件不可互用，历史归档也不能替代市场证明。"""
    day = date(2026, 10, 23)
    vipdoc = tmp_path / "vipdoc"
    sh_rows = [(*row[:2], 4000.0, 4002.0, 3990.0, 4001.0, *row[6:]) for row in _minute_rows(day, 240)]
    _write_minute(vipdoc / "sh/minline/sh000300.lc1", sh_rows)
    _write_minute(vipdoc / "sz/minline/sz000300.lc1", _minute_rows(day + timedelta(days=3), 240))
    config = svc.TdxImportConfig(tdx_path=str(tmp_path))
    monkeypatch.setattr(svc, "load_tdx_config", lambda: config)
    written: list[list[tuple]] = []
    service = svc.TdxImportService(config=config)

    result = service.import_minute(
        codes=["000300.SH"],
        inventory={"minute": {"download_in_progress": False}},
        write_minute_fn=lambda rows: written.append(rows) or len(rows),
    )

    assert result["rows_inserted"] == 240
    assert written[0][-1][0] == "000300.SH" and written[0][-1][1] == day
    assert written[0][-1][7] == pytest.approx(4001.0)

    def unverified_archive(sql: str, params: tuple) -> list[dict]:
        raise AssertionError("市场无法用旧归档核对，须读取该证券自己的分钟文件")

    data = svc.read_latest_tdx_intraday("000300.SH", query_fn=unverified_archive)
    assert data is not None and data["trade_date"] == "20261023" and data["prices"][-1] == 4001.0
    exact = svc.read_tdx_intraday("000300.SH", "2026-10-23", query_fn=unverified_archive)
    assert exact == data
    assert svc.read_tdx_intraday("000300.SH", "2026-10-26", query_fn=unverified_archive) is None
    five_days = svc.read_tdx_5day_intraday("000300.SH", query_fn=unverified_archive)
    assert five_days is not None and [x["date"] for x in five_days["days"]] == ["1023"]


def test_import_minute_skips_partial_day(tmp_path: Path) -> None:
    root = tmp_path / "new_tdx"
    _write_minute(
        root / "vipdoc" / "sh" / "minline" / "sh600519.lc1",
        _minute_rows(date(2026, 10, 23), 100),
    )
    service = svc.TdxImportService(config=svc.TdxImportConfig(tdx_path=str(root)))
    calls: list[list[tuple]] = []

    result = service.import_minute(
        codes=["600519.SH"],
        inventory={"minute": {"download_in_progress": False}},
        write_minute_fn=lambda rows: calls.append(rows) or len(rows),
    )

    assert result["rows_inserted"] == 0
    assert result["skipped_codes"] == 1
    assert not calls


def test_post_close_import_uses_both_original_files_for_one_day(tmp_path: Path) -> None:
    target = date(2026, 10, 30)
    root = tmp_path / "vipdoc" / "sh"
    _write_minute(root / "minline" / "sh600519.lc1", _minute_rows(target, 240))
    _write_minute(root / "fzline" / "sh600519.lc5", _minute_rows(target, 48, 5) + _minute_rows(target + timedelta(days=3), 48, 5))
    persisted: list[tuple] = []

    def write(rows: list[tuple]) -> int:
        persisted.extend(rows)
        return len(rows)

    def query(sql: str, params: tuple) -> list[dict]:
        assert params == (target, "600519.SH")
        return [{"stock_code": row[0], "period": row[3], "trade_time": row[2],
                 "data_source": "tdx", "usable": True} for row in persisted]

    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0),
                                   query_fn=query, write_minute_fn=write)
    result = service.import_post_close_minutes(target, ["600519.SH"])

    assert result["saved_codes"] == ["600519.SH"]
    assert result["rows_1m"] == 240
    assert result["rows_5m"] == 48
    assert result["pending"] == {}
    assert {row[1] for row in persisted} == {target}
    assert sum(row[3] == "1m" for row in persisted) == 240
    assert sum(row[3] == "5m" for row in persisted) == 48


def _stored_minutes(code: str, day: date, step: int) -> list[dict]:
    """用成交时刻生成测试库查询所返回的行。"""
    midnight = datetime(day.year, day.month, day.day)
    return [{"stock_code": code, "period": f"{step}m", "trade_time": midnight + timedelta(minutes=row[1]),
             "data_source": "tdx", "usable": True} for row in _minute_rows(day, 240 // step, step)]


def test_post_close_import_fills_only_missing_database_timestamps(tmp_path: Path) -> None:
    target = date(2026, 10, 30)
    code = "600519.SH"
    database = _stored_minutes(code, target, 1) + _stored_minutes(code, target, 5)
    hole = datetime(2026, 10, 30, 9, 35)
    # 以错位的时间替换一行，条数保持 48 根。
    database[240]["trade_time"] = hole + timedelta(minutes=1)
    _write_minute(tmp_path / "vipdoc" / "sh" / "fzline" / "sh600519.lc5", _minute_rows(target, 48, 5))
    written: list[tuple] = []

    def write(rows: list[tuple]) -> int:
        written.extend(rows)
        database.extend({"stock_code": row[0], "trade_time": row[2], "period": row[3],
                         "data_source": "tdx", "usable": True} for row in rows)
        return len(rows)

    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0),
                                   query_fn=lambda *_: list(database), write_minute_fn=write)
    gaps = service.post_close_minute_gaps(target, [code])
    result = service.import_post_close_minutes(target, [code])
    again = service.import_post_close_minutes(target, [code])

    assert gaps.missing == {code: {"5m": {hole}}}
    assert result["rows_1m"] == 0
    assert result["rows_5m"] == 1
    assert [row[2:4] for row in written] == [(hole, "5m")]
    assert again["already_complete"] == [code]
    assert again["rows_1m"] == again["rows_5m"] == 0


def test_post_close_import_protects_other_source_slots(tmp_path: Path) -> None:
    target = date(2026, 10, 30)
    code = "600519.SH"
    occupied = _stored_minutes(code, target, 5)[0]
    occupied["data_source"] = "qmt_shared"
    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0),
                                   query_fn=lambda *_: [occupied],
                                   write_minute_fn=lambda _: pytest.fail("来源冲突时不写入该标的"))

    result = service.import_post_close_minutes(target, [code])

    assert result["blocked"][code] == "5m 09:35 已由其他来源占用"
    assert result["download_periods"] == {}


def test_post_close_import_surfaces_database_read_failure(tmp_path: Path) -> None:
    def query(_sql: str, _params: tuple) -> list[dict]:
        raise OSError("数据库未连接")

    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path)),
                                   query_fn=query, write_minute_fn=lambda _: pytest.fail("查询失败时不写库"))
    with pytest.raises(OSError, match="数据库未连接"):
        service.import_post_close_minutes(date(2026, 10, 30), ["600519.SH"])


def test_minute_backfill_date_range_excludes_weekend() -> None:
    friday, monday = date(2026, 11, 13), date(2026, 11, 16)
    calendar = VerifiedTradingDays("测试", (friday, monday))
    sunday = datetime(2026, 11, 15, 18)

    days = svc.select_post_close_minute_dates(friday, sunday.date(), calendar, sunday)

    assert days == (friday,)


@pytest.mark.parametrize(("start", "end", "minute", "message"), [
    (16, 13, 50, "开始日期"),
    (16, 16, 50, "未来日期"),
    (14, 15, 50, "无交易日"),
    (13, 13, 44, "15:45"),
])
def test_minute_backfill_rejects_invalid_dates(start: int, end: int, minute: int, message: str) -> None:
    calendar = VerifiedTradingDays("测试", (date(2026, 11, 13), date(2026, 11, 16)))
    now = datetime(2026, 11, 13 if minute == 44 else 15, 15, minute)
    with pytest.raises(ValueError, match=message):
        svc.select_post_close_minute_dates(date(2026, 11, start), date(2026, 11, end), calendar, now)


def test_post_close_import_waits_when_five_minute_grid_is_incomplete(tmp_path: Path) -> None:
    target = date(2026, 10, 30)
    root = tmp_path / "vipdoc" / "sh"
    _write_minute(root / "minline" / "sh600519.lc1", _minute_rows(target, 240))
    rows = _minute_rows(target, 48, 5)
    rows[0] = (rows[0][0], 9 * 60 + 33, *rows[0][2:])
    _write_minute(root / "fzline" / "sh600519.lc5", rows)
    writes: list[list[tuple]] = []
    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=0),
                                   query_fn=lambda *_: [],
                                   write_minute_fn=lambda batch: writes.append(batch) or len(batch))

    result = service.import_post_close_minutes(target, ["600519.SH"])

    assert not writes
    assert result["saved_codes"] == []
    assert result["download_periods"] == {"600519.SH": ("5m",)}
    assert result["pending"] == {"600519.SH": "库内1m 缺 240 根、5m 缺 48 根，5m 目标日有效时点 47/48"}
    assert not result["waiting_for_write"]


def test_post_close_import_exposes_files_still_being_written(tmp_path: Path) -> None:
    target = date(2026, 10, 30)
    root = tmp_path / "vipdoc" / "sh"
    _write_minute(root / "minline" / "sh600519.lc1", _minute_rows(target, 240))
    service = svc.TdxImportService(svc.TdxImportConfig(tdx_path=str(tmp_path), stable_seconds=60),
                                   query_fn=lambda *_: [])

    result = service.import_post_close_minutes(target, ["600519.SH"])

    assert result["saved_codes"] == []
    assert result["waiting_for_write"]


@pytest.fixture
def reference_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    """前收必须由可信交易日历定位，不依赖测试机的日历缓存。"""
    from client.services import trading_calendar

    days = tuple(date(2026, 10, d) for d in (20, 21, 22, 23, 26))
    monkeypatch.setattr(trading_calendar.TradingCalendar, "verified_days",
                        lambda _: VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, days))


@pytest.mark.usefixtures("reference_calendar")
def test_read_tdx_intraday_returns_full_structure_and_source() -> None:
    rows = [
        {"trade_time": datetime(2026, 10, 23, 9, 31), "open_price": 10.0,
         "high_price": 10.2, "low_price": 9.9, "close_price": 10.1,
         "volume": 10000, "amount": 100000.0},
        {"trade_time": datetime(2026, 10, 23, 9, 32), "open_price": 10.1,
         "high_price": 10.3, "low_price": 10.0, "close_price": 10.2,
         "volume": 20000, "amount": 203000.0},
    ]

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        if "AS raw_close" in sql:
            assert params == (datetime(2026, 10, 22, 15), "600519.SH", date(2026, 10, 22))
            return [{"bar_count": 240, "zero_minutes": 0, "max_volume": 5000, "raw_close": 9.8}]
        if "FROM trade_stock_minute" in sql:
            return rows
        if "FROM trade_stock_daily" in sql:
            return [{"close_price": 9.2}]
        return []

    data = svc.read_tdx_intraday(
        "600519.SH", "20261023", query_fn=_query,
    )

    assert data is not None
    assert data["source"] == "tdx_file"
    assert data["as_of"] == "20261023"
    assert data["stale"] is True
    assert data["times"] == ["0931", "0932"]
    assert data["prices"] == [10.1, 10.2]
    assert data["volumes"] == [100, 200]
    assert data["pre_close"] == 9.8
    assert data["pre_close_date"] == "2026-10-22" and data["pre_close_reason"] is None
    assert data["avg_prices"][0] == 10.0


@pytest.mark.usefixtures("reference_calendar")
@pytest.mark.parametrize(("previous", "message"), [
    ({"bar_count": 0, "max_volume": None, "raw_close": None}, "缺少"),
    ({"bar_count": 240, "zero_minutes": 240, "max_volume": 0, "raw_close": 9.8}, "无成交"),
    ({"bar_count": 240, "zero_minutes": 239, "max_volume": 0, "raw_close": 9.8}, "缺少"),
    ({"bar_count": 239, "max_volume": 100, "raw_close": None}, "缺少"),
    ({"bar_count": 240, "max_volume": 100, "raw_close": float("nan")}, "缺少"),
    ({"bar_count": 240, "max_volume": 100, "raw_close": True}, "缺少"),
    ({"bar_count": 240, "max_volume": float("inf"), "raw_close": 9.8}, "缺少"),
    ({"bar_count": 240, "max_volume": True, "raw_close": 9.8}, "缺少"),
])
def test_分时缺昨日原始收盘时仍能查看价格(previous: dict, message: str) -> None:
    """前复权日线、跨交易日记录和本日第一分钟均不能替代昨日原始收盘。"""
    def query(sql: str, params: tuple) -> list[dict]:
        if "AS raw_close" in sql:
            assert params[0] == datetime(2026, 10, 23, 15)
            return [previous]
        if "FROM trade_stock_daily" in sql:
            return [{"close_price": 9.2}]
        return [{"trade_time": datetime(2026, 10, 26, 9, 31), "open_price": 10.12,
                 "high_price": 10.40, "low_price": 10.10, "close_price": 10.30,
                 "volume": 10000, "amount": 102000.0}]

    data = svc.read_tdx_intraday("600519.SH", "20261026", query_fn=query)

    assert data and data["prices"] == [10.30] and data["opens"] == [10.12]
    assert data["pre_close"] is data["pre_close_date"] is None
    assert message in data["pre_close_reason"]


@pytest.mark.usefixtures("reference_calendar")
@pytest.mark.integration
def test_跨周末昨收只认前一交易日下午收盘原值() -> None:
    """在隔离的 MySQL 中核对交易时段、错日记录和无成交判据。"""
    from db_config import get_connection
    from client.services.db_pool import rows_as_dicts

    friday, monday = date(2026, 10, 23), date(2026, 10, 26)
    code = "600519.SH"
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        assert cur.fetchone()[0].lower() == "qtrader_test"
        cur.execute("CREATE TEMPORARY TABLE trade_stock_minute (stock_code VARCHAR(20), trade_date DATE, "
                    "trade_time DATETIME, period VARCHAR(10), data_source VARCHAR(20), "
                    "volume BIGINT, amount DECIMAL(20,2), close_price DECIMAL(12,4))")
        cur.executemany("INSERT INTO trade_stock_minute VALUES (%s,%s,%s,'1m','tdx',0,0,10.25)", [
            (code, friday, datetime(2026, 10, 23) + timedelta(minutes=minute))
            for minute in sorted(svc._session_minutes(1))
        ])
        cur.execute("INSERT INTO trade_stock_minute VALUES "
                    "(%s,%s,'2026-10-23 15:00:01','1m','tdx',500,5500,11),"
                    "(%s,%s,'2026-10-22 15:00:00','1m','tdx',500,5500,11)", (code, friday, code, friday))

        def query(sql: str, params: tuple) -> list[dict]:
            cur.execute(sql, params)
            return rows_as_dicts(cur)

        zero = svc._minute_reference(code, monday, query=query)
        cur.execute("UPDATE trade_stock_minute SET amount=NULL WHERE trade_time='2026-10-23 11:30:00'")
        incomplete = svc._minute_reference(code, monday, query=query)
        cur.execute("UPDATE trade_stock_minute SET volume=100, amount=1025 WHERE trade_time='2026-10-23 15:00:00'")
        traded = svc._minute_reference(code, monday, query=query)

        assert zero["pre_close"] is None and "无成交" in zero["pre_close_reason"]
        assert incomplete["pre_close"] is None and "缺少" in incomplete["pre_close_reason"]
        assert traded == {"pre_close": 10.25, "pre_close_date": str(friday), "pre_close_reason": None}


@pytest.mark.usefixtures("reference_calendar")
def test_独立昨收查询失败不丢失已取得的当天曲线() -> None:
    """昨日查询失败有明确错误，且不会把内部错误原文展示给用户。"""
    from pymysql.err import OperationalError

    def query(sql: str, params: tuple) -> list[dict]:
        if "AS raw_close" in sql:
            raise OperationalError(2013, "internal_db_failure")
        return [{"trade_time": datetime(2026, 10, 26, 9, 31), "open_price": 10.12,
                 "high_price": 10.40, "low_price": 10.10, "close_price": 10.30,
                 "volume": 10000, "amount": 102000.0}]

    data = svc.read_tdx_intraday("600519.SH", "20261026", query_fn=query)

    assert data and data["prices"] == [10.30] and data["pre_close"] is None
    assert "失败" in data["pre_close_reason"] and "internal_db_failure" not in data["pre_close_reason"]


@pytest.mark.usefixtures("reference_calendar")
def test_同代码不同市场的原始分钟不跨过缺失日(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证沪市指数按自身原始文件取前收，不能跳过 22 日从 21 日借值。"""
    rows = [row for n in (21, 23, 26) for row in _minute_rows(date(2026, 10, n), 240)]
    _write_minute(tmp_path / "vipdoc/sh/minline/sh000300.lc1", rows)
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(tdx_path=str(tmp_path)))

    gap = svc.read_tdx_intraday("000300.SH", "20261023")
    monday = svc.read_tdx_intraday("000300.SH", "20261026")

    assert gap and gap["pre_close"] is None and "缺少" in gap["pre_close_reason"]
    assert len(gap["prices"]) == 240
    assert monday and monday["pre_close"] == 10.1 and monday["pre_close_date"] == "2026-10-23"


@pytest.mark.usefixtures("reference_calendar")
def test_read_tdx_5day_intraday_aligns_latest_days_in_date_order() -> None:
    references = []

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        if "GROUP BY trade_date" in sql:
            return [
                {"trade_date": date(2026, 10, 23), "bar_count": 240},
                {"trade_date": date(2026, 10, 21), "bar_count": 240},
            ]
        if "AS raw_close" in sql:
            references.append(params[0])
            return [{"bar_count": 0, "max_volume": None, "raw_close": None}]
        if "FROM trade_stock_minute" in sql:
            trade_date = params[1]
            dt = datetime.strptime(trade_date, "%Y%m%d")
            return [
                {"trade_time": dt.replace(hour=9, minute=31), "open_price": 10.0,
                 "high_price": 10.2, "low_price": 9.9, "close_price": 10.1,
                 "volume": 10000, "amount": 100000.0},
                {"trade_time": dt.replace(hour=15, minute=0), "open_price": 10.1,
                 "high_price": 10.3, "low_price": 10.0, "close_price": 10.2,
                 "volume": 20000, "amount": 203000.0},
            ]
        if "FROM trade_stock_daily" in sql:
            return [{"close_price": 9.8}]
        return []

    data = svc.read_tdx_5day_intraday("600519.SH", query_fn=_query)

    assert data is not None
    assert data["source"] == "tdx_file"
    assert data["as_of"] == "20261023"
    assert [day["date"] for day in data["days"]] == ["1021", "1023"]
    assert len(data["days"][0]["prices"]) == 240
    assert data["days"][0]["prices"][0] == 10.1
    assert data["days"][0]["prices"][-1] == 10.2
    assert data["days"][0]["avg_prices"][0] == 10.0
    assert data["pre_close"] is None and "缺少" in data["pre_close_reason"]
    assert references == [datetime(2026, 10, 22, 15)]


def test_ensure_latest_tdx_intraday_imports_single_code_on_cache_miss(monkeypatch) -> None:
    expected = {"code": "600519.SH", "source": "tdx_file", "prices": [10.1]}
    reads = iter([None, expected])
    monkeypatch.setattr(svc, "read_latest_tdx_intraday", lambda code, **kwargs: next(reads))
    monkeypatch.setattr(svc, "load_tdx_config", lambda: svc.TdxImportConfig(enabled=True))
    imported: list[list[str]] = []
    monkeypatch.setattr(
        svc.TdxImportService,
        "import_minute",
        lambda self, *, codes, inventory, **kwargs: imported.append(codes) or {"rows_inserted": 240},
    )

    data = svc.ensure_latest_tdx_intraday("600519.SH")

    assert data == expected
    assert imported == [["600519.SH"]]
