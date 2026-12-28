"""Spec 117 概念轮动的精确窗口、批次和成份证据契约。"""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from client.services import sector_rotation_concepts as concepts
from client.services.market_concepts import ConceptSector
from client.services.report_analysis import Bar
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

pytestmark = pytest.mark.unit

_POOL = (ConceptSector("BK0989", "储能概念"), ConceptSector("BK1128", "CPO概念"), ConceptSector("BK1166", "低空经济"))
_NOW = datetime(2026, 12, 2, 17, tzinfo=BEIJING)
_DAYS = tuple(d for offset in range(42) if (d := date(2026, 10, 21) + timedelta(days=offset)).weekday() < 5)
_CALENDAR = VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)


def _sources() -> concepts.ConceptRotationSources:
    benchmark = {day: Bar(Decimal(100), 10, 10) for day in _DAYS}
    common = {day: Decimal(100 + index) for index, day in enumerate(_DAYS)}
    below = {day: Decimal(100 - index) for index, day in enumerate(_DAYS)}
    amounts = {day: Decimal(200 if day == _DAYS[-1] else 100) for day in _DAYS}
    histories = {board.code: concepts.ConceptHistory(common if index < 2 else below, amounts, None)
                 for index, board in enumerate(_POOL)}
    return concepts.ConceptRotationSources(_DAYS, _POOL, histories, benchmark, None, {})


def test_batch_prepares_once_per_code_and_reuses_for_multiple_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一批次每个概念只取一次同源日线，指数基准也只取一次。"""
    queried: list[tuple[str, str, str]] = []
    benchmark_calls: list[tuple[date, ...]] = []

    def history(*, code: str, board_name: str, start_date: str, end_date: str, count: int,
                now: datetime) -> dict[str, Any]:
        queried.append((code, start_date, end_date))
        assert count == 23 and now == _NOW and board_name
        return {"data": {"daily": [{"date": str(day), "close": 100, "amount": 10}
                                   for day in _DAYS if start_date <= str(day) <= end_date]}}

    def benchmark(days: tuple[date, ...], *, known_by: datetime) -> dict[date, Bar]:
        assert known_by == _NOW
        benchmark_calls.append(days)
        return {day: Bar(Decimal(100), 10, 10) for day in days}

    monkeypatch.setattr(concepts, "fetch_concept_history", history)
    monkeypatch.setattr(concepts, "load_index_bars", benchmark)

    start, end = _DAYS[-3], _DAYS[-1]
    prepared = concepts.prepare_concept_rotation(start, end, _CALENDAR, now=_NOW, pool=_POOL)
    results = [concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL, sources=prepared)[0]
               for day in _DAYS[-3:]]

    assert sorted(queried) == sorted((board.code, str(_DAYS[-23]), str(end)) for board in _POOL)
    assert benchmark_calls == [_DAYS[-23:]]
    assert all(result["status"] == "ready" for result in results)
    assert results[0]["trade_date"] == str(start)


def test_batch_retries_transient_problem_on_same_concept_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """同源暂时超时重试一次，配置缺失等确定性错误保留原原因。"""
    board, unconfigured = _POOL[:2]
    calls: list[str] = []
    target = _DAYS[-2]

    def history(*, code: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(code)
        if code == unconfigured.code:
            return {"reason_code": "deepseek_fetch_not_configured"}
        if calls.count(code) == 1:
            return {"reason_code": "source_timeout"}
        return {"data": {"daily": [{"date": target.isoformat(), "close": 100, "amount": 10}]}}

    monkeypatch.setattr(concepts, "fetch_concept_history", history)
    monkeypatch.setattr(concepts, "load_index_bars", lambda *_, **__: {})

    prepared = concepts.prepare_concept_rotation(target, target, _CALENDAR, now=_NOW, pool=(board, unconfigured))

    assert calls.count(board.code) == 2 and calls.count(unconfigured.code) == 1
    assert prepared.histories[board.code].closes[target] == 100
    assert prepared.histories[unconfigured.code].source_reason == "deepseek_fetch_not_configured"


def test_batch_selected_windows_fetch_only_required_history_and_members(monkeypatch: pytest.MonkeyPatch) -> None:
    target = _DAYS[-1]
    now = datetime.combine(target, _NOW.timetz())
    queried: list[tuple[str, int]] = []

    def history(*, start_date: str, count: int, **kwargs: Any) -> dict[str, Any]:
        queried.append((start_date, count))
        return {"data": {"daily": [{"date": target.isoformat(), "close": 100, "amount": 10}]}}

    monkeypatch.setattr(concepts, "fetch_concept_history", history)
    monkeypatch.setattr(concepts, "load_index_bars", lambda *_, **__: {})
    monkeypatch.setattr(concepts, "read_concept_close_members", lambda *_, **__: pytest.fail("未选 1 日窗口"))

    prepared = concepts.prepare_concept_rotation(target, target, _CALENDAR, now=now, pool=_POOL[:1], windows=(3,))

    assert prepared.days == _DAYS[-10:]
    assert queried == [(str(_DAYS[-10]), 10)]
    assert not prepared.close_members


def test_concept_returns_rank_ties_and_historical_members_are_explicit() -> None:
    """指数收益按同行情源收盘价计算，并列保留，历史没有成员证据仍可出价格排行。"""
    day = _DAYS[-1]

    payload, evidence, fingerprint = concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL, sources=_sources())

    assert payload["status"] == "ready"
    assert payload["coverage"]["window_counts"] == dict.fromkeys(("1", "3", "5", "10", "20"), 3)
    assert payload["coverage"]["member_snapshot_count"] == 0
    rows = payload["boards"]
    first = rows["concept-BK0989"]
    assert [row["windows"]["5"]["rank"] for row in rows.values()] == [1, 1, 3]
    expected = 5 / (100 + len(_DAYS) - 6) * 100
    assert first["windows"]["5"]["return_pct"] == pytest.approx(expected)
    assert first["windows"]["5"]["excess_pp"] == pytest.approx(expected)
    assert first["windows"]["5"]["breadth_pct"] is None and first["concentration_pct"] is None
    assert first["windows"]["5"]["breadth_reason_code"] == "concept_members_unverified"
    assert first["amount_vs_avg5_pct"] == 100
    assert len(evidence["concept-BK0989"]["windows"]["20"]["index_closes"]) == 21
    assert len(fingerprint) == 64


def test_missing_interior_bar_limits_only_long_window_and_pool_change_disables_rank_change() -> None:
    """缺失的中间收盘价不可用端点跳过，比较池不同也不能确认名次变动。"""
    sources = _sources()
    history = sources.histories["BK0989"]
    missing_date = _DAYS[-17]
    sources.histories["BK0989"] = replace(history, closes={day: value for day, value in history.closes.items() if day != missing_date})
    old_pools = {day: _POOL[:2] for day in _DAYS[-5:-1]}

    payload, evidence, _ = concepts.build_concept_rotation(_DAYS[-1], _CALENDAR, now=_NOW, pool=_POOL,
                                                           sources=sources, pool_history=old_pools)

    first = payload["boards"]["concept-BK0989"]
    assert payload["status"] == "partial" and payload["window_status"]["10"]["status"] == "ready"
    assert payload["coverage"]["window_counts"]["20"] == 2
    assert first["windows"]["20"]["rank"] is None and first["windows"]["20"]["return_pct"] is None
    assert first["windows"]["20"]["reason_code"] == "missing_dates"
    assert evidence["concept-BK0989"]["windows"]["20"]["missing_dates"] == [str(missing_date)]
    assert first["rank_history"][-1]["rank_change"] is None


def test_concept_only_rebuilds_requested_window_and_marks_repairable_interior_gap() -> None:
    day = _DAYS[-1]
    missing = _DAYS[-11]
    sources = _sources()
    history = sources.histories["BK0989"]
    sources.histories["BK0989"] = replace(history, closes={d: close for d, close in history.closes.items() if d != missing})
    full, full_evidence, _ = concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL, sources=sources)

    payload, evidence, _ = concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL,
                                                          sources=sources, windows=(10,))

    board = payload["boards"]["concept-BK0989"]
    assert set(payload["window_status"]) == set(payload["coverage"]["window_counts"]) == {"10"}
    assert set(board["windows"]) == set(evidence["concept-BK0989"]["windows"]) == {"10"}
    assert board["windows"]["10"] == full["boards"]["concept-BK0989"]["windows"]["10"]
    assert board["rank_history"] == full["boards"]["concept-BK0989"]["rank_history"]
    assert evidence["concept-BK0989"]["windows"]["10"] == full_evidence["concept-BK0989"]["windows"]["10"]
    diag = payload["window_status"]["10"]["diagnostics"]
    assert diag["missing_concept_dates"] == {"BK0989": [str(missing)]}
    assert diag["concept_names"]["BK0989"] == "储能概念"
    assert diag["missing_dates"] == [str(missing)]
    assert diag["retryable"] is True


def test_concept_early_unpublished_close_dates_remain_visible_without_automatic_retry() -> None:
    day = _DAYS[-1]
    sources = _sources()
    history = sources.histories["BK0989"]
    start = _DAYS[-8]
    sources.histories["BK0989"] = replace(history, closes={d: close for d, close in history.closes.items() if d >= start})

    payload, _, _ = concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL,
                                                    sources=sources, windows=(10,))

    diagnostics = payload["window_status"]["10"]["diagnostics"]
    assert diagnostics["missing_concept_dates"] == {"BK0989": list(map(str, _DAYS[-11:-8]))}
    assert diagnostics["source_history_start"] == {"BK0989": str(start)}
    assert diagnostics["retryable"] is False


def test_only_same_day_frozen_member_snapshot_supports_historical_breadth() -> None:
    """冻结成份证据仅对其原交易日有效，源快照可复用，其他窗口保留缺口。"""
    day = _DAYS[-1]
    snapshot = {"member_quote_date": str(day), "member_count": 2, "dated_member_count": 2,
                "close_members": [{"code": "000001.SZ", "name": "甲", "change_pct": 1, "price": 10, "amount": 15,
                                   "as_of": f"{day}T15:00:00+08:00"},
                                  {"code": "000002.SZ", "name": "乙", "change_pct": -1, "price": 10, "amount": 5,
                                   "as_of": f"{day}T15:00:00+08:00"}]}
    sources = _sources()

    payload, evidence, digest = concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL, sources=sources,
                                                               frozen_members={"BK0989": snapshot})
    prior, _, _ = concepts.build_concept_rotation(_DAYS[-2], _CALENDAR, now=_NOW, pool=_POOL, sources=sources,
                                                 frozen_members={"BK0989": snapshot})
    same_from_archive = concepts.build_concept_rotation(day, _CALENDAR, now=_NOW, pool=_POOL, sources=sources,
                                                      frozen_members={"BK0989": evidence["concept-BK0989"]["member_snapshot"]})

    first = payload["boards"]["concept-BK0989"]
    assert first["windows"]["1"]["breadth_pct"] == 50 and first["concentration_pct"] == 100
    assert first["windows"]["5"]["breadth_reason_code"] == "concept_window_members_unverified"
    assert prior["boards"]["concept-BK0989"]["windows"]["1"]["breadth_pct"] is None
    assert same_from_archive[2] == digest
