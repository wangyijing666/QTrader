"""通达信本地文件解析测试（spec 103 Phase 0/1/2）。

全部使用合成文件，不读取真实通达信目录，不访问网络。
"""
from __future__ import annotations

import struct
from datetime import date, datetime
from pathlib import Path

import pytest

from client.services.tdx_file_parser import (
    apply_qfq,
    is_a_share,
    market_of,
    parse_day_file,
    parse_minute_file,
    tdx_stock_code,
)


def _write_day(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(struct.pack("<IIIIIfII", *row) for row in rows))


def _pack_tdx_date(year: int, month: int, day: int) -> int:
    return (year - 2004) * 2048 + month * 100 + day


def _write_minute(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(struct.pack("<HHfffffII", *row) for row in rows))


@pytest.mark.parametrize(
    ("digits", "market", "expected"),
    [
        ("600519", "sh", "600519.SH"),
        ("000001", "sz", "000001.SZ"),
        ("920992", "bj", "920992.BJ"),
    ],
)
def test_tdx_stock_code(digits: str, market: str, expected: str) -> None:
    assert tdx_stock_code(digits, market) == expected


def test_market_and_a_share_rules() -> None:
    assert market_of("600519") == "sh"
    assert market_of("000001") == "sz"
    assert market_of("920992") == "bj"
    assert is_a_share("600519", "sh") is True
    assert is_a_share("000001", "sh") is False
    assert is_a_share("000001", "sz") is True
    assert is_a_share("510300", "sh") is False
    assert is_a_share("920992", "bj") is True


@pytest.mark.parametrize(("digits", "market", "expected"), [
    ("300000", "sz", True), ("302132", "sz", True), ("309799", "sz", True),
    ("309800", "sz", False), ("309999", "sz", False), ("399006", "sz", False),
    ("302132", "sh", False), ("302１３２", "sz", False),
    ("430047", "bj", True), ("830799", "bj", True), ("920992", "bj", True),
    ("899050", "bj", False), ("899601", "bj", False), ("899999", "bj", False),
])
def test_创业板与北交所股票代码边界(digits: str, market: str, expected: bool) -> None:
    """保留创业板变更代码和北交所历史股票，排除创业板存托凭证及北交所指数。"""
    assert is_a_share(digits, market) is expected


def test_parse_day_file_scales_prices_and_volume(tmp_path: Path) -> None:
    path = tmp_path / "sh600519.day"
    _write_day(path, [
        (20261023, 145000, 147500, 144200, 146800, 123456789.0, 654300, 0),
        (20261022, 143000, 145500, 142100, 145000, 98765432.0, 543200, 0),
    ])

    bars = parse_day_file(path, "sh")

    assert [b.trade_date for b in bars] == [date(2026, 10, 22), date(2026, 10, 23)]
    assert bars[1].open_price == pytest.approx(1450.0)
    assert bars[1].high_price == pytest.approx(1475.0)
    assert bars[1].low_price == pytest.approx(1442.0)
    assert bars[1].close_price == pytest.approx(1468.0)
    assert bars[1].volume_hand == 6543
    assert bars[1].amount == pytest.approx(123456789.0)


def test_day_volume_rounds_to_nearest_hand_like_qmt(tmp_path: Path) -> None:
    path = tmp_path / "sh600519.day"
    _write_day(path, [
        (20261020, 1000, 1100, 900, 1050, 10000.0, 3413565, 0),
    ])

    bars = parse_day_file(path, "sh")

    assert bars[0].volume_hand == 34136


def test_parse_minute_file_decodes_date_time_and_float_prices(tmp_path: Path) -> None:
    path = tmp_path / "sh600519.lc1"
    _write_minute(path, [
        (_pack_tdx_date(2026, 10, 23), 900, 1450.0, 1451.0, 1449.5, 1450.5,
         123456.0, 12000, 0),
        (_pack_tdx_date(2026, 10, 23), 571, 1448.0, 1450.0, 1447.5, 1449.0,
         98765.0, 8000, 0),
    ])

    bars = parse_minute_file(path, "sh")

    assert len(bars) == 2
    assert bars[0].bar_time == datetime(2026, 10, 23, 9, 31)
    assert bars[1].bar_time == datetime(2026, 10, 23, 15, 0)
    assert bars[0].open_price == pytest.approx(1448.0)
    assert bars[0].close_price == pytest.approx(1449.0)
    assert bars[0].volume_shares == 8000
    assert bars[1].amount == pytest.approx(123456.0)


def test_parser_rejects_truncated_file(tmp_path: Path) -> None:
    day = tmp_path / "sh600519.day"
    day.write_bytes(b"\x00" * 31)
    with pytest.raises(ValueError, match="32 字节"):
        parse_day_file(day, "sh")

    minute = tmp_path / "sh600519.lc1"
    minute.write_bytes(b"\x00" * 31)
    with pytest.raises(ValueError, match="32 字节"):
        parse_minute_file(minute, "sh")


def test_qfq_only_adjusts_bars_before_ex_date(tmp_path: Path) -> None:
    path = tmp_path / "sh600519.day"
    _write_day(path, [
        (20261021, 145000, 146000, 144000, 145000, 100.0, 10000, 0),
        (20261022, 120000, 121000, 119000, 120000, 200.0, 20000, 0),
        (20261023, 121000, 122000, 120000, 121000, 300.0, 30000, 0),
    ])
    bars = parse_day_file(path, "sh")
    xdxr = [{
        "year": 2026, "month": 10, "day": 22, "category": 1,
        "fenhong": 5.0, "peigu": 1.0, "peigujia": 10.0,
        "songzhuangu": 4.0,
    }]

    adjusted = apply_qfq(bars, xdxr)

    expected = (1450.0 * 10 - 5.0 + 1.0 * 10.0) / 15.0
    assert adjusted[0].close_price == pytest.approx(expected)
    assert adjusted[0].volume_hand == bars[0].volume_hand
    assert adjusted[0].amount == bars[0].amount
    assert adjusted[1].close_price == pytest.approx(1200.0)
    assert adjusted[2].close_price == pytest.approx(1210.0)


def test_qfq_without_events_returns_same_values(tmp_path: Path) -> None:
    path = tmp_path / "sh600519.day"
    _write_day(path, [
        (20261023, 145000, 147500, 144200, 146800, 123.0, 654300, 0),
    ])
    bars = parse_day_file(path, "sh")

    adjusted = apply_qfq(bars, [])

    assert adjusted == bars


def test_parser_deduplicates_same_bar_time(tmp_path: Path) -> None:
    path = tmp_path / "sh600519.lc1"
    packed = _pack_tdx_date(2026, 10, 23)
    _write_minute(path, [
        (packed, 571, 1.0, 1.1, 0.9, 1.0, 10.0, 100, 0),
        (packed, 571, 2.0, 2.1, 1.9, 2.0, 20.0, 200, 0),
    ])

    bars = parse_minute_file(path, "sh")

    assert len(bars) == 1
    assert bars[0].open_price == pytest.approx(2.0)
