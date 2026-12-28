"""Spec 112：共享分析的数值、可比性和缺数验收。"""
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from client.services.report_analysis import (
    AnalysisInput, Bar, Position, PositionSnapshot, PriceProof, analyze, analyze_review, compare_relative,
)
from client.services.report_dates import BEIJING, resolve_report_date, session_coverage
from client.services.report_positions import load_position_snapshot, save_position_snapshot, snapshot_from_response
from client.services.trading_calendar import VERIFIED_SOURCE, TradingCalendar, VerifiedTradingDays

pytestmark = pytest.mark.unit

DAYS = tuple(date(2026, 9, 1) + timedelta(days=i) for i in range(45)
             if (date(2026, 9, 1) + timedelta(days=i)).weekday() < 5)
T, PREVIOUS = DAYS[-1], DAYS[-2]
STAMP = datetime.combine(T, datetime.min.time(), BEIJING)
CODES = tuple(f"600{i:03d}.SH" for i in range(10))
A = CODES[0]


def data() -> AnalysisInput:
    """构造可手算且同批可比的一个行业。"""
    def series(prior: str, today: str) -> dict[date, Bar]:
        bars = {day: Bar(Decimal("100"), 500, 100 if day != T else 120) for day in DAYS}
        bars[PREVIOUS] = Bar(Decimal(prior), 500, 100)
        bars[T] = Bar(Decimal(today), 500, 120)
        return bars

    stocks = {code: series("105", "102.795") for code in CODES}
    stocks[A] = series("101", "97.566")
    indices = series("102", "101.388")
    proofs = {code: [PriceProof(STAMP, {day: bar.close for day, bar in bars.items()})]
              for code, bars in stocks.items()}
    return AnalysisInput(DAYS, stocks, indices, dict.fromkeys(CODES, "食品"), proofs,
                         dict.fromkeys(DAYS, len(stocks)))


def test_shared_market_industry_and_position_metrics() -> None:
    inputs = data()
    snapshot = PositionSnapshot(STAMP, "QMT", (
        Position(A, 100, Decimal("25")), Position(CODES[1], 100, Decimal("75")),
        Position("510300.SH", 100, Decimal("1000")),
    ))

    previous = analyze(inputs, PREVIOUS, snapshot=snapshot)
    current = analyze(inputs, T, snapshot=snapshot)

    assert previous.market["r5"].value == Decimal("2")
    assert previous.industries["食品"]["r5"].value == Decimal("4.6")
    assert previous.industries["食品"]["relative5"].value == Decimal("2.6")
    assert previous.stocks[A]["relative5"].value == Decimal("-4")
    assert previous.weights["stocks"][A] == pytest.approx(25)
    assert previous.weights["denominator"] == 100
    assert current.market["turnover_ratio"].value == Decimal("1.2")
    assert current.industries["食品"]["relative1"].value == Decimal("-1.63")
    assert current.stocks[A]["relative1"].value == Decimal("-1.3")
    assert compare_relative(inputs, previous.industries["食品"]["relative5"],
                            current.industries["食品"]["relative1"]).direction == "单日反向"
    assert compare_relative(inputs, previous.stocks[A]["relative5"],
                            current.stocks[A]["relative1"]).direction == "单日同向"
    assert compare_relative(inputs, previous.industries["食品"]["relative5"],
                            current.industries["食品"]["relative5"]).direction is None
    review = analyze_review(inputs, T, snapshot=snapshot)
    assert review["baseline_as_of"] == str(PREVIOUS)
    assert review["stock_changes"][A]["baseline"] == previous.stocks[A]["relative5"].public()
    assert review["stock_changes"][A]["daily_comparison"]["direction"] == "单日同向"


def test_historic_window_does_not_read_future_or_need_longer_lookback() -> None:
    original = data()
    selected = DAYS[-6:]
    inputs = AnalysisInput(selected, original.stocks, original.index, original.industry,
                           original.proofs, original.counts)

    baseline = analyze(inputs, PREVIOUS, codes=(A,))
    latest = analyze(inputs, T, codes=(A,))

    assert baseline.stocks[A]["r5"].reason == "calendar_unverified"
    assert latest.stocks[A]["r5"].value is not None
    assert latest.stocks[A]["r20"].reason == "calendar_unverified"
    assert baseline.stocks[A]["r1"].dates[-1] == PREVIOUS


def test_price_changes_and_split_batches_cannot_prove_a_window() -> None:
    inputs = data()
    inputs.proofs[A] = [PriceProof(STAMP, {day: inputs.stocks[A][day].close for day in DAYS[-6:-1]}),
                        PriceProof(STAMP, {day: inputs.stocks[A][day].close for day in DAYS[-2:]})]

    report = analyze(inputs, T, codes=(A,))
    assert report.stocks[A]["r1"].value == Decimal("-3.4")
    assert report.stocks[A]["r5"].reason == "price_unverified"
    assert report.stocks[A]["r20"].reason == "price_unverified"
    inputs.stocks[A][PREVIOUS] = Bar(Decimal("103"), 500, 100)
    assert analyze(inputs, T, codes=(A,)).stocks[A]["r1"].reason == "price_unverified"


def test_sample_sets_and_common_adjustment_basis_gate_comparison() -> None:
    inputs = data()
    for code in CODES:
        closes = inputs.proofs[code][0].closes
        inputs.proofs[code] = [PriceProof(STAMP, {day: closes[day] for day in DAYS[:-1]}),
                               PriceProof(STAMP, {day: closes[day] for day in DAYS[-6:]})]
    baseline = analyze(inputs, PREVIOUS).industries["食品"]["relative5"]
    current = analyze(inputs, T).industries["食品"]["relative1"]
    assert compare_relative(inputs, baseline, current).reason == "price_unverified"

    inputs.stocks[CODES[-1]].pop(T)
    current = analyze(inputs, T).industries["食品"]["relative1"]
    assert current.value is not None and not current.representative
    assert compare_relative(inputs, baseline, current).reason == "sample_changed"


def test_breadth_and_amount_have_distinct_samples() -> None:
    inputs = data()
    new = "600100.SH"
    inputs.stocks[new] = {T: Bar(Decimal(5), 100, 800)}
    inputs.stocks["510300.SH"] = {T: Bar(Decimal(5), 100, 900)}
    inputs.stocks["000300.SH"] = {T: Bar(Decimal(5), 100, 900)}
    inputs.stocks[A][T] = Bar(Decimal("101"), 500, None)
    inputs.proofs[A] = [PriceProof(STAMP, {PREVIOUS: Decimal("101"), T: Decimal("101")})]
    inputs.stocks[CODES[1]][T] = Bar(Decimal("105"), 0, None)
    inputs.counts[T] += 1

    market = analyze(inputs, T).market
    assert market["breadth"][-1].valid == 9
    assert market["breadth"][-1].value == 0
    assert not market["breadth"][-1].representative
    assert market["amount"].value == 1760
    assert market["turnover_ratio"].reason == "insufficient_sample"


def test_peers_exclude_stock_and_missing_index_does_not_erase_industry() -> None:
    inputs = data()
    for code in CODES[5:]:
        inputs.industry.pop(code)
    inputs.index.pop(DAYS[-6])

    report = analyze(inputs, T, codes=(A,))

    assert report.market["r1"].value == Decimal("-0.6")
    assert report.market["r5"].reason == "missing_dates"
    assert report.industries["食品"]["r5"].value is not None
    assert report.industries["食品"]["relative5"].value is None
    assert report.stocks[A]["relative1"].reason == "insufficient_sample"


@pytest.mark.parametrize("position", [Position(A, 100, Decimal(0)), Position("999999.SZ", 100, Decimal(10))])
def test_unverified_value_or_kind_invalidates_entire_denominator(position: Position) -> None:
    snapshot = PositionSnapshot(STAMP, "QMT", (Position(CODES[1], 100, Decimal(20)), position))
    assert analyze(data(), T, snapshot=snapshot).weights["denominator"] is None


def test_dates_do_not_trust_legacy_cache_or_skip_missing_session(monkeypatch: pytest.MonkeyPatch,
                                                               tmp_path: Path) -> None:
    cache = tmp_path / "calendar.json"
    cache.write_text('{"open_days":["2026-10-01"],"fetched_at":"2026-10-01T00:00:00"}', encoding="utf-8")
    monkeypatch.setattr("client.services.trading_calendar.CACHE_PATH", cache)
    calendar = TradingCalendar()
    assert not calendar.is_degraded(date(2026, 10, 1))
    with pytest.raises(ValueError, match="可信交易日历"):
        calendar.verified_days()

    monkeypatch.setattr(calendar, "_fetch_akshare", Mock(return_value=["2026-09-29", "2026-09-30", "2026-10-08"]))
    calendar.refresh()
    trusted = TradingCalendar().verified_days()
    day = date(2026, 10, 8)
    result = resolve_report_date(day, "brief", datetime(2026, 10, 8, 8, 45, tzinfo=BEIJING), trusted)
    assert result.market_as_of == date(2026, 9, 30)
    assert session_coverage(trusted.days, result.market_as_of, {date(2026, 9, 29): 100}).reason == "missing_dates"
    assert resolve_report_date(day, "brief", datetime(2026, 10, 8, 9, 30, tzinfo=BEIJING),
                               trusted).mode == "market_recalculation"
    with pytest.raises(ValueError, match="尚未收盘"):
        resolve_report_date(day, "review", datetime(2026, 10, 8, 14, 59, tzinfo=BEIJING), trusted)


def test_coverage_requires_exact_lookback_and_positive_baseline() -> None:
    trusted = VerifiedTradingDays(VERIFIED_SOURCE, DAYS)
    earlier = DAYS[-7]
    counts = {earlier: 200, T: 95, DAYS[-3]: 100}
    coverage = session_coverage(trusted.days, T, counts)
    assert coverage.ready and coverage.baseline == 100
    assert session_coverage(DAYS, T, {T: 100}).reason == "missing_baseline"
    assert session_coverage(DAYS, T, {T: 94, DAYS[-3]: 100}).reason == "insufficient_coverage"


def test_history_recalculation_freezes_date_and_reports_missing_previous(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import report_market_data as market

    inputs = data()
    load = Mock(return_value=inputs)
    monkeypatch.setattr(market, "load_analysis_input", load)
    trusted = VerifiedTradingDays(VERIFIED_SOURCE, DAYS)
    now = STAMP + timedelta(days=1)
    result = market.recalculate_brief_market(T, now, trusted)
    assert result["market_as_of"] == str(PREVIOUS)
    assert result["mode"] == "market_recalculation"
    assert result["analysis"]["market"]["r5"]["value"] == 2
    assert result["analysis"]["weights"]["status"] == "position_unverified"
    load.assert_called_once_with(DAYS[:-1])

    inputs.counts.pop(DAYS[-3])
    missing = market.recalculate_brief_market(T, now, trusted)
    assert missing["reason"] == "missing_previous"
    assert missing["analysis"] is None


def test_report_brief_freezes_public_evidence_on_the_previous_session(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import data_source, db_pool, morning_brief, report_brief

    started = STAMP.replace(hour=8, minute=45)
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, DAYS)
    positions = Mock(side_effect=AssertionError("晨报不能访问账户数据源"))
    private_query = Mock(side_effect=AssertionError("晨报不能读取个人计划"))
    market = Mock(return_value=data())
    rotation = Mock(return_value={"trade_date": str(PREVIOUS), "known_at": started.isoformat(), "status": "ready"})
    monkeypatch.setattr(report_brief, "get_calendar", Mock(return_value=Mock(verified_days=Mock(return_value=calendar))))
    monkeypatch.setattr(data_source.DataSourceManager, "get_active", positions)
    monkeypatch.setattr(db_pool, "execute_query", private_query)
    monkeypatch.setattr(report_brief, "_now", Mock(side_effect=[started, started + timedelta(seconds=5)]))
    monkeypatch.setattr(report_brief, "load_analysis_input", market)
    monkeypatch.setattr(report_brief, "read_brief_rotation", rotation)
    monkeypatch.setattr(morning_brief, "neutral_multifactor", Mock(return_value={}))

    result = report_brief.build_report_brief()

    assert result["trade_date"] == str(T) and result["market_as_of"] == str(PREVIOUS)
    assert result["market"]["r5"]["value"] == 2
    assert result["rotation"]["known_at"] == started.isoformat()
    assert result["generated_at"] == (started + timedelta(seconds=5)).isoformat()
    assert {"holdings", "plans", "weights", "positions_status"}.isdisjoint(result)
    rotation.assert_called_once_with(PREVIOUS, started)
    market.assert_called_once_with(DAYS[:-1], known_by=started)
    positions.assert_not_called()
    private_query.assert_not_called()


def test_report_brief_after_open_reads_only_historical_market(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import report_brief, report_market_data

    calendar = VerifiedTradingDays(VERIFIED_SOURCE, DAYS)
    now = STAMP.replace(hour=9, minute=30)
    rotation = Mock(return_value={"trade_date": str(PREVIOUS), "known_at": now.isoformat(), "status": "unavailable"})
    monkeypatch.setattr(report_brief, "get_calendar", Mock(return_value=Mock(verified_days=Mock(return_value=calendar))))
    monkeypatch.setattr(report_brief, "_now", Mock(return_value=now))
    monkeypatch.setattr(report_brief, "read_brief_archive", Mock(return_value=None))
    monkeypatch.setattr(report_brief, "read_brief_rotation", rotation)
    monkeypatch.setattr(report_market_data, "load_analysis_input", Mock(return_value=data()))

    report = report_brief.build_report_brief(T)

    assert report["mode"] == "market_recalculation" and report["market_as_of"] == str(PREVIOUS)
    assert report["market"]["r5"]["value"] == 2
    assert {"holdings", "plans_status", "picks"}.isdisjoint(report)
    assert report["rotation"]["status"] == "unavailable"
    rotation.assert_called_once_with(PREVIOUS, now)


def test_legacy_brief_reads_missing_rotation_without_rewriting_the_market_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import report_brief

    now = STAMP.replace(hour=15)
    archive = {"trade_date": str(T), "market_as_of": str(PREVIOUS), "market": {"source": "原市场快照"}, "archived": True}
    rotation = Mock(return_value={"trade_date": str(PREVIOUS), "status": "ready"})
    monkeypatch.setattr(report_brief, "_now", lambda: now)
    monkeypatch.setattr(report_brief, "get_calendar", Mock(return_value=Mock(verified_days=Mock(
        return_value=VerifiedTradingDays(VERIFIED_SOURCE, DAYS)))))
    monkeypatch.setattr(report_brief, "read_brief_archive", lambda day: archive)
    monkeypatch.setattr(report_brief, "read_brief_rotation", rotation)

    result = report_brief.build_report_brief(T)

    assert result["market"] == archive["market"]
    assert "rotation" not in archive and result["rotation"]["supplemented"] is True
    rotation.assert_called_once_with(PREVIOUS, now)


@pytest.mark.integration
def test_mysql_proofs_respect_as_of_and_price_changes() -> None:
    from client.services.db_pool import execute_write
    from client.services.report_evidence import load_proofs, save_proofs
    from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar

    code = "688998.SH"
    before = STAMP - timedelta(seconds=5)
    after = STAMP + timedelta(seconds=5)
    closes = {PREVIOUS: Decimal("10.25"), T: Decimal("11")}
    bars = {d: DailyBar(d, float(v), float(v), float(v), float(v), 1, 1000, 100) for d, v in closes.items()}
    save_proofs({code: AdjustedDailySeries(T, bars)}, after)
    newer = after + timedelta(seconds=1)
    save_proofs({code: AdjustedDailySeries(T, {T: bars[T]})}, newer)
    try:
        assert code not in load_proofs(PREVIOUS, T, codes=(code,), known_by=before)
        actual = load_proofs(PREVIOUS, T, codes=(code,), known_by=newer)
        assert actual[code] == [PriceProof(after, closes)]
        inputs = AnalysisInput(DAYS, {code: {day: Bar(close, 100, 100) for day, close in closes.items()}},
                               {}, {}, actual, {})
        assert analyze(inputs, T, codes=(code,)).stocks[code]["r1"].value > 0
        inputs.stocks[code][PREVIOUS] = Bar(Decimal("10.20"), 100, 100)
        assert analyze(inputs, T, codes=(code,)).stocks[code]["r1"].reason == "price_unverified"
    finally:
        execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s AND read_at IN (%s,%s)",
                      (code, after.replace(tzinfo=None), newer.replace(tzinfo=None)))


@pytest.mark.integration
def test_mysql_price_batch_window_keeps_visible_versions_and_observations(monkeypatch: pytest.MonkeyPatch) -> None:
    """同股同窗口按可见时间选版本，跨股同刻、相交窗口和逐次日线观测互不影响。"""
    from db_config import get_connection
    from client.services import report_evidence
    from client.services.db_pool import rows_as_dicts

    left, center, right = date(2001, 1, 8), date(2001, 1, 9), date(2001, 1, 10)
    a, b = "689991.SH", "689992.SH"
    cutoff = datetime(2001, 1, 10, 16, 0, 0, 123456, BEIJING)
    earlier, later = cutoff - timedelta(microseconds=1), cutoff + timedelta(microseconds=1)
    overlap = earlier - timedelta(seconds=1)

    def record(code: str, stamp: datetime, first: date, last: date, close: str, source: str = "tdx") -> tuple[Any, ...]:
        prices = {str(first): "10", str(last): close}
        bars = {str(last): [10, 11, 9, float(close), 100, 1000]}
        return code, stamp.replace(tzinfo=None), first, last, json.dumps(prices), json.dumps(bars), last, source

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        assert cur.fetchone()[0].lower() == "qtrader_test"
        cur.execute(report_evidence.CREATE_EVIDENCE)
        conn.begin()
        try:
            cur.executemany(
                "INSERT INTO report_price_evidence "
                "(stock_code,read_at,start_date,end_date,closes_json,bars_json,adjustment_date,data_source) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", [
                    record(a, later, left, right, "10.92"),
                    record(a, earlier, left, right, "10.01"),
                    record(a, cutoff, left, right, "10.125"),
                    record(b, cutoff, left, right, "10.77"),
                    record(a, overlap, center, right, "10.30"),
                    record(b, earlier, center, center, "10.37"),
                    record(b, overlap, left, center, "10.48", "legacy"),
                    record(a, overlap - timedelta(seconds=1), left - timedelta(days=1), left, "10.91"),
                    record(a, overlap - timedelta(seconds=2), right, right + timedelta(days=1), "10.94"),
                ],
            )

            def read(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
                cur.execute(sql, params)
                return rows_as_dicts(cur)

            monkeypatch.setattr(report_evidence, "execute_query", read)
            report = report_evidence.load_proofs(left, right, known_by=cutoff.astimezone(timezone.utc))
            selected = report_evidence.load_proofs(left, right, codes=(a,))
            observed = report_evidence.load_proofs(left, right, codes=(a, b), known_by=cutoff, include_bars=True)

            assert report[a] == [
                PriceProof(cutoff, {left: Decimal("10"), right: Decimal("10.125")}),
                PriceProof(overlap, {center: Decimal("10"), right: Decimal("10.30")}),
            ]
            assert report[b] == [PriceProof(cutoff, {left: Decimal("10"), right: Decimal("10.77")})]
            assert set(selected) == {a} and selected[a][0].read_at == later
            assert [proof.read_at for proof in observed[a]] == [cutoff, earlier, overlap]
            assert [proof.read_at for proof in observed[b]] == [cutoff, earlier]
            assert observed[b][1].adjustment_date == center
            assert observed[b][1].bars[center] == [10, 11, 9, 10.37, 100, 1000]
        finally:
            conn.rollback()


@pytest.mark.integration
def test_historical_position_snapshot_keeps_first_verified_result_including_empty() -> None:
    from client.services.db_pool import execute_write
    from client.services.report_positions import CREATE_POSITION_SNAPSHOT

    day = date(2001, 1, 15)
    read = datetime(2001, 1, 15, 15, 50, tzinfo=BEIJING)
    execute_write(CREATE_POSITION_SNAPSHOT)
    assert load_position_snapshot(day) is None
    with pytest.raises(ValueError, match="不可核验"):
        snapshot_from_response("A", {"positions": [], "count": 0}, read)
    empty = snapshot_from_response("A", {"positions": [], "count": 0, "complete": True}, read)
    occupied = snapshot_from_response("B", {"positions": [{"code": A, "volume": 100, "market_value": 1000}],
                                             "count": 1, "complete": True}, read + timedelta(minutes=4))

    with pytest.raises(ValueError, match="同日"):
        save_position_snapshot(day - timedelta(days=1), empty)
    try:
        assert save_position_snapshot(day, empty)
        assert not save_position_snapshot(day, occupied)
        assert load_position_snapshot(day) == empty
        assert load_position_snapshot(day + timedelta(days=1)) is None
    finally:
        execute_write("DELETE FROM review_position_daily WHERE trade_date=%s", (day,))
