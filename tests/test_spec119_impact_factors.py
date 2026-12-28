"""Spec 119 市场证据和研究的确定性契约。"""

from datetime import date, datetime, timedelta

import pytest

from client.services.factor_research import factor_values, cross_section, evaluate_day
from client.services.impact_market import resolve_observation
from client.services.impact_news import archive_coverage, parse_telegraph
from client.services.report_dates import BEIJING

MONDAY = date(2026, 11, 30)
DAYS = (MONDAY, date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4))


def stamp(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 4, hour, minute, second, tzinfo=BEIJING)


def html(rows: list[dict]) -> str:
    import json

    return "__NEXT_DATA__ = " + json.dumps({"props": {"initialState": {"roll_data": rows}}})


def test_news_identity_and_time_are_explicit() -> None:
    event = stamp(10, 22)
    rows = [
        {"ctime": event.timestamp(), "title": "原文补回编号", "shareurl": "https://www.cls.cn/detail/123"},
        {"id": 124, "ctime": event.timestamp(), "title": "编号冲突", "shareurl": "https://www.cls.cn/detail/125"},
        {"id": 126, "ctime": (event + timedelta(hours=1)).timestamp(), "title": "未来条目"},
    ]
    captured = parse_telegraph(html(rows), stamp(10, 25))
    assert [item["news_id"] for item in captured.items] == ["cls:123"]
    assert captured.items[0]["published_at"] == event
    assert captured.gaps == (event,)


def test_missing_scan_cannot_be_recovered_by_overlapping_headlines() -> None:
    first = {"slot_at": stamp(10, 0), "observed_at": stamp(10, 0, 2), "status": "ready",
             "head_id": "12", "prior_seen": False, "covered_from": stamp(9, 43), "identity_gaps": ()}
    failed = {"slot_at": stamp(10, 5), "observed_at": stamp(10, 5, 1), "status": "unavailable",
              "head_id": None, "prior_seen": False, "covered_from": None, "identity_gaps": ()}
    recovered = {**first, "slot_at": stamp(10, 10), "observed_at": stamp(10, 10, 1),
                 "head_id": "14", "prior_seen": True}
    result = archive_coverage([first, failed, recovered], stamp(9, 59), stamp(10, 11))
    assert result["complete"] is False
    assert result["segments"][-1][0] == stamp(10, 10, 1)


def test_default_rest_day_and_explicit_history_have_different_schedules() -> None:
    now = datetime(2026, 12, 5, 11, 0, tzinfo=BEIJING)
    market = resolve_observation(DAYS, now=now)
    historic = resolve_observation(DAYS, date_filter="2026-12-04", now=now)
    pinned = resolve_observation(DAYS, known_at="2026-12-04T14:18:00+08:00", now=now)
    assert market.trade_date == historic.trade_date == DAYS[-1]
    assert market.current_schedule and not historic.current_schedule
    assert pinned.mode == "intraday" and not pinned.current_schedule
    with pytest.raises(ValueError):
        resolve_observation(DAYS, date_filter="2026-12-08", now=now)


def test_factor_sign_and_window() -> None:
    momentum, low_vol = factor_values([10.0 + step * 0.5 for step in range(21)])
    assert momentum == pytest.approx(1.0)
    assert low_vol < 0
    with pytest.raises(ValueError):
        factor_values([1.0] * 20)


def test_average_ties_are_not_split_or_refilled_after_filtering_labels() -> None:
    scores = cross_section({"F": 1.0, "E": 1.0, "D": 1.0, "C": 2.0, "B": 3.0, "A": 4.0})
    assert scores["F"]["group"] == scores["D"]["group"]
    assert not any(item["group"] == 1 for item in scores.values())
    evaluated = evaluate_day(scores, {code: float(i) for i, code in enumerate(scores)})
    assert evaluated["groups"][0]["return"] is None
    assert evaluated["spread"] is None
    assert evaluated["paired"] == 6


def test_archived_open_pair_reuses_the_exit_basis_for_both_prices() -> None:
    from client.services.factor_research_run import _adjusted

    trading = ("2026-11-19", "2026-11-23")
    bars = {trading[0]: [10, 10, 10, 10, 800, 8_000],
            trading[1]: [9, 9, 9, 9, 800, 7_200]}
    actions = [{"category": 1, "year": 2026, "month": 11, "day": 20, "fenhong": 10,
                "peigu": 0, "songzhuangu": 0, "peigujia": 0},
               {"category": 1, "year": 2026, "month": 11, "day": 24, "fenhong": 100,
                "peigu": 0, "songzhuangu": 0, "peigujia": 0}]
    before, after = _adjusted(trading, bars, actions, opening=True)
    assert (before, after) == (9.0, 9.0)
    assert after / before - 1 == 0


def test_ipo_date_participates_only_after_verified_listing() -> None:
    from client.services.factor_research_run import _candidate

    source = {"kind": "a_share", "listed_on": "2026-12-02", "first_bar": "2026-11-30",
              "last_bar": "2026-12-04", "bars": {"2026-11-30": []}, "inventory": {}}
    assert _candidate(source, "2026-11-30") == (None, "outside_listing")
    assert _candidate(source, "2026-12-02") == ("tdx_history_bounds", None)


def test_telegraph_revision_preserves_archive_cutoff() -> None:
    from client.services.db_pool import execute_write
    from client.services.impact_news import Telegraph
    from client.services.impact_news_archive import _write_scan, read_impact_news
    from client.services.impact_storage import naive

    day = stamp(8, 30).replace(year=2024, month=1, day=8)
    first = day + timedelta(seconds=5)
    next_point = day + timedelta(minutes=5)
    next_read = next_point + timedelta(seconds=5)
    item = {"news_id": "cls:9700000000000001", "title": "测试首见",
            "body": "测试归档", "published_at": day - timedelta(minutes=3),
            "url": "https://www.cls.cn/detail/9700000000000001", "labels": {}}
    try:
        assert _write_scan(day, first, Telegraph([item], ()), None)["status"] == "ready"
        revised = {**item, "labels": {"tags": ["主题"]}}
        assert _write_scan(next_point, next_read, Telegraph([revised], ()), None)["prior_seen"]
        assert _write_scan(day, first, Telegraph([item], ()), None)["status"] == "recorded"
        original = read_impact_news(day.date(), first)["items"][0]
        latest = read_impact_news(day.date(), next_read)["items"][0]
        assert original["labels"] == {} and latest["labels"] == {"tags": ["主题"]}
        assert original["first_seen_at"] == latest["first_seen_at"] == first.isoformat()
        assert latest["labels_visible_at"] == next_read.isoformat()
    finally:
        execute_write("DELETE FROM impact_news_labels WHERE news_id=%s", (item["news_id"],))
        execute_write("DELETE FROM impact_news_item WHERE news_id=%s", (item["news_id"],))
        execute_write("DELETE FROM impact_news_scan WHERE slot_at IN (%s,%s)", (naive(day), naive(next_point)))


def test_schedule_withdrawal_respects_historical_cutoff() -> None:
    from client.services.db_pool import execute_write, get_conn, transaction
    from client.services.impact_schedule import CALENDAR_URL, read_impact_schedule, save_schedule_days
    from client.services.impact_storage import ensure_impact_storage
    from client.services.impact_market import Observation

    observed = stamp(9, 1).replace(year=2024, month=1, day=8)
    day = observed.date()
    later = observed + timedelta(minutes=20)
    row = {"event_date": str(day), "source_event_id": "spec119_test_release", "title": "测试经济指标",
           "event_time": "16:00", "country": "美国", "previous_value": "0", "forecast_value": "1%"}
    ensure_impact_storage()
    try:
        with transaction(get_conn()) as cur:
            save_schedule_days(cur, "baidu_economic", CALENDAR_URL, (day,), [row], observed)
            save_schedule_days(cur, "baidu_economic", CALENDAR_URL, (day,), [], later)
        before = read_impact_schedule(Observation(day, "intraday", observed, False, day))
        after = read_impact_schedule(Observation(day, "intraday", later, False, day))
        assert len(before["events"]) == 1 and not after["events"]
        event = before["events"][0]
        assert event["previous_value"] == "0" and event["value_visible_at"]["previous_value"] == observed.isoformat()
    finally:
        execute_write("DELETE FROM impact_schedule_day WHERE source=%s AND event_date=%s", ("baidu_economic", day))


def test_factor_request_keeps_old_baseline_and_canonicalizes_new_factors() -> None:
    from client.services.factor_research_inputs import normalize_research_request

    dates = {"start_date": "2026-09-21", "end_date": "2026-11-19", "out_of_sample_start": "2026-10-28"}

    assert normalize_research_request({**dates, "factor_keys": ["low_vol_20d", "momentum_20d"]}) == dates
    assert normalize_research_request({**dates, "factor_keys": ["rsi_14d", "reversal_5d", "momentum_20d"]}) == {
        **dates, "factor_keys": ["momentum_20d", "reversal_5d", "rsi_14d"],
    }
    for invalid in ([], None, "rsi_14d", ["unknown"], ["rsi_14d", "rsi_14d"]):
        with pytest.raises(ValueError, match="因子"):
            normalize_research_request({**dates, "factor_keys": invalid})


def test_catalog_calculates_distinct_factors_and_preserves_missing_amount() -> None:
    from client.services.factor_research import selected_factor_values

    closes = [10.0 + index for index in range(21)]
    amounts = [10.0] * 16 + [20.0] * 5
    values = selected_factor_values(
        ("momentum_20d", "reversal_5d", "amount_ratio_5_20d", "average_amount_20d", "rsi_14d"),
        closes, amounts=amounts,
    )

    assert values == pytest.approx({
        "momentum_20d": 2.0, "reversal_5d": -0.2, "amount_ratio_5_20d": 1.6,
        "average_amount_20d": 12.5, "rsi_14d": 100.0,
    })
    amounts[-1] = None
    assert selected_factor_values(
        ("momentum_20d", "amount_ratio_5_20d", "average_amount_20d"), closes, amounts=amounts,
    ) == {"momentum_20d": 2.0}


def test_factor_comparison_matches_securities_and_counts_valid_pairs() -> None:
    from client.services.factor_research import compare_factors

    left = {str(index): {"z_score": index} for index in range(6)}
    right = {str(index): {"z_score": -index} for index in range(1, 7)}

    assert compare_factors({"left": left, "right": right}) == [
        {"left": "left", "right": "right", "paired": 5, "rank_correlation": -1.0},
    ]
    right.pop("5")
    assert compare_factors({"left": left, "right": right})[0]["rank_correlation"] is None



def test_live_catalog_preserves_archived_factor_definitions() -> None:
    from flask import Flask
    from client.app.market_api import market_bp
    from client.services.factor_research import LEGACY_FACTOR_KEYS, factor_definitions

    frozen = factor_definitions()
    app = Flask(__name__)
    app.register_blueprint(market_bp)
    with app.test_client() as client:
        response = client.get("/impact-factors/research/factors")

    factors = response.get_json()["data"]["factors"]
    assert [row["key"] for row in factors] == [row["key"] for row in frozen]
    assert len(factors) == 17
    assert {row["key"] for row in factors if row["recommended"]} == {"low_natr_14d"}
    assert sum(row["recommended"] for row in factor_definitions(LEGACY_FACTOR_KEYS)) == 5
    assert factor_definitions() == frozen


def test_report_action_uses_read_archive_and_the_requested_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.app.role_agents import role_tool_names
    from client.services import factor_research_run as research
    from client.services.factor_research import FACTOR_KEYS, summarize_days
    from client.tools import manager
    from client.tools.turn_calls import local_read_arguments

    run_id = "1" * 32
    run_dates = {"start_date": "2026-08-03", "end_date": "2026-09-21", "out_of_sample_start": "2026-08-28"}
    aggregate = summarize_days([{"paired": 30, "rank_ic": 0.1, "spread": 0.02, "groups": [
        {"count": 6, "return": index * 0.005} for index in range(5)
    ]}])
    metrics = [
        {"factor_key": key, "holding_days": horizon, "segment": segment, "status": "partial",
         "boundary_days": 2 if segment == "early" else 0, **aggregate}
        for key in FACTOR_KEYS for horizon in (1, 5, 10) for segment in ("early", "out_of_sample")
    ]
    archive = {"run_id": run_id, "status": "partial", "parameters": {
        **run_dates, "factor_keys": FACTOR_KEYS, "formula_version": "dual_factor_v1",
    }, "metrics": metrics, "coverage": {"signal_days": 10}, "daily": [
        {"exclusions": {"zero_volume": 2}, "label_gaps": {"5": {"bar_missing_or_invalid": 3}}}
    ], "captured_at": "2026-09-30T17:00:00+08:00", "input_version": "a" * 64,
        "evidence_link": f"/impact-factors?view=research&run_id={run_id}"}
    reads: list[tuple[str, str]] = []

    def read(identifier: str, *, report_scope: str = "latest_available") -> dict:
        reads.append((identifier, report_scope))
        return archive if identifier in {"", run_id} else {
            "run_id": identifier, "status": "no_report", "reason": "没有可读的研究报告",
        }

    monkeypatch.setattr(research, "read_research", read)
    tool = "get_factor_research_report"
    properties = manager.get_info(tool)["args"]["properties"]
    assert set(properties) == {"run_id", "factor_key", "holding_days", "report_scope", "include_groups"}
    assert properties["include_groups"]["type"] == "boolean"
    assert properties["holding_days"]["type"] == "integer"
    assert tool in role_tool_names("charles-data")
    assert local_read_arguments(tool, {}) == {}

    queried = manager.call_for_agent(tool, run_id=run_id, factor_key="low_vol_20d", holding_days=5)
    data = queried["data"]
    assert queried["freshness"]["status"] == "historical"
    assert data["run_id"] == run_id and data["evidence_link"] == archive["evidence_link"]
    assert data["label_gaps"] == {"5": {"bar_missing_or_invalid": 3}}
    assert data["exclusions"] == {"zero_volume": 2}
    assert data["overlapping_holding_days"] == [5]
    rows = [dict(zip(data["metric_columns"], row)) for row in data["metrics"]["low_vol_20d"]]
    assert set(data["metrics"]) == {"low_vol_20d"}
    assert {(row["holding_days"], row["segment"], row["ic_mean"], row["paired"]) for row in rows} == {
        (5, "early", 0.1, 30), (5, "out_of_sample", 0.1, 30),
    }
    assert rows[1]["group_returns"] == [0, 0.005, 0.01, 0.015, 0.02]

    overview = manager.call(tool)["data"]
    assert set(overview["metrics"]) == set(FACTOR_KEYS)
    assert overview["segments"] == ["out_of_sample"] and "group_returns" not in overview["metric_columns"]
    assert all(len(values) == 3 for values in overview["metrics"].values())

    overview_5d = manager.call(tool, holding_days=5)["data"]
    assert "group_returns" not in overview_5d["metric_columns"]
    assert all(len(values) == 1 for values in overview_5d["metrics"].values())

    by_horizon = manager.call(tool, run_id=run_id, holding_days=5, include_groups=True)["data"]
    assert by_horizon["segments"] == ["out_of_sample"] and by_horizon["metric_columns"][-1] == "group_returns"
    assert all(len(values) == 1 for values in by_horizon["metrics"].values())
    latest = manager.call(tool, report_scope="latest_run", factor_key="low_vol_20d", include_groups=False)["data"]
    assert latest["run_id"] == run_id and "group_returns" not in latest["metric_columns"]
    missing = manager.call(tool, run_id=run_id, factor_key="low_natr_14d")["data"]
    assert missing["reason_code"] == "factor_not_in_report" and "metrics" not in missing
    assert manager.call(tool, run_id="2" * 32)["data"]["status"] == "no_report"

    assert manager.call(tool, holding_days=3)["reason_code"] == "factor_research_invalid_query"
    assert manager.call(tool, holding_days=True)["reason_code"] == "factor_research_invalid_query"
    assert manager.call(tool, include_groups=True)["reason_code"] == "factor_research_invalid_query"
    assert manager.call(tool, include_groups="true")["reason_code"] == "factor_research_invalid_query"
    assert reads == [(run_id, "latest_available"), ("", "full_catalog"), ("", "full_catalog"),
                     (run_id, "full_catalog"), ("", "latest_run"), (run_id, "latest_available"),
                     ("2" * 32, "full_catalog")]


def test_full_catalog_latest_run_and_exact_report_use_distinct_archives(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime
    import json
    from typing import Any

    from client.services import factor_research_run as research
    from client.services.db_pool import get_conn, rows_as_dicts
    from client.services.factor_research import FACTOR_CATALOG
    from client.services.impact_storage import FACTOR_RUN

    keys = tuple(factor.key for factor in FACTOR_CATALOG)
    full_size = len(keys)
    complete, full_partial, incomplete, narrow, alias, ongoing = (f"{i:032x}" for i in range(1, 7))
    base = datetime(2026, 12, 1, 9)
    connection = get_conn()
    try:
        with connection.cursor() as cursor:
            cursor.execute(FACTOR_RUN.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMPORARY TABLE", 1))

            def query(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
                cursor.execute(sql, params)
                return rows_as_dicts(cursor)

            def add(identifier: str, order: int, status: str, selected: tuple[str, ...],
                    *, reusable: str | None = None, valid: int = full_size) -> None:
                stamp = base + timedelta(minutes=order)
                params = json.dumps({"factor_keys": selected})
                payload = None
                archived_at = None if status == "running" else stamp + timedelta(minutes=1)
                if archived_at and not reusable:
                    payload = json.dumps({"run_id": identifier, "status": status, "metrics": [
                        {"factor_key": key, "segment": "out_of_sample", "status": "partial" if pos < valid else "no_metrics"}
                        for pos, key in enumerate(selected)
                    ]})
                cursor.execute(
                    "INSERT INTO impact_factor_run "
                    "(run_id,request_key,reused_run_id,status,params_json,started_at,heartbeat_at,archived_at,report_json) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (identifier, identifier * 2, reusable, status, params, stamp, stamp, archived_at, payload),
                )

            monkeypatch.setattr(research, "execute_query", query)
            add(narrow, 4, "ready", keys[:1])
            add(incomplete, 3, "partial", keys, valid=full_size - 1)
            assert research.read_research(report_scope="full_catalog")["status"] == "no_report"

            add(complete, 1, "ready", keys)
            add(full_partial, 2, "partial", keys)
            assert research.read_research()["run_id"] == narrow
            assert research.read_research(report_scope="full_catalog")["run_id"] == full_partial
            assert research.read_research(complete, report_scope="latest_run")["run_id"] == complete
            assert research.read_research(narrow, report_scope="full_catalog")["run_id"] == narrow

            add(alias, 5, "ready", keys[:1], reusable=narrow)
            latest = research.read_research(report_scope="latest_run")
            assert (latest["run_id"], latest["task_run_id"]) == (narrow, alias)
            assert latest["evidence_link"].endswith(narrow)

            add(ongoing, 6, "running", keys[:1])
            latest = research.read_research(report_scope="latest_run")
            assert (latest["run_id"], latest["status"]) == (ongoing, "running")
            cursor.execute("UPDATE impact_factor_run SET status='failed',error='行情缺失' WHERE run_id=%s", (ongoing,))
            failed = research.read_research(report_scope="latest_run")
            assert (failed["run_id"], failed["status"], failed["reason"]) == (ongoing, "failed", "行情缺失")
            assert research.read_research(report_scope="full_catalog")["run_id"] == full_partial
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TEMPORARY TABLE IF EXISTS impact_factor_run")
        connection.close()
