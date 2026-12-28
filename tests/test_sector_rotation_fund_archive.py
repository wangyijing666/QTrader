"""验证板块资金的真实交易日累加、方向和不可变日归档。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from client.services import sector_rotation_fund_archive as funds
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

_DAYS = tuple(day for i in range(35) if (day := date(2026, 10, 28) + timedelta(days=i)).weekday() < 5)


def _day(values: dict[str, int | float | Decimal | None], *, scope: str = "东财概念池",
         source: str = "eastmoney") -> funds.FundDay:
    return {"source": source, "scope": scope, "reason": None,
            "boards": {key: {"board_id": key, "name": f"板块{key}", "code": key, "net_inflow_cny": value}
                       for key, value in values.items()}}


def _snapshot(day: date, revision: int, payload: funds.FundDay) -> dict[str, Any]:
    return {"trade_date": day, "revision": revision, "payload_json": json.dumps(funds._packed_day(payload))}


def _use_snapshots(monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]) -> list[tuple[date, ...]]:
    history = {row["trade_date"]: row for row in records}
    calls = []

    def read_anchor(day: date | None, group: str, version: str) -> dict[str, Any] | None:
        assert group == "concept"
        return next((row for row in reversed(records)
                     if (day is None or day == row["trade_date"]) and (not version or version == funds._version(row))), None)

    def read_days(days: tuple[date, ...], group: str) -> dict[date, dict[str, Any]]:
        assert group == "concept"
        calls.append(days)
        return {day: history[day] for day in days if day in history}

    monkeypatch.setattr(funds, "_read_anchor", read_anchor)
    monkeypatch.setattr(funds, "_read_fund_days", read_days)
    monkeypatch.setattr(funds, "get_calendar",
                        lambda: SimpleNamespace(verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)))
    return calls


def test_query_fund_detail_checks_exact_dates_and_retains_observed_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    days = _DAYS[-3:]
    records = [_snapshot(day, i, _day(values)) for i, (day, values) in enumerate(zip(days, (
        {"a": Decimal("100.01"), "b": None}, {"a": 0, "b": 10}, {"a": Decimal("-25.02"), "b": 10},
    )), 1)]
    calls = _use_snapshots(monkeypatch, records)

    detail = funds.query_fund_rotation(group="concept", board_id="a", window=3, version="fund-r3")
    missing = funds.query_fund_rotation(group="concept", board_id="b", window=3)

    assert calls == [days[:-1], days[:-1]]
    assert detail["metric"] == "fund_flow" and detail["version"] == "fund-r3"
    assert detail["coverage"] == {
        "source": "eastmoney", "scope": "东财概念池", "board_count": 2, "ranked_count": 1, "observed_board_count": 1,
    }
    assert detail["rows"][0]["net_inflow_cny"] == 74.99
    assert "measure=fund_flow" in detail["rows"][0]["evidence_link"]
    assert detail["rows"][0]["fund_flow_days"] == [
        {"trade_date": str(day), "net_inflow_cny": value} for day, value in zip(days, (100.01, 0, -25.02))
    ]
    assert missing["status"] == "unavailable" and missing["rows"][0]["net_inflow_cny"] is None


def test_fund_window_never_combines_sources_or_skips_missing_days(monkeypatch: pytest.MonkeyPatch) -> None:
    days = _DAYS[-3:]
    records = [_snapshot(days[0], 1, _day({"a": 1}, source="other")),
               _snapshot(days[-1], 2, _day({"a": 1}))]
    _use_snapshots(monkeypatch, records)

    detail = funds.query_fund_rotation(group="concept", board_id="a", window=3)

    assert detail["rows"][0]["fund_flow_days"] == [
        {"trade_date": str(day), "net_inflow_cny": value} for day, value in zip(days, (None, None, 1))
    ]
    assert detail["rows"][0]["net_inflow_cny"] is None


def test_fund_matrix_reads_at_most_twenty_four_dates_and_retains_direction_ties(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {**{f"out{i:02}": -10 + i for i in range(9)}, "tie-b": -1, "tie-a": -1, "cut": -.5,
              "in": 8, "flat": 0, "missing": None}
    records = [_snapshot(day, i, _day(values)) for i, day in enumerate(_DAYS, 1)]
    calls = _use_snapshots(monkeypatch, records)

    result = funds.query_fund_matrix(group="concept", window=20, direction="down")
    positive = funds.query_fund_matrix(group="concept", window=20)

    assert calls == [_DAYS[-24:-1], _DAYS[-24:-1]]
    assert result["metric"] == "fund_flow" and result["direction"] == "down"
    assert positive["direction"] == "up"
    assert [column["date"] for column in result["columns"]] == [str(d) for d in reversed(_DAYS[-5:])]
    assert [(row["board_id"], row["rank"], row["net_inflow_cny"]) for row in result["columns"][0]["rows"]][-2:] == [
        ("tie-a", 10, -20), ("tie-b", 10, -20),
    ]
    assert len(result["columns"][0]["rows"]) == 11
    assert positive["columns"][0]["rows"][0]["net_inflow_cny"] == 160
    assert positive["columns"][0]["rows"][0]["board_id"] == "in"


def test_fund_matrix_preserves_exact_anchor_version_and_missing_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    end = _DAYS[-1]
    records = [_snapshot(end, 1, _day({"a": -1})), _snapshot(end, 2, _day({"a": -2}))]
    _use_snapshots(monkeypatch, records)

    result = funds.query_fund_matrix(group="concept", window=1, direction="down", version="fund-r1")

    assert result["columns"][0]["version"] == "fund-r1"
    assert result["columns"][0]["rows"][0]["net_inflow_cny"] == -1
    assert all(col["status"] == "unavailable" and col["version"] is None for col in result["columns"][1:])


def test_comparison_windows_read_all_amounts_in_one_batch_and_keep_exact_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """收益榜需要同一日期的全部资金数值，包括负值和实际零。"""
    days = _DAYS[-4:]
    snapshots = [_snapshot(day, i, _day({"zero": 0, "out": -i, "missing": None})) for i, day in enumerate(days, 1)]
    snapshots.append(_snapshot(days[-1], 9, _day({"zero": 9, "out": 10, "missing": None})))
    calls = _use_snapshots(monkeypatch, snapshots)

    windows = funds.read_fund_windows(days[-2:], "concept", 3, version="fund-r4")

    assert calls == [days[:-1]]
    assert windows[days[-1]]["version"] == "fund-r4"
    assert {row["board_id"]: row["net_inflow_cny"] for row in windows[days[-1]]["rows"]} == {
        "zero": 0, "out": -9, "missing": None,
    }
    assert {row["board_id"]: row["net_inflow_cny"] for row in windows[days[-2]]["rows"]}["out"] == -6


def test_full_fund_browse_keeps_unranked_rows_and_empty_matrix_keeps_direction(monkeypatch: pytest.MonkeyPatch) -> None:
    end = _DAYS[-1]
    records = [_snapshot(end, 1, _day({"z": -4, "a": 0, "b": None, "c": 3}))]
    _use_snapshots(monkeypatch, records)

    full = funds.query_fund_rotation(group="concept", window=1, limit=None)
    empty = funds.query_fund_matrix(group="concept", version="fund-r99", direction="down")

    assert [(row["board_id"], row["rank"], row["net_inflow_cny"]) for row in full["rows"]] == [
        ("c", 1, 3), ("a", None, 0), ("b", None, None), ("z", None, -4),
    ]
    assert empty == {"metric": "fund_flow", "direction": "down", "columns": []}


@pytest.mark.integration
def test_fund_publish_freezes_expected_pool_and_preserves_completed_amounts() -> None:
    from client.services.db_pool import DB_CONFIG, execute_write

    assert DB_CONFIG["database"] == "QTrader_test"
    day = date(2094, 4, 22)
    now = datetime(2094, 4, 22, 16, tzinfo=BEIJING)
    scope = uuid4().hex
    funds._ensure_fund_archive()
    try:
        first = _day({"a": 0, "b": None}, scope=scope)
        assert funds.publish_fund_day(day, "concept", first, now=now)
        before = funds.read_fund_days((day,), "concept")[day]
        second = _day({"a": None, "b": 12.5, "new": 90}, scope=scope)
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(funds.publish_fund_day, day, "concept", second, now=now) for _ in range(2)]
            assert sorted(write.result() for write in writes) == [False, True]
        after = funds.read_fund_days((day,), "concept")[day]
        assert after["version"] != before["version"]
        assert set(after["boards"]) == {"a", "b"}
        assert after["boards"]["a"]["net_inflow_cny"] == 0
        assert after["boards"]["b"]["net_inflow_cny"] == Decimal("12.5")
        assert funds.list_fund_coverage((day,), "concept") == {day: {"a", "b"}}
        old_revision = funds._read_anchor(day, "concept", before["version"])
        assert old_revision is not None
        assert json.loads(old_revision["payload_json"])["boards"]["b"]["net_inflow_cny"] is None
    finally:
        execute_write("DELETE FROM sector_rotation_fund_daily_archive WHERE board_group='concept' AND trade_date=%s", (day,))


@pytest.mark.integration
def test_agent_known_at_uses_only_published_window_revisions(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史工具只接受截止时已发布的各日修订，包括指定版本和无发布时间的旧行。"""
    from client.services import sector_rotation_context as context
    from client.services.db_pool import DB_CONFIG, execute_query, execute_write
    from client.tools import manager

    assert DB_CONFIG["database"] == "QTrader_test"
    days = tuple(date(2003, 3, n) for n in (3, 4, 5))
    cutoff = datetime(2003, 3, 5, 19, 13, 10, tzinfo=BEIJING)
    cal = SimpleNamespace(verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, days))
    monkeypatch.setattr(funds, "get_calendar", lambda: cal)
    monkeypatch.setattr(context, "get_calendar", lambda: cal)
    execute_write(funds.CREATE_FUND_ARCHIVE)
    versions = []
    hashes = []
    try:
        for day in days:
            for amount, stamp in ((1, "19:13:08"), (40, "19:13:22"), (100, None)):
                key = uuid4().hex
                hashes.append(key)
                execute_write("INSERT INTO sector_rotation_fund_daily_archive "
                              "(trade_date,board_group,input_hash,observed_at,published_at,payload_json) "
                              "VALUES (%s,'concept',%s,%s,%s,%s)", (day, key, f"{day} 16:00:00",
                              f"{days[-1]} {stamp}" if stamp else None,
                              json.dumps(funds._packed_day(_day({"BK0001": amount})))))
                versions.append(f"fund-r{execute_query('SELECT revision FROM sector_rotation_fund_daily_archive WHERE input_hash=%s', (key,))[0]['revision']}")
        args = {"trade_date": str(days[-1]), "group": "concept", "metric": "fund_flow", "window": 3}
        current = manager.call("get_sector_rotation", **args)["data"]
        assert current["fund_version"] == versions[-1]
        frozen = manager.call("get_sector_rotation", **args, known_at=cutoff.isoformat())["data"]
        assert frozen["fund_version"] == versions[-3] and frozen["rows"][0]["net_inflow_cny"] == 3
        for hidden in versions[-2:]:
            denied = manager.call("get_sector_rotation", **args, known_at=cutoff.isoformat(), fund_version=hidden)["data"]
            assert not denied["rows"] and not denied["fund_version"]
    finally:
        for key in hashes:
            execute_write("DELETE FROM sector_rotation_fund_daily_archive WHERE input_hash=%s", (key,))
