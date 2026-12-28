"""板块轮动变化的归档、跨日及证据契约。"""
from __future__ import annotations

import json
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import sector_rotation as price
from client.services import sector_rotation_changes as changes
from client.services import sector_rotation_context as context
from client.services import sector_rotation_fund_archive as fund
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


_DAYS = tuple(date(2026, 11, n) for n in (23, 24, 25, 26, 27))
_BOARD = "concept-BK0989"


def _snapshot(day: date, rev: int, state: str, *, excess: float = 1, ret: float = 2,
              benchmark: str = "300", proof: bool = True) -> dict[str, Any]:
    metrics = {"rank": 2 if proof else None, "return_pct": ret, "excess_pp": excess, "up_count": 2,
               "down_count": 1, "flat_count": 0, "valid_count": 3, "candidate_count": 4, "breadth_pct": 66.67}
    board = {"board_id": _BOARD, "name": "储能概念", "state": state, "state_label": state, "windows": {"1": metrics, "5": metrics},
             "concentration_pct": 64.0}
    return {"trade_date": day, "revision": rev, "rule_version": "117.2", "published_at": datetime.combine(day, datetime.min.time()),
            "summary_json": json.dumps({"benchmark": {"code": benchmark, "source": "tdx", "name": "沪深 300"},
                                         "coverage": {}, "boards": {_BOARD: board},
                                         "window_status": {"1": {"status": "ready"}, "5": {"status": "ready"}}}),
            "board_evidence": json.dumps({"windows": {"5": {"members": [
                {"code": "000001.SZ", "return_pct": 7, "contribution_pp": 2.1},
                {"code": "000002.SZ", "return_pct": 2, "contribution_pp": 0.6},
                {"code": "000003.SZ", "return_pct": -1, "contribution_pp": -0.2},
            ]}}})}


def test_replay_pairs_only_visible_comparable_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """信号按开盘前已可见版本选样；缺档和规则变更只计入覆盖。"""
    from demo import _verify_spec117_replay as audit

    decision, future = _DAYS[:2]
    close = datetime.combine(future, datetime.min.time(), BEIJING).replace(hour=18)
    morning = close.replace(hour=9, minute=25)
    baseline = _snapshot(decision, 10, "continuing")
    outcome = _snapshot(future, 11, "continuing", excess=3)
    monkeypatch.setattr(audit, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, (decision, future))))

    def lookup(day: date, version: str, board: str, group: str, *, cutoff: datetime) -> dict[str, Any] | None:
        if day == decision:
            assert cutoff == morning
            return baseline if group == "concept" else None
        assert day == future and cutoff == close
        return outcome

    monkeypatch.setattr(price, "_read_snapshot", lookup)
    monkeypatch.setattr(audit, "query_sector_rotation_changes", lambda **kwargs: {
        "fund_version": "fund-r1", "rows": [{"board_id": _BOARD, "signals": ["continuing"]}]})
    groups = audit.replay(decision, future, min_sessions=1, known_at=close)["groups"]
    one = groups["concept"]["horizons"][0]
    assert (one["candidate_days"], one["visible_signal_days"]) == (1, 1)
    values = one["signals"]["continuing"]
    assert values["paired_days"] == 1 and values["signal"] == values["return_leaders"]
    assert values["signal"]["mean_daily_excess_pp"] == 3 and values["signal"]["retention_pct"] == 100
    assert groups["industry"]["horizons"][0]["visible_signal_days"] == 0
    assert groups["concept"]["horizons"][1]["candidate_days"] == 0
    outcome["rule_version"] = "117.3"
    unmatched = audit.replay(decision, future, min_sessions=1, known_at=close)["groups"]["concept"]
    assert unmatched["horizons"][0]["signals"]["continuing"] == {"paired_days": 0, "incomplete_days": 1}


def test_changes_match_signals_only_in_same_archive_and_expose_participation(monkeypatch: pytest.MonkeyPatch) -> None:
    last = _DAYS[-1]
    anchor = _snapshot(last, 10, "continuing")
    # 正式排名仍然可用的旧日期间夹有缺档，连续段不能跨过缺档。
    history = [_snapshot(_DAYS[0], 1, "strengthening"), _snapshot(_DAYS[2], 3, "strengthening", benchmark="old"),
               _snapshot(_DAYS[-2], 4, "continuing")]
    monkeypatch.setattr(price, "_read_snapshot", lambda *args, **kwargs: anchor)
    monkeypatch.setattr(price, "_read_matrix_history", lambda *args, **kwargs: history)
    monkeypatch.setattr(changes, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)))

    def read(days: tuple[date, ...], group: str, window: int, *, version: str, include_days: bool,
             cutoff: datetime | None, published_only: bool = False) -> dict[date, dict[str, Any]]:
        assert (days, group, window, version, include_days, cutoff) == ((last,), "concept", 5, "fund-r5", True, None)
        return {last: {"version": version, "coverage": {}, "rows": [{"board_id": _BOARD, "name": "另一显示名称",
                    "fund_flow_days": [{"trade_date": str(day), "net_inflow_cny": amount} for day, amount in
                                       zip(_DAYS, (1, 0, -3, 2, -7))]}]}}

    monkeypatch.setattr(changes, "read_fund_windows", read)

    result = changes.query_sector_rotation_changes(group="concept", trade_date=str(last), window=5,
              signal="divergence", board_id=_BOARD, version="117.2-r10", fund_version="fund-r5")

    row = result["rows"][0]
    assert result["version"] == "117.2-r10" and result["fund_version"] == "fund-r5"
    assert row["signals"] == ["continuing", "divergence"] and row["net_inflow_cny"] == -7
    assert row["previous_state"]["state"] == "continuing"
    assert row["state_streak"] == row["outperformance"] == {"days": 2, "since": str(_DAYS[-2]), "lower_bound": True}
    assert row["fund_flow"]["positive_days"] == 2 and row["fund_flow"]["observed_days"] == 5
    assert row["participation"]["median_return_pct"] == 2
    assert row["participation"]["top_contributors"] == []
    assert "version=117.2-r10" in row["evidence_link"] and "comparison_version=fund-r5" in row["evidence_link"]


@pytest.mark.parametrize("amount,expected", [(0, 0), (None, 0), (-3, 1)])
def test_divergence_excludes_zero_and_missing_amounts(monkeypatch: pytest.MonkeyPatch, amount: int | None,
                                                    expected: int) -> None:
    last = _DAYS[-1]
    monkeypatch.setattr(price, "_read_snapshot", lambda *args, **kwargs: _snapshot(last, 3, "neutral"))
    monkeypatch.setattr(price, "_read_matrix_history", lambda *args, **kwargs: [])
    monkeypatch.setattr(changes, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)))
    monkeypatch.setattr(changes, "read_fund_windows", lambda *args, **kwargs: {last: {"version": "fund-r9", "rows": [
        {"board_id": _BOARD, "name": "储能概念", "fund_flow_days": [{"trade_date": str(last), "net_inflow_cny": amount}]}]}})

    result = changes.query_sector_rotation_changes(group="concept", trade_date=str(last), window=1, signal="divergence")

    assert result["counts"]["divergence"] == len(result["rows"]) == expected
    assert result["coverage"]["price_flow_pairs"] == int(amount is not None)


def test_replay_passes_same_aware_publication_cutoff_to_both_archives(monkeypatch: pytest.MonkeyPatch) -> None:
    last = _DAYS[-1]
    cutoff = datetime(2026, 11, 27, 21, 30, tzinfo=BEIJING)
    calls = []

    def lookup(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["cutoff"])
        return _snapshot(last, 1, "strengthening")

    monkeypatch.setattr(price, "_read_snapshot", lookup)
    monkeypatch.setattr(price, "_read_matrix_history", lambda *args, **kwargs: [])
    monkeypatch.setattr(changes, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)))
    monkeypatch.setattr(changes, "read_fund_windows", lambda *a, **kw: calls.append(kw["cutoff"]) or {})

    assert changes.query_sector_rotation_changes(group="concept", trade_date=str(last), cutoff=cutoff)["rows"]
    assert calls == [cutoff, cutoff]


def test_rest_and_tool_share_the_changes_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """页面 REST 与已登记的工具都把查询绑定到同一服务。"""
    from flask import Flask

    from client.app.market_api import market_bp
    from client.tools import manager

    requests = []

    def query(**arguments: Any) -> dict[str, Any]:
        requests.append(arguments)
        return {"status": "ready", "rows": [], "version": arguments["version"]}

    monkeypatch.setattr(changes, "query_sector_rotation_changes", query)
    app = Flask(__name__)
    app.register_blueprint(market_bp)
    endpoint = "/sector-rotation/changes?date=2026-11-27&group=concept&window=3&signal=divergence&version=117.2-r10&fund_version=fund-r5"
    api = app.test_client().get(endpoint)
    action = manager.call("get_sector_rotation", signal="divergence", group="concept", trade_date="2026-11-27",
                          window=3, version="117.2-r10", fund_version="fund-r5")

    assert api.get_json()["data"] == action["data"]
    assert requests[0] == {k: v for k, v in requests[1].items() if k != "limit"}


def test_action_context_uses_named_archive_and_respects_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """逐窗净额承认已观察的零，缺日时保留分母和缺项。"""
    from client.tools import manager

    last = _DAYS[-1]
    cutoff = datetime(2026, 11, 27, 21, 30, tzinfo=BEIJING)
    snapshot = _snapshot(last, 10, "continuing")
    history = [_snapshot(_DAYS[-2], 9, "continuing", ret=-1)]
    calls = []

    def read_price(day: date | None, version: str, board: str, group: str, *, cutoff: datetime) -> dict[str, Any]:
        calls.append(("price", cutoff))
        assert (day, version, group) == (last, "117.2-r10", "concept")
        assert board in {"", _BOARD}
        return snapshot

    def read_money(days: tuple[date, ...], group: str, window: int, *, version: str, include_days: bool,
                   cutoff: datetime, published_only: bool) -> dict[date, dict[str, Any]]:
        assert published_only
        calls.append(("fund", cutoff))
        assert (days, group, window, version, include_days) == ((last,), "concept", 20, "fund-r7", True)
        return {last: {"version": version, "coverage": {"source": "eastmoney", "scope": "当前名录"}, "rows": [
            {"board_id": _BOARD, "name": "储能概念", "code": "BK0989", "fund_flow_days": [
                {"trade_date": str(day), "net_inflow_cny": amount} for day, amount in zip(_DAYS, (1, None, -3, 2, 0), strict=True)
            ]},
        ]}}

    monkeypatch.setattr(price, "_read_snapshot", read_price)
    monkeypatch.setattr(price, "_read_matrix_history", lambda *args, **kwargs: calls.append(("history", kwargs["cutoff"])) or history)
    monkeypatch.setattr(fund, "_read_anchor", lambda *args, **kwargs: calls.append(("fund_anchor", kwargs["cutoff"])) or {"revision": 7, "trade_date": last})
    monkeypatch.setattr(fund, "read_fund_windows", read_money)
    monkeypatch.setattr(context, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)))

    result = manager.call("get_sector_rotation", profile="analysis", trade_date=str(last), group="concept",
                          board_names=["储能"], known_at=cutoff.isoformat(), version="117.2-r10", fund_version="fund-r7")["data"]

    assert {seen for _, seen in calls} == {cutoff}
    assert [kind for kind, _ in calls] == ["price", "fund_anchor", "fund", "history", "price"]
    assert manager.get_info("get_sector_rotation")["args"]["properties"]["board_names"]["type"] == "array"
    assert (result["status"], result["group"], result["known_at"]) == ("partial", "concept", cutoff.isoformat())
    row = result["rows"][0]
    windows = {entry["sessions"]: entry for entry in row["windows"]}
    assert list(windows) == [1, 3, 5, 10, 20]
    assert windows[1]["net_inflow_cny"] == 0
    assert windows[5]["net_inflow_cny"] is None and windows[5]["fund_observed_sessions"] == 4
    assert windows[5]["fund_positive_sessions"] == 2 and windows[5]["breadth_pct"] == 66.67
    assert windows[20]["return_pct"] is None and windows[20]["price_gap"]
    assert row["timeline"][-1]["trade_date"] == str(last) and row["timeline"][-1]["net_inflow_cny"] == 0
    assert row["rise_streak"] == {"days": 1, "since": str(last), "lower_bound": False}
    assert row["state_streak"]["days"] == 2 and row["participation"]["median_return_pct"] == 2
    assert "version=117.2-r10" in row["evidence_link"] and "comparison_version=fund-r7" in row["evidence_link"]


def test_context_ranks_only_requested_direction_and_preserves_same_name_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """并列净额、负收益和同名行业概念使用各自正式口径。"""
    from client.tools import manager

    last = _DAYS[-1]
    by_group = {"industry": ["industry-1", "industry-2", "industry-3"], "concept": [_BOARD]}
    amounts = {"industry-1": -20, "industry-2": -20, "industry-3": 30, _BOARD: 0}

    def read_price(day: date | None, version: str, board_id: str, group: str, *,
                   cutoff: datetime | None) -> dict[str, Any]:
        anchor = _snapshot(last, 1, "continuing")
        payload = json.loads(anchor["summary_json"])
        prototype = payload["boards"][_BOARD]
        payload["boards"] = {}
        for i, ident in enumerate(by_group[group]):
            name = "储能" if i == 0 else ident
            metric = {**prototype["windows"]["1"], "rank": i + 1, "return_pct": 1 if i < 2 else -3}
            payload["boards"][ident] = {**prototype, "name": name, "board_id": ident, "windows": {"1": metric}}
        return {**anchor, "summary_json": json.dumps(payload)}

    def read_funds(days: tuple[date, ...], group: str, window: int, *, version: str, include_days: bool,
                   cutoff: datetime | None, published_only: bool = False) -> dict[date, dict[str, Any]]:
        return {last: {"version": version, "rows": [
            {"board_id": ident, "name": "储能" if i == 0 else ident, "code": ident,
             "fund_flow_days": [{"trade_date": str(last), "net_inflow_cny": amounts[ident]}]}
            for i, ident in enumerate(by_group[group])
        ]}}

    monkeypatch.setattr(price, "_read_snapshot", read_price)
    monkeypatch.setattr(price, "_read_matrix_history", lambda *args, **kwargs: [])
    monkeypatch.setattr(fund, "_read_anchor", lambda *args, **kwargs: {"trade_date": last, "revision": 1})
    monkeypatch.setattr(fund, "read_fund_windows", read_funds)
    monkeypatch.setattr(context, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)))

    kwargs = {"profile": "analysis", "trade_date": str(last), "window": 1}
    money = manager.call("get_sector_rotation", **kwargs, group="industry", metric="fund_flow", direction="down", signal="divergence")["data"]
    declines = manager.call("get_sector_rotation", **kwargs, group="industry", direction="down")["data"]
    ambiguous = manager.call("get_sector_rotation", **kwargs, board_names=["储能"])["data"]

    assert [(row["rank"], row["return_pct"], row["net_inflow_cny"]) for row in money["rows"]] == [(1, 1, -20), (1, 1, -20)]
    assert "measure=fund_flow" in money["rows"][0]["evidence_link"]
    assert [row["board_id"] for row in declines["rows"]] == ["industry-3"]
    assert ambiguous["status"] == "unavailable"
    assert {item["group"] for item in ambiguous["unresolved"][0]["candidates"]} == {"industry", "concept"}
