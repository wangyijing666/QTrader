"""Agent 工具交付的源时点、失效处置及同轮复用回归。"""
import asyncio
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import pytest

from client.services.market_quote_time import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays
from client.tools import query_freshness as freshness
from client.tools.action_manager import ActionManager
from client.tools.turn_calls import TurnCalls


NOW = datetime(2026, 12, 3, 10, 0, tzinfo=BEIJING)


def test_large_action_keeps_source_time_in_model_planning(monkeypatch: pytest.MonkeyPatch) -> None:
    """五日分时转存附件后，角色仍能在规划输入中看见过期时点和重查动作。"""
    import agently
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager
    from client.app.role_agents import _ensure_framework_patches

    stamp = NOW - timedelta(minutes=10)
    monkeypatch.setattr(freshness, "now_beijing", lambda: NOW)

    def get_5day_intraday(code: str) -> dict[str, Any]:
        return {"data": {"code": code, "last_minute_at": stamp.isoformat(), "prices": list(range(12000))}}

    _ensure_framework_patches()
    manager = ActionManager()
    manager.register(get_5day_intraday)
    agent = agently.Agent()
    agent.action_func(manager.get_turn_action_func("get_5day_intraday"))

    record = asyncio.run(agent.action.async_execute_action("get_5day_intraday", {"code": "600519.SH"}))
    visible = ActionArtifactManager.to_model_visible_records([record])
    planning = ActionArtifactManager.to_model_planning_records(visible)[0]["result"]

    assert record["success"] and record["artifact_refs"] and planning["result_preview"] == {"omitted": True}
    state = planning["freshness"]
    assert state["status"] == "stale" and state["as_of"] == stamp.isoformat()
    assert state["checked_at"] == NOW.isoformat() and "重新查询" in state["next_action"]


@pytest.fixture(autouse=True)
def calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定已核验的交易日列表，包含周末前后的开闭市边界。"""
    days = tuple(date(2026, 11, 26) + timedelta(days=i) for i in range(16)
                 if (date(2026, 11, 26) + timedelta(days=i)).weekday() < 5)
    monkeypatch.setattr("client.services.trading_calendar.TradingCalendar.verified_days",
                        lambda self: VerifiedTradingDays(VERIFIED_SOURCE, days))


def checked(name: str, data: Any, *, args: dict[str, Any] | None = None,
            now: datetime = NOW) -> dict[str, Any]:
    return freshness.qualify(name, args or {}, {"data": data}, now=now)["freshness"]


@pytest.mark.parametrize(("stamp", "status"), [
    ("2026-12-03T09:59:30+08:00", "fresh"), ("2026-12-03T09:59:29+08:00", "stale"),
    ("2026-12-03T10:00:01+08:00", "unverified"), (None, "unverified"),
])
def test_quote_uses_exchange_stamp(stamp: str | None, status: str) -> None:
    result = checked("quote_snapshot", {"status": "live", "as_of": stamp, "source_updated_at": NOW.isoformat()})
    assert result["status"] == status
    if status != "fresh":
        assert result["next_action"]


def test_verified_close_qualifies_as_dated_session_evidence() -> None:
    """归档核验支持交易日精度，网页时间不会变成行情时点。"""
    result = checked("quote_snapshot", {"status": "verified_close", "as_of": None,
        "trade_date": "2026-12-03", "source_updated_at": "2026-12-03T16:14:53+08:00",
        "close_verification": {"trade_date": "2026-12-03"}}, now=NOW.replace(hour=18))

    assert result["status"] == "session_snapshot" and result["as_of"] == "2026-12-03"


@pytest.mark.parametrize("updated", [True, False])
def test_rechecks_only_one_stale_quote_with_same_turn_budget(updated: bool) -> None:
    """两次读取共用本轮调用预算，其余消费者复用同一结果。"""
    budget = TurnCalls(4)
    attempts: list[int] = []
    reasons: list[str] = []

    def read() -> dict[str, Any]:
        attempts.append(len(attempts) + 1)
        timestamp = NOW if updated and len(attempts) == 2 else NOW - timedelta(seconds=90)
        return {"data": {"last_price": 80.58}, "freshness": checked(
            "quote_snapshot", {"status": "live", "as_of": timestamp.isoformat()}, now=NOW)}

    args = {"requests": [{"symbols": ["002384.SZ"], "metrics": ["last_price"]}]}
    value, reused = budget.run("fin_base_stock_indicator_query", args, read, retry_transient=True, on_retry=reasons.append)
    assert not reused and attempts == [1, 2] and reasons == ["data_stale"]
    assert budget.remaining == 2 and value["freshness"]["status"] == ("fresh" if updated else "stale")


@pytest.mark.parametrize("last", ["2026-12-03", "2026-12-04"])
def test_public_stock_end_date_compared_with_the_requested_close(last: str) -> None:
    state = checked("get_public_stock_daily", {"dates": [last]}, args={"end_date": "2026-12-04"},
                    now=NOW.replace(day=5))
    assert state["as_of"] == last
    assert state["status"] == ("fresh" if last.endswith("04") else "stale")


def test_closed_session_and_resumption() -> None:
    lunch = NOW.replace(hour=12)
    quote = {"status": "market_closed", "as_of": "2026-12-03T11:30:00+08:00"}
    assert checked("quote_snapshot", quote, now=lunch)["status"] == "session_snapshot"
    assert checked("quote_snapshot", quote, now=lunch.replace(hour=13))["status"] == "stale"
    assert checked("quote_snapshot", {**quote, "as_of": "2026-12-02T15:00:00+08:00"}, now=lunch)["status"] == "stale"
    friday = {"status": "market_closed", "as_of": "2026-12-04T15:00:00+08:00"}
    assert checked("quote_snapshot", friday, now=NOW.replace(day=6))["status"] == "session_snapshot"


def test_minute_daily_and_requested_history() -> None:
    data = {"as_of": "2026-12-03T09:58:00+08:00"}
    assert checked("get_intraday_data", data)["status"] == "fresh"
    assert checked("get_intraday_data", data, now=NOW + timedelta(seconds=1))["status"] == "stale"
    bars = {"dates": ["2026-12-01", "2026-12-02"]}
    assert checked("daily_bars", bars)["status"] == "fresh"
    assert checked("daily_bars", bars, now=NOW.replace(hour=16))["status"] == "stale"
    old = {"as_of": "2026-11-30T15:00:00+08:00"}
    history = checked("get_intraday_data", old, args={"trade_date": "2026-11-30"})
    assert history["status"] == "historical" and history["as_of"] == old["as_of"]
    assert checked("get_intraday_data", old, args={"trade_date": "2026-12-01"})["status"] == "unverified"


def test_saved_and_requested_dates_do_not_certify_source() -> None:
    saved = {"overview": {"date_basis": "snapshot_saved", "as_of": "2026-12-03"}}
    assert checked("get_market_overview", saved)["status"] == "unverified"
    empty = {"status": "unavailable", "trade_date": "2026-12-01", "reason": "归档缺失"}
    result = checked("get_sector_rotation", empty, args={"trade_date": "2026-12-01"})
    assert result["status"] == "unverified" and result["as_of"] is None
    cutoff = {"as_of_date": "2026-12-01"}
    assert checked("query_plan_disclosures", {"disclosure_status": "empty"}, args=cutoff)["status"] == "historical"
    assert checked("query_plan_disclosures", {"disclosure_status": "empty"},
                   args={"as_of_date": "2026-12-04"})["status"] == "unverified"


def test_collection_dates_and_periods_are_independent() -> None:
    rows = [{"indicator": "cpi", "period": "2026-10", "fetched_at": NOW},
            {"indicator": "bond_cn_10y", "period": "2026-09-01", "fetched_at": NOW}]
    macro = checked("get_macro_indicators", rows)
    assert macro["status"] == "partial"
    assert macro["components"]["cpi"]["status"] == "fresh"
    assert macro["components"]["bond_cn_10y"]["status"] == "stale"
    assert checked("financial_records", [{"report_date": "2025-12-31"}])["status"] == "stale"
    assert checked("financial_records", [{"report_date": "2025-12-31"}],
                   args={"report_period": "2025-12-31"})["status"] == "historical"
    event = {"event_date": "2027-01-01", "verified_at": "2026-12-01 10:00:00"}
    assert checked("get_calendar_events", [event])["status"] == "stale"
    assert checked("get_catalyst_events", [event])["status"] == "fresh"
    assert checked("get_calendar_events", [{"event_date": "2027-01-01"}])["status"] == "unverified"


def test_month_in_progress_separates_fixing_from_unfinished_statistic() -> None:
    now = NOW.replace(day=24)
    rows = [{"indicator": indicator, "period": "2026-12", "fetched_at": now}
            for indicator in ("cpi", "lpr_1y")]
    parts = checked("get_macro_indicators", rows, now=now)["components"]
    assert parts["cpi"]["status"] == "unverified"
    assert parts["lpr_1y"]["status"] == "fresh"


def market_row(i: int, period: str, point: dict[str, Any], metric: str = "macd_dif") -> dict[str, Any]:
    """制作可分别变动行情时点和采集时点的回执。"""
    return {"request_index": i, "target": {"type": "stock", "code": "300750.SZ"},
            "metric": metric, "period": period, "status": "ok", "params": {}, "points": [point],
            "evidence": {"source": "QMT", "captured_at": NOW.isoformat()}}


def test_market_indicator_series_and_snapshot_are_qualified_individually() -> None:
    now = NOW.replace(minute=17)
    closed = {"as_of": NOW.isoformat(), "bar_end": NOW.isoformat(), "bar_state": "closed", "value": -3.5}
    snapshot = {"as_of": (now - timedelta(seconds=40)).isoformat(), "value": 102.5}
    previous = NOW.replace(day=2, hour=15)
    older = {**closed, "as_of": previous.isoformat(), "bar_end": previous.isoformat()}
    rows = [market_row(0, "30m", closed), market_row(1, "snapshot", snapshot, "last_price"),
            market_row(2, "30m", older), {**market_row(3, "1d", {}), "status": "unavailable",
                                          "reason": "缺少连续行情", "points": []}]
    args = {"requests": [{}, {}, {"time": {"mode": "at", "at": previous.isoformat()}}, {}]}

    delivered = freshness.qualify("fin_base_market_indicator_query", args, {"status": "partial", "results": rows}, now=now)

    assert delivered["status"] == delivered["freshness"]["status"] == "partial"
    assert [r["freshness"]["status"] for r in delivered["results"]] == ["fresh", "stale", "historical", "unverified"]
    assert [r["status"] for r in delivered["results"]] == ["ok", "unavailable", "ok", "unavailable"]
    assert delivered["results"][0]["points"][0]["value"] == -3.5
    assert delivered["results"][1]["points"][0]["value"] is None and snapshot["value"] == 102.5
    assert delivered["results"][3]["reason"] == "缺少连续行情"


def test_market_indicator_uses_observation_for_forming_and_reopens_at_next_close() -> None:
    now = NOW.replace(minute=17)
    next_close = NOW.replace(minute=30)
    point = {"as_of": now.isoformat(), "bar_state": "forming", "bar_end": next_close.isoformat(), "value": 0.5}
    forming = market_row(0, "30m", point)
    forming["evidence"].update(forming_at=next_close.isoformat(), observed_at=now.isoformat())
    closed = market_row(0, "30m", {**point, "as_of": NOW.isoformat(), "bar_state": "closed", "bar_end": NOW.isoformat()})

    def qualify(row: dict[str, Any], at: datetime, include: bool = False) -> dict[str, Any]:
        return freshness.qualify("fin_base_market_indicator_query", {"requests": [{"include_partial": include}]},
                                 {"status": "ok", "results": [row]}, now=at)

    assert qualify(forming, now, True)["freshness"]["as_of"] == now.isoformat()
    assert qualify(forming, now, True)["freshness"]["status"] == "fresh"
    assert qualify(forming, now)["status"] == "unavailable"
    assert qualify(forming, now + timedelta(seconds=31), True)["freshness"]["status"] == "stale"
    assert qualify(closed, now)["freshness"]["recheck_at"] == next_close.isoformat()
    assert qualify(closed, next_close)["freshness"]["status"] == "stale"


def test_market_indicator_empty_cross_needs_covered_closed_search_window() -> None:
    since = (NOW - timedelta(days=1)).replace(hour=15)
    args = {"requests": [{"output": "events", "limit": 1}]}
    row = {**market_row(0, "30m", {}, "macd_cross"), "points": [],
           "evidence": {"count": 0, "search_start": since.isoformat(), "search_end": NOW.isoformat(),
                        "missing_comparisons": [], "source": "AkShare"}}

    verified = freshness.qualify("fin_base_market_indicator_query", args, {"status": "ok", "results": [row]}, now=NOW)
    row["evidence"].pop("search_end")
    missing = freshness.qualify("fin_base_market_indicator_query", args, {"status": "ok", "results": [row]}, now=NOW)

    assert verified["status"] == "ok" and verified["freshness"]["as_of"] == NOW.isoformat()
    assert missing["status"] == "unavailable" and missing["freshness"]["status"] == "unverified"


def test_market_indicator_uses_source_minute_and_member_quote_times() -> None:
    slot = NOW.replace(minute=17)
    now = slot + timedelta(seconds=45)
    end = NOW.replace(minute=30).isoformat()
    forming = market_row(0, "30m", {"bar_state": "forming", "bar_end": end, "as_of": slot.isoformat(), "value": 0.5})
    forming["evidence"].update(observed_at=slot.isoformat(), forming_at=end,
                               forming_source={"latest_closed_child": slot.isoformat()})
    members = market_row(1, "snapshot", {"as_of": now.isoformat(), "value": 20}, metric="advancers")
    members["evidence"].update(first_source_time=slot.isoformat(), last_source_time=now.isoformat())
    raw = {"status": "ok", "results": [forming, members]}

    result = freshness.qualify("fin_base_market_indicator_query", {"requests": [{"include_partial": True}, {}]}, raw, now=now)

    assert result["results"][0]["freshness"]["expires_at"] == (slot + timedelta(minutes=1)).isoformat()
    assert [r["status"] for r in result["results"]] == ["ok", "unavailable"]
    assert result["results"][1]["freshness"]["as_of"] == slot.isoformat()


def test_market_indicator_historical_visibility_and_invalid_request_are_independent() -> None:
    stamp = NOW.replace(day=2, hour=15)
    point = {"bar_state": "closed", "as_of": stamp.isoformat(), "bar_end": stamp.isoformat(), "value": 0.3}
    late = market_row(0, "1d", point)
    late["evidence"].update(latest_available_at=NOW.isoformat())
    invalid = {"status": "invalid_request", "request_index": 1, "reason": "请求组必须是对象", "points": []}
    args = {"requests": [{"known_at": stamp.isoformat()}, "无效输入"]}

    result = freshness.qualify("fin_base_market_indicator_query", args, {"status": "partial", "results": [late, invalid]}, now=NOW)

    assert [r["status"] for r in result["results"]] == ["unavailable", "invalid_request"]
    assert result["results"][0]["points"][0]["value"] is None
    assert result["status"] == "unavailable"


def test_news_empty_result_depends_on_successful_check() -> None:
    refresh = {"status": "completed", "checked_at": "2026-12-03T09:57:00+08:00"}
    assert checked("get_stock_news", {"refresh": refresh, "items": []})["status"] == "fresh"
    assert checked("get_stock_news", {"refresh": {**refresh, "status": "partial"}, "items": []})["status"] == "unverified"
    assert checked("get_stock_news", {"items": []}, args={"indexed_only": True})["status"] == "reference"


def test_turn_rereads_when_source_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [NOW]
    monkeypatch.setattr(freshness, "now_beijing", lambda: clock[0])
    calls: list[datetime] = []
    manager = ActionManager()

    def quote() -> dict[str, Any]:
        calls.append(clock[0])
        stamp = clock[0] - timedelta(seconds=25) if len(calls) == 1 else clock[0]
        source = {"status": "live", "as_of": stamp.isoformat()}
        return {"status": "ok", "results": [{"status": "ok", "request_index": 0, "symbol": "600519.SH",
                 "metric": "last_price", "value": len(calls), "as_of": stamp.isoformat(),
                 "freshness": checked("quote_snapshot", source, now=clock[0])}]}

    manager.register(quote, name="fin_base_stock_indicator_query")
    turn = TurnCalls(limit=2)
    def read() -> tuple[Any, bool]:
        return turn.run("fin_base_stock_indicator_query", {}, lambda: manager.call_for_agent("fin_base_stock_indicator_query"))
    assert read()[1] is False
    clock[0] += timedelta(seconds=4)
    assert read()[1] is True
    clock[0] += timedelta(seconds=2)
    result, reused = read()
    assert not reused and result["results"][0]["value"] == 2
    assert len(calls) == 2


def test_aged_account_excluded_from_model_payload() -> None:
    result = freshness.qualify("get_today_deals", {}, {"data": {
        "trade_date": "2026-12-03", "read_at": "2026-12-03T09:55:00+08:00", "rows": []}}, now=NOW)
    assert result["freshness"]["status"] == "stale"
    assert result["reason_code"] == "tool_data_stale" and "data" not in result
    before_open = NOW.replace(hour=9, minute=29, second=58)
    previous = {"data": {"trade_date": "2026-12-02", "read_at": before_open.isoformat(), "rows": []}}
    assert freshness.qualify("get_today_deals", {}, previous, now=before_open)["freshness"]["status"] == "fresh"
    after_open = freshness.qualify("get_today_deals", {}, previous, now=before_open + timedelta(seconds=3))
    assert after_open["reason_code"] == "tool_data_stale" and "data" not in after_open


def test_temporary_source_failure_can_recover_in_same_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """源超时的结果只短暂复用，同时保留错误码和参数错误的原有语义。"""
    clock = [NOW]
    monkeypatch.setattr(freshness, "now_beijing", lambda: clock[0])
    turn = TurnCalls(limit=2)
    args = {"code": "600519.SH"}
    raw = {"reason_code": "upstream_timeout", "error": "工具查询超时"}

    def read() -> tuple[Any, bool]:
        return turn.run("fin_base_stock_indicator_query", args, lambda: freshness.qualify("quote_snapshot", args, raw))

    first, reused = read()
    assert not reused and first["reason_code"] == "upstream_timeout"
    assert first["freshness"]["status"] == "unverified" and "重新查询" in first["freshness"]["next_action"]
    assert read()[1] is True
    clock[0] += timedelta(seconds=31)
    raw = {"data": {"as_of": clock[0].isoformat(), "last_price": 10}}
    recovered, reused = read()
    assert not reused and recovered["freshness"]["status"] == "fresh"
    invalid = {"error": "缺少参数: code"}
    assert freshness.qualify("quote_snapshot", {}, invalid) == invalid


@pytest.mark.parametrize("tool", [
    "query_company_event_progress",
    "query_etf_holdings_comparison",
    "query_stock_unlock_reduction",
    "query_company_ir_activity",
])
@pytest.mark.parametrize(("status", "cutoff", "expected"), [
    ("ok", "2026-12-02", "reference"),
    ("partial", "2026-12-02T15:00:00+08:00", "partial"),
    ("ambiguous", "2026-12-02", "reference"),
    ("unavailable", "2026-12-02", "unverified"),
    ("ok", "2026-12-04", "unverified"),
    ("ok", None, "unverified"),
])
def test_public_disclosure_tools_use_result_cutoff(tool: str, status: str, cutoff: str | None, expected: str) -> None:
    """时效基于实际回执的披露截止和证据状态。"""
    result = freshness.qualify(tool, {"known_at": "2026-12-02"}, {"status": status, "known_at": cutoff}, now=NOW)
    state = result["freshness"]
    assert state["status"] == expected
    assert state["as_of"] == (None if expected == "unverified" else cutoff)


def test_all_registered_queries_have_a_policy() -> None:
    from client.tools import manager
    from client.tools.turn_calls import READ_TOOLS

    writes = {"place_order", "cancel_order", "save_memory", "write_stock_file"}
    queries = (set(manager.names()) - writes) | READ_TOOLS
    missing = sorted(name for name in queries if "freshness" not in freshness.qualify(name, {}, {"data": {}}, now=NOW))
    assert not missing, f"缺少时效规则的工具：{missing}"
    assert all("freshness" not in freshness.qualify(name, {}, {"ok": True}, now=NOW) for name in writes)


@pytest.mark.parametrize(("name", "status"), [("stock_select", "ok"), ("explain_stock_move", "complete")])
def test_closed_evidence_respects_observed_day_and_cutoff(name: str, status: str) -> None:
    day = "2026-12-02"
    stamp = f"{day}T15:00:00+08:00"
    query = {"trade_date": day, "known_at": f"{day}T15:10:00+08:00"}
    result = {**query, "status": status, "as_of": stamp}

    assert freshness.qualify(name, query, result, now=NOW)["freshness"]["status"] == "historical"
    unverified = freshness.qualify(name, query, {**result, "known_at": f"{day}T14:59:00+08:00"}, now=NOW)
    assert unverified["freshness"]["status"] == "unverified"
    partial = freshness.qualify(name, query, {**result, "status": "partial"}, now=NOW)
    assert partial["freshness"]["status"] == "partial"
    assert partial["freshness"]["recheck_at"]
    assert partial["as_of"] == stamp


def test_operating_disclosure_uses_its_release_and_version() -> None:
    row = {"request_index": 0, "symbol": "600519.SH", "report_version": "v2",
           "published_at": "2026-08-14", "known_at": NOW.isoformat(), "status": "ok"}
    visible = freshness.qualify("fin_base_oper_indicator_query", {}, {"results": [row]}, now=NOW)
    late = freshness.qualify("fin_base_oper_indicator_query", {}, {
        "results": [{**row, "published_at": "2026-12-04"}]}, now=NOW)

    assert visible["freshness"]["status"] == "reference"
    assert visible["freshness"]["as_of"] == "2026-08-14"
    assert late["freshness"]["status"] == "unverified"


def test_calculation_reuse_depends_on_its_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """相同输入跨时段可复用，金额、公式、单位或精度变更都得到各自的回执。"""
    from client.services.calculator import calculate_expression

    clock = [NOW]
    monkeypatch.setattr(freshness, "now_beijing", lambda: clock[0])
    turn = TurnCalls(6)
    original = {"expression": "amount * rate", "variables": {"amount": "10000", "rate": "0.0015"}, "unit": "元", "precision": 48}

    def read(args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return turn.run("calculate_expression", args, lambda: freshness.qualify("calculate_expression", args, calculate_expression(**args)))

    result, reused = read(original)
    state = result["freshness"]
    assert not reused and state["status"] == "reference" and state["as_of"] is None
    assert state["checked_at"] == NOW.isoformat() and "recheck_at" not in state and "expires_at" not in state
    clock[0] += timedelta(days=2)
    assert read(original) == (result, True)
    for update in ({"variables": {"amount": "20000", "rate": "0.0015"}}, {"expression": "amount + rate"}, {"unit": "万元"}, {"precision": 2}):
        changed, reused = read({**original, **update})
        assert not reused and changed["freshness"]["status"] == "reference"
    assert read({**original, "variables": {"amount": "20000", "rate": "0.0015"}})[0]["result"] == "30.0000"


def test_calculation_errors_and_zero_are_distinct() -> None:
    """常数公式的零是有效结果，缺少变量和零除保留原始错误。"""
    from client.services.calculator import calculate_expression

    for expression in ("1 - 1", "100 * missing", "1 / 0"):
        args = {"expression": expression}
        raw = calculate_expression(**args)
        answer = freshness.qualify("calculate_expression", args, raw, now=NOW)
        state = answer["freshness"]
        assert state["as_of"] is None and "recheck_at" not in state
        if expression == "1 - 1":
            assert state["status"] == "reference" and answer["result"] == "0"
        else:
            assert state["status"] == "unverified" and answer["error"] == raw["error"] and answer["result"] is None


def test_calculation_receipt_must_match_the_actual_arguments() -> None:
    """十进制输入按原计算器规范化，另一组参数的成功回执不能作为本次结果。"""
    from client.services.calculator import calculate_expression

    args = {"expression": " amount * 2 ", "variables": {"amount": "1e4"}, "unit": "元"}
    receipt = calculate_expression(**args)
    assert freshness.qualify("calculate_expression", args, receipt, now=NOW)["freshness"]["status"] == "reference"
    for change in ({"variables": {"amount": 3}}, {"expression": "amount * 3"}, {"unit": "%"}, {"precision": 2}):
        rejected = freshness.qualify("calculate_expression", {**args, **change}, receipt, now=NOW)
        assert rejected["freshness"]["status"] == "unverified" and rejected["result"] is None and rejected["error"]


@pytest.mark.parametrize(("cutoff", "actual", "hour", "valid", "reread"), [
    ("2026-12-04", "2026-12-04", 18, True, False),
    ("2026-12-06", "2026-12-04", 18, True, False),
    ("2026-12-07", "2026-12-04", 10, True, True),
    ("2026-12-07", "2026-12-04", 16, False, False),
    ("2026-12-04", "2026-12-07", 18, False, False),
    ("2026-12-08", "2026-12-08", 18, False, False),
    ("2026-12-06", None, 18, False, False),
])
def test_candidate_freshness_uses_the_archived_close(cutoff: str, actual: str | None, hour: int, valid: bool, reread: bool) -> None:
    now = NOW.replace(day=7, hour=hour)
    raw = {"data": {"trade_date": actual, "rows": [{"stock_code": "688489.SH"}], "data_source": "tdx"}}
    result = freshness.qualify("get_archived_stock_candidates", {"end_date": cutoff, "count": 1}, raw, now=now)
    state = result["freshness"]
    assert state["status"] == ("historical" if valid else "unverified")
    if valid:
        assert state["as_of"] == actual and ("recheck_at" in state) == reread
        if reread:
            assert state["recheck_at"] == now.replace(hour=15).isoformat()
    else:
        assert state["as_of"] is None and result["reason_code"] == "archived_candidates_unavailable"


@pytest.mark.parametrize("reason", ["archived_candidates_unavailable", "calendar_unverified"])
def test_candidate_error_does_not_certify_the_requested_date(reason: str) -> None:
    raw = {"error": "缺少已核验的归档", "reason_code": reason}
    result = freshness.qualify("get_archived_stock_candidates", {"end_date": "2026-12-02"}, raw, now=NOW)
    assert result["freshness"]["status"] == "unverified" and result["freshness"]["as_of"] is None
    assert result["error"] == raw["error"] and result["reason_code"] == reason


def test_failed_archive_keeps_its_error_even_with_dated_rows() -> None:
    """源端已报告失败时，随回包附带的日期和候选不能认证这次查询。"""
    raw = {"ok": False, "reason_code": "calendar_unverified", "data": {
        "trade_date": "2026-12-02", "data_source": "tdx", "rows": [{"stock_code": "688489.SH"}]}}
    result = freshness.qualify("get_archived_stock_candidates", {"end_date": "2026-12-02"}, raw, now=NOW)
    assert result["reason_code"] == "calendar_unverified" and result["freshness"]["status"] == "unverified"
    assert result["freshness"]["as_of"] is None and "data" not in result


def test_plan_deadline_and_configured_minute_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(freshness, "checked_section", lambda _: {"minute_seconds": 60})
    expiry = (NOW + timedelta(seconds=3)).isoformat()
    plan = {"data": {"expires_at": expiry, "stock_code": "600519.SH"}}
    assert freshness.qualify("get_trade_plan", {}, plan, now=NOW)["freshness"]["recheck_at"] == expiry
    assert "data" not in freshness.qualify("get_trade_plan", {}, plan, now=NOW + timedelta(seconds=3))
    assert checked("get_intraday_data", {"as_of": (NOW - timedelta(seconds=61)).isoformat()})["status"] == "stale"


def test_portfolio_checks_prices_separately() -> None:
    raw = {"source_read_times": {"positions": NOW.isoformat()}, "data": {"positions": [
        {"code": "000001.SZ", "volume": 100, "last_price": 11, "quote_as_of": (NOW - timedelta(minutes=3)).isoformat()},
        {"code": "600519.SH", "volume": 50, "last_price": 1000, "quote_as_of": (NOW - timedelta(seconds=28)).isoformat()}]}}
    result = freshness.qualify("get_portfolio", {}, raw, now=NOW)
    old, recent = result["data"]["positions"]
    assert (old["volume"], old["last_price"], old["price_status"]) == (100, None, "stale")
    assert (recent["last_price"], recent["price_status"]) == (1000, "fresh")
    assert result["freshness"]["recheck_at"] == (NOW + timedelta(seconds=2)).isoformat()
    assert raw["data"]["positions"][0]["last_price"] == 11


def test_analysis_consumes_source_period_and_rejects_aged_current_price() -> None:
    from client.services.chat_analysis import _evidence

    rows = [{"indicator": "cpi", "period": "2026-10", "fetched_at": NOW.isoformat(), "value": 1.1}]
    macro = freshness.qualify("get_macro_indicators", {}, {"data": rows}, now=NOW)
    options = {"target": None, "start": None, "today": NOW.date(), "count": 1}
    item, issue = _evidence("macro", "cpi", macro, **options)
    assert not issue and item["as_of"] == "2026-10"
    assert item["facts"]["items"][0]["fetched_at"] == NOW.isoformat()
    raw = {"data": {"code": "600519.SH", "as_of": (NOW - timedelta(minutes=5)).isoformat(), "last_price": 1}}
    quote = freshness.qualify("quote_snapshot", {}, raw, now=NOW)
    assert _evidence("quote", "600519.SH", quote, **options)[1].startswith("数据已过期")


def test_concurrent_reread_counts_one_dispatch_and_respects_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [NOW]
    entered, release = Event(), Event()
    dispatched: list[datetime] = []
    monkeypatch.setattr(freshness, "now_beijing", lambda: now[0])
    turn = TurnCalls(limit=2)

    def run() -> tuple[Any, bool]:
        def fetch() -> dict[str, Any]:
            dispatched.append(now[0])
            if len(dispatched) == 2:
                entered.set()
                assert release.wait(5)
            return freshness.qualify("quote_snapshot", {}, {"data": {"as_of": now[0].isoformat()}})
        return turn.run("fin_base_stock_indicator_query", {}, fetch)

    assert not run()[1]
    now[0] += timedelta(seconds=31)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        assert entered.wait(5)
        second = pool.submit(run)
        release.set()
        assert [first.result()[1], second.result()[1]] == [False, True]
    now[0] += timedelta(seconds=31)
    assert run()[0]["reason_code"] == "tool_budget_exhausted"
    assert len(dispatched) == 2


def test_aggregate_checks_each_component_and_keeps_valid_reference() -> None:
    raw = {"sentiment": {"as_of": (NOW - timedelta(minutes=15)).isoformat()},
           "environment": {"date": "2026-12-02"}}
    market = checked("get_market_status", raw)
    assert market["status"] == "partial"
    assert market["components"]["sentiment"]["status"] == "stale"
    assert market["components"]["environment"]["status"] == "fresh"
    health = checked("get_data_health", {"inventory": {"checked_at": NOW.isoformat()}, "tasks": []})
    assert health["status"] == "reference"


def test_agent_minute_analysis_stops_before_model_for_previous_date(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services.intraday_analysis import analyze_intraday
    from tests.test_intraday_analysis import FakeSource

    monkeypatch.setattr(freshness, "now_beijing", lambda: NOW)
    source = FakeSource(intraday={"trade_date": "2026-12-02", "times": ["0959"], "prices": [10]})

    def model(system: str, user: str) -> str:
        pytest.fail("过期分钟进入了模型")

    result = analyze_intraday("600519.SH", source=source, llm_call=model, verify_agent_inputs=True)
    assert result["reason_code"] == "tool_data_stale"
    assert result["freshness"]["as_of"].startswith("2026-12-02T09:59")


def test_nested_model_excludes_future_and_undated_news(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services.intraday_analysis import analyze_intraday
    from tests.test_intraday_analysis import FakeSource, _fake_llm

    monkeypatch.setattr(freshness, "now_beijing", lambda: NOW)
    source = FakeSource(intraday={"as_of": NOW.isoformat(), "times": ["1000"], "prices": [10]})
    news = [{"title": title, "publish_time": stamp} for title, stamp in (
        ("已发表报道", "2026-12-03 09:00:00"), ("未来报道", "2026-12-03 16:00:00"), ("无日期报道", None))]
    model = _fake_llm("倾向：中性")
    result = analyze_intraday("600519.SH", source=source, llm_call=model, news_loader=lambda code: news,
                              today=NOW.date(), verify_agent_inputs=True)
    prompt = model.captured[0][1]
    assert result["available"] and "已发表报道" in prompt
    assert "未来报道" not in prompt and "无日期报道" not in prompt


def test_stale_factors_do_not_start_review_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.tools.strategy_tools import review_signal

    monkeypatch.setattr(freshness, "now_beijing", lambda: NOW)
    monkeypatch.setattr("client.services.feature_extractor.build_snapshot", lambda *_: {"date": "2026-11-30"})
    monkeypatch.setattr("client.services.signal_reviewer.review_signal", lambda *_: pytest.fail("过期因子进入了模型"))
    result = review_signal("600519.SH", "macd-cross", "buy")
    assert result["reason_code"] == "tool_data_stale"


def test_intraday_tactics_reject_stale_benchmark(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from client.services.intraday_tactics import get_tactical_advice

    stock = {"as_of": NOW.isoformat(), "times": ["1000"], "prices": [10]}
    benchmark = {**stock, "as_of": (NOW - timedelta(minutes=5)).isoformat()}
    source = SimpleNamespace(get_intraday=lambda code, **_: stock if code == "600519.SH" else benchmark,
                             get_kline=lambda *_, **kw: {"dates": ["20261202"]})
    monkeypatch.setattr(freshness, "now_beijing", lambda: NOW)
    monkeypatch.setattr("client.services.data_source.DataSourceManager.get_active", lambda self: source)
    result = get_tactical_advice("600519.SH", verify_agent_inputs=True)
    assert result["reason_code"] == "tool_data_stale" and "指数" in result["error"]


@pytest.mark.parametrize("dependent", ["news", "analysis"])
def test_condition_rechecks_before_using_positive_quote(monkeypatch: pytest.MonkeyPatch, dependent: str) -> None:
    from tests.test_chat_subtasks import _run, _task

    clock = [NOW]
    reads: list[datetime] = []
    monkeypatch.setattr(freshness, "now_beijing", lambda: clock[0])
    def quote(code: str) -> dict[str, Any]:
        reads.append(clock[0])
        stamp = NOW if len(reads) == 1 else clock[0] - timedelta(minutes=5)
        value = freshness.qualify("quote_snapshot", {"code": code}, {"data": {
            "code": code, "last_price": 100, "change_pct": 2, "as_of": stamp.isoformat()}})
        clock[0] = NOW + timedelta(seconds=31)
        return value

    condition = (_task("news", "上涨再查新闻", depends_on=[1], if_up="latest") if dependent == "news" else
                 _task("analysis", "上涨再分析走势", depends_on=[1], use_result="subjects", when_change="up_latest",
                       analysis={"reads": [{"kind": "kline"}]}))
    result, calls, _ = _run(monkeypatch, [_task("quote", "查涨跌", stock="600519"), condition],
                             {"fin_base_stock_indicator_query": quote})
    assert calls == ["fin_base_stock_indicator_query", "fin_base_stock_indicator_query"]
    assert result["outcomes"][0]["status"] == "completed"
    assert result["outcomes"][1]["status"] in {"failed", "partial"}
