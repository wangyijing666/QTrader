"""Spec 117 的日终状态变化、参与广度与资金持续性只读投影。"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from statistics import median
from typing import Any
from urllib.parse import urlencode

from client.services import sector_rotation as price
from client.services.sector_rotation_fund_archive import read_fund_windows
from client.services.sector_rotation_momentum import MOMENTUM_LOOKBACK, MomentumSession, build_sector_momentum
from client.services.trading_calendar import get_calendar

ROTATION_SIGNALS = {"strengthening": "新转强", "continuing": "强势延续", "cooling": "开始降温", "divergence": "价资分歧"}
_FUND_LOOKBACK = 5


def rotation_signals(state: str | None, change: float | None, net: float | None) -> list[str]:
    """沿用归档状态与同窗价资分歧的统一判据。"""
    signals = [state] if state and state in ROTATION_SIGNALS and state != "divergence" else []
    if change is not None and net is not None and change * net < 0:
        signals.append("divergence")
    return signals


def _streak(days: tuple[date, ...], values: list[bool | None]) -> dict[str, Any]:
    """沿实际交易日确认连续段，缺档和回看边界只支持下界。"""
    if not values or values[-1] is None:
        return {"days": None, "since": None, "lower_bound": False}
    count = 0
    for matched in reversed(values):
        if matched is not True:
            lower_bound = matched is None
            break
        count += 1
    else:
        lower_bound = True
    return {"days": count, "since": str(days[-count]) if count else None, "lower_bound": bool(count and lower_bound)}


def _observation(payload: dict[str, Any], board_id: str) -> dict[str, Any]:
    board = payload.get("boards", {}).get(board_id, {})
    return board if board.get("state") not in {None, "unverified"} else {}


def _fund_evidence(row: dict[str, Any], window: int) -> tuple[float | None, dict[str, Any]]:
    points = row.get("fund_flow_days", [])
    selected = points[-window:]
    amounts = [point["net_inflow_cny"] for point in selected if point["net_inflow_cny"] is not None]
    total = float(sum((Decimal(str(amount)) for amount in amounts), Decimal(0))) if len(amounts) == window else None
    recent = points[-_FUND_LOOKBACK:]
    observed = [point["net_inflow_cny"] for point in recent if point["net_inflow_cny"] is not None]
    return total, {"positive_days": sum(amount > 0 for amount in observed), "observed_days": len(observed),
                   "lookback_days": _FUND_LOOKBACK, "daily": recent}


def _participation(metrics: dict[str, Any], board: dict[str, Any], group: str,
                   members: list[dict[str, Any]]) -> dict[str, Any]:
    """基于正式收益样本输出中位数和可核验的收益贡献。"""
    eligible = metrics.get("rank") is not None and metrics.get("breadth_pct") is not None
    summary = {key: metrics.get(key) if eligible else None for key in
               ("breadth_pct", "up_count", "down_count", "flat_count", "valid_count", "candidate_count")}
    returns = [member["return_pct"] for member in members if member.get("return_pct") is not None]
    complete = eligible and bool(returns) and len(returns) == summary["valid_count"]
    contrib = sorted((member for member in members if (member.get("contribution_pp") or 0) > 0),
                     key=lambda member: (-member["contribution_pp"], member["code"]))
    return {**summary, "median_return_pct": median(returns) if complete else None,
            "top_contributors": [{key: member[key] for key in ("code", "return_pct", "contribution_pp")}
                                 for member in contrib[:3]] if complete and group == "industry" else [],
            "top3_turnover_pct": board.get("concentration_pct"),
            "reason": None if eligible else metrics.get("breadth_reason") or metrics.get("reason") or "缺少可核验的当窗成分"}


def _group_changes(day: date | None, group: str, window: int, signal: str, board_id: str, version: str,
                   fund_version: str, limit: int | None, cutoff: datetime | None, published_only: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"mode": "daily", "view": "changes", "signal": signal, "group": group, "window": window,
                             "trade_date": day.isoformat() if day else None, "rows": [], "counts": dict.fromkeys(ROTATION_SIGNALS, 0),
                             "status": "unavailable", "version": version or None, "fund_version": fund_version or None,
                             "reason_code": "archive_missing", "reason": "所选交易日没有可用的轮动收益归档"}
    snapshot = price._read_snapshot(day, version, board_id, group, cutoff=cutoff)
    if snapshot is None:
        if version:
            result.update(reason_code="version_missing", reason="未找到指定的收益归档版本")
        return result
    day = snapshot["trade_date"]
    payload = json.loads(snapshot["summary_json"])
    result.update(trade_date=str(day), version=price._version(snapshot), published_at=price._stamp(snapshot["published_at"]),
                  as_of=price._as_of(day), benchmark=payload["benchmark"], retrospective=snapshot["published_at"].date() > day)
    if board_id and board_id not in payload["boards"]:
        return {**result, "reason_code": "board_missing", "reason": "所选归档没有该板块"}
    try:
        days = get_calendar().verified_days().through(day)[-MOMENTUM_LOOKBACK:]
    except ValueError:
        return {**result, "reason_code": "calendar_unverified", "reason": "无法核验所选日期和前置交易日"}

    key = str(window)
    benchmark = price._benchmark_identity(payload["benchmark"].get("code"), payload["benchmark"].get("source"))
    history = {row["trade_date"]: row for row in price._read_matrix_history(days[:-1], group, cutoff=cutoff)}
    history[day] = snapshot
    result["retrospective"] |= any(row.get("published_at") and row["published_at"].date() > day for row in history.values())
    comparable: dict[date, dict[str, Any]] = {}
    rank_sessions: dict[date, MomentumSession] = {}
    for session, record in history.items():
        archived = payload if session == day else json.loads(record["summary_json"])
        base = price._benchmark_identity(archived["benchmark"].get("code"), archived["benchmark"].get("source"))
        if record["rule_version"] == snapshot["rule_version"] and base and base == benchmark:
            comparable[session] = archived
        rank_sessions[session] = {"benchmark": base, "rule_version": record["rule_version"],
            "window_status": archived["window_status"].get(key, {}).get("status", "unavailable"), "pool": archived["boards"].keys(),
            "ranks": {ident: board["windows"].get(key, {}).get("rank") for ident, board in archived["boards"].items()}}

    funds = read_fund_windows((day,), group, max(window, _FUND_LOOKBACK), version=fund_version, include_days=True,
                              cutoff=cutoff, published_only=published_only).get(day, {})
    result.update(fund_version=funds.get("version"), fund_observed_at=funds.get("observed_at"),
                  fund_source=funds.get("coverage", {}).get("source"), fund_scope=funds.get("coverage", {}).get("scope"))
    if result["fund_observed_at"]:
        result["retrospective"] |= date.fromisoformat(result["fund_observed_at"][:10]) > day
    identity = "board_id" if group == "concept" else "name"
    fund_index = price._unique_boards(funds.get("rows", []), identity)
    board_index = price._unique_boards(list(payload["boards"].values()), identity)
    previous_day = days[-2] if len(days) > 1 else None
    selected = [payload["boards"][board_id]] if board_id else list(payload["boards"].values())
    detail = json.loads(snapshot["board_evidence"]) if board_id and snapshot.get("board_evidence") else {}
    members = detail.get("windows", {}).get(key, {}).get("members", [])
    states_observed = paired = 0

    for board in selected:
        ident = board["board_id"]
        metrics = board["windows"].get(key, {})
        daily = board["windows"].get("1", {})
        state = _observation(comparable.get(day, {}), ident).get("state")
        states_observed += state is not None
        net, fund_flow = _fund_evidence((fund_index.get(board[identity]) or {}) if board_index[board[identity]] else {}, window)
        change = metrics.get("return_pct") if metrics.get("rank") is not None else None
        paired += change is not None and net is not None
        signals = rotation_signals(state, change, net)
        for label in signals:
            result["counts"][label] += 1
        if (signal != "all" and signal not in signals) or (signal == "all" and not signals and not board_id):
            continue

        state_history = [_observation(comparable.get(session, {}), ident) for session in days]
        prev = state_history[-2] if previous_day else {}
        daily_excess = []
        for session in days:
            sample = comparable.get(session, {}).get("boards", {}).get(ident, {}).get("windows", {}).get("1", {})
            daily_excess.append(sample.get("excess_pp") if sample.get("rank") is not None else None)
        momentum = build_sector_momentum(days, rank_sessions, ident, top_n=3 if group == "concept" else 10)["momentum"]
        params = {"date": str(day), "group": group, "window": window, "version": result["version"], "board_id": ident}
        if result["fund_version"]:
            params["comparison_version"] = result["fund_version"]
        result["rows"].append({"board_id": ident, "name": board["name"], "signals": signals, "rank": metrics.get("rank"),
            "state_label": board.get("state_label"), "previous_state": {"state": prev.get("state"), "label": prev.get("state_label"),
                "trade_date": str(previous_day) if previous_day else None},
            "state_streak": _streak(days, [item["state"] == state if item and state else None for item in state_history]),
            "outperformance": _streak(days, [value > 0 if value is not None else None for value in daily_excess]),
            "return_1d_pct": daily.get("return_pct") if daily.get("rank") is not None else None,
            "excess_1d_pp": daily.get("excess_pp") if daily.get("rank") is not None else None,
            "return_pct": change, "excess_pp": metrics.get("excess_pp") if change is not None else None,
            "net_inflow_cny": net, "fund_flow": fund_flow, "momentum": momentum,
            "participation": _participation(metrics, board, group, members), "evidence_link": "/sector-rotation?" + urlencode(params)})

    result["rows"].sort(key=lambda row: (row["rank"] is None, row["rank"] or 0, row["board_id"]))
    result["matched_count"] = len(result["rows"])
    result["rows"] = result["rows"][:limit]
    result["coverage"] = {"board_count": len(selected), "states_observed": states_observed, "price_flow_pairs": paired}
    if signal == "all":
        available = states_observed or paired or result["rows"]
        complete = states_observed == paired == len(selected)
    else:
        observed = paired if signal == "divergence" else states_observed
        available, complete = observed, observed == len(selected)
    if available:
        result.update(status="ready" if complete else "partial", reason_code=None if complete else "rotation_evidence_partial",
                      reason=None if complete else "部分板块的状态或同窗价资证据待核验")
    else:
        reason = "缺少可核验的同窗价资证据" if signal == "divergence" else "缺少可核验的轮动变化证据"
        result.update(reason_code="rotation_evidence_missing", reason=reason)
    return result


def query_sector_rotation_changes(*, trade_date: str = "", group: str = "industry", window: int = 5,
                                  signal: str = "all", board_id: str = "", version: str = "", fund_version: str = "",
                                  limit: int | None = None, cutoff: datetime | None = None,
                                  published_only: bool = True) -> dict[str, Any]:
    """读取页面和工具共用的变化证据，回放可限制归档的可见时点。"""
    if group not in {*price.ROTATION_GROUPS, "all"} or window not in price.WINDOWS or signal not in {*ROTATION_SIGNALS, "all"}:
        raise ValueError("板块类别、窗口或轮动变化筛选不受支持")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 20):
        raise ValueError("每组板块数量必须在 1 到 20 之间")
    if cutoff is not None and cutoff.utcoffset() is None:
        raise ValueError("回放截止时间需要明确时区")
    day = price._parse_trade_date(trade_date)
    if group == "all" and board_id:
        group = "concept" if board_id.startswith("concept-") else "industry"
    if group != "all":
        return _group_changes(day, group, window, signal, board_id, version, fund_version, limit, cutoff, published_only)
    groups = {kind: _group_changes(day, kind, window, signal, "", version, fund_version, limit, cutoff, published_only)
              for kind in price.ROTATION_GROUPS}
    if day is None and not version:
        latest = max((entry["trade_date"] for entry in groups.values() if entry["trade_date"]), default=None)
        if latest:
            for kind, entry in groups.items():
                if entry["trade_date"] != latest:
                    groups[kind] = _group_changes(date.fromisoformat(latest), kind, window, signal, "", "", fund_version, limit, cutoff, published_only)
    available = [entry for entry in groups.values() if entry["status"] != "unavailable"]
    primary = available[0] if available else groups["industry"]
    return {**primary, "group": "all", "groups": groups,
            "status": "partial" if available and any(entry["status"] != "ready" for entry in groups.values()) else primary["status"]}
