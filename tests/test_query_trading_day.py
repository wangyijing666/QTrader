"""按交易所公告核对 A 股交易日历工具与缺证边界。"""
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from client.services import trading_calendar
from client.tools import manager


@pytest.fixture
def calendar(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> trading_calendar.TradingCalendar:
    """取 2025 年国庆前后的实际开市日，限定覆盖区间便于复核两端。"""
    monkeypatch.setattr(trading_calendar, "CACHE_PATH", tmp_path / "calendar.json")
    cal = trading_calendar.TradingCalendar()
    days = ("2025-09-26", "2025-09-29", "2025-09-30", "2025-10-09", "2025-10-10", "2025-10-13")
    cal._verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, tuple(map(date.fromisoformat, days)))
    monkeypatch.setattr(trading_calendar, "_calendar", cal)
    return cal


@pytest.mark.parametrize(("op", "anchor", "expected"), [
    ("is_open", "2025-10-09", {"is_open": True}),
    ("is_open", "2025-10-06", {"is_open": False}),
    ("is_open", "2025-10-11", {"is_open": False}),
    ("previous", "2025-10-09", {"previous": "2025-09-30"}),
    ("next", "2025-09-30", {"next": "2025-10-09"}),
    ("neighbors", "2025-10-05", {"previous": "2025-09-30", "next": "2025-10-09"}),
    ("neighbors", "2025-10-09", {"previous": "2025-09-30", "next": "2025-10-10"}),
])
def test_single_day(calendar: trading_calendar.TradingCalendar, op: str, anchor: str, expected: dict[str, Any]) -> None:
    result = manager.call("query_trading_day", operation=op, date=anchor)
    assert result["status"] == "ok" and result["market"] == "CN_A" and result["date"] == anchor
    assert result["source"] == trading_calendar.VERIFIED_SOURCE
    assert all(result[k] == v for k, v in expected.items())


@pytest.mark.parametrize(("first", "last", "expected"), [
    ("2025-09-29", "2025-10-10", ["2025-09-29", "2025-09-30", "2025-10-09", "2025-10-10"]),
    ("2025-10-01", "2025-10-08", []), ("2025-10-09", "2025-10-09", ["2025-10-09"]),
])
def test_closed_interval(calendar: trading_calendar.TradingCalendar, first: str, last: str, expected: list[str]) -> None:
    result = manager.call("query_trading_day", operation="range", start_date=first, end_date=last)
    assert result["status"] == "ok" and result["trading_days"] == expected and result["count"] == len(expected)


@pytest.mark.parametrize(("arguments", "status"), [
    ({"operation":"range","start_date":"2025-09-01","end_date":"2025-10-10"}, "unavailable"),
    ({"operation":"is_open","date":"2099-03-02"}, "unavailable"),
    ({"operation":"previous","date":"2025-09-26"}, "unavailable"),
    ({"operation":"next","date":"2025-10-13"}, "unavailable"),
    ({"operation":"is_open","market":"HK","date":"2025-10-09"}, "unsupported_market"),
    ({"operation":"range","start_date":"2025-10-10","end_date":"2025-10-01"}, "invalid_request"),
    ({"operation":"is_open","date":"2025-02-30"}, "invalid_request"),
    ({"operation":"next","date":"20251009"}, "invalid_request"),
    ({"operation":"range","date":"2025-10-09"}, "invalid_request"),
    ({"operation":"previous","date":"2025-10-09","end_date":"2025-10-10"}, "invalid_request"),
    ({"operation":"is_open"}, "invalid_request"), ({"operation":"sum","date":"2025-10-09"}, "invalid_request"),
])
def test_boundaries(calendar: trading_calendar.TradingCalendar, arguments: dict[str, Any], status: str) -> None:
    result = manager.call("query_trading_day", **arguments)
    assert result["status"] == status and result["reason"] and "is_open" not in result and "count" not in result


def test_neighbors_at_coverage_edge(calendar: trading_calendar.TradingCalendar) -> None:
    result = manager.call("query_trading_day", operation="neighbors", date="2025-10-13")
    assert result["status"] == "partial" and result["next"] is None and result["previous"] == "2025-10-10"


def test_unverified_cache_cannot_imply_closed(calendar: trading_calendar.TradingCalendar) -> None:
    calendar._verified = None
    calendar._open_days = {"2025-10-09"}
    result = manager.call("query_trading_day", operation="is_open", date="2025-10-06")
    assert result["status"] == "unavailable" and "is_open" not in result
