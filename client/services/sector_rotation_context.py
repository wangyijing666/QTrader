"""将日终板块归档投影为有界、可引用的模型证据。"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from client.services import sector_rotation as price, sector_rotation_fund_archive as fund
from client.services.market_concepts import sector_name_key
from client.services.report_dates import BEIJING
from client.services.sector_rotation_changes import ROTATION_SIGNALS, _observation, _participation, _streak, rotation_signals
from client.services.sector_rotation_momentum import MOMENTUM_LOOKBACK, MomentumSession, build_sector_momentum
from client.services.trading_calendar import get_calendar

_ANALYSIS_LIMIT = 5
_COMBINED_ANALYSIS_LIMIT = 4
_NAMED_LIMIT = 4


def _pct(value: float | None) -> float | None:
    """为正文压缩显示精度，排序沿用归档原值。"""
    return round(value, 4) if value is not None else None


def _window(price_window: dict[str, Any], amounts: list[dict[str, Any]], window: int) -> dict[str, Any]:
    """只汇总完整的同窗资金，区别真实零和未参评收益。"""
    complete_price = price_window.get("rank") is not None
    known = [point["net_inflow_cny"] for point in amounts[-window:] if point["net_inflow_cny"] is not None]
    result = {"sessions": window, "return_pct": price_window.get("return_pct") if complete_price else None,
            "excess_pp": price_window.get("excess_pp") if complete_price else None, "price_rank": price_window.get("rank"),
            "breadth_pct": price_window.get("breadth_pct") if complete_price else None,
            "net_inflow_cny": float(sum((Decimal(str(value)) for value in known), Decimal(0))) if len(known) == window else None,
            "fund_observed_sessions": len(known), "fund_positive_sessions": sum(value > 0 for value in known)}
    if not complete_price:
        result["price_gap"] = price_window.get("reason") or "当窗正式收益缺失"
    return result


def _scope(group: str, day: date, snapshot: dict[str, Any] | None, funding: dict[str, Any], window: int,
           direction: str, metric: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """建立只用于筛选的板块配对及正式名次。"""
    archived = json.loads(snapshot["summary_json"]) if snapshot else {}
    boards = list(archived.get("boards", {}).values())
    fund_rows = funding.get("rows", [])
    identity = "board_id" if group == "concept" else "name"
    by_price = price._unique_boards(boards, identity)
    by_fund = price._unique_boards(fund_rows, identity)
    versions = {"version": price._version(snapshot) if snapshot else None, "fund_version": funding.get("version")}
    published = price._stamp(snapshot["published_at"]) if snapshot else None
    observed = funding.get("observed_at")
    coverage = archived.get("coverage", {})
    funding_coverage = funding.get("coverage", {})
    benchmark = archived.get("benchmark", {})
    payload: dict[str, Any] = {**versions, "trade_date": str(day), "group": group, "window": window, "mode": "daily",
               "as_of": price._as_of(day), "published_at": published, "fund_observed_at": observed,
               "retrospective": any(stamp and stamp[:10] > str(day) for stamp in (published, observed)),
               "benchmark": {**{key: benchmark.get(key) for key in ("code", "name", "source")},
                             "returns_pct": benchmark.get("windows")},
               "coverage": {"board_count": len(boards), "ranked_count": sum(board["windows"].get(str(window), {}).get("rank") is not None for board in boards),
                            "fund_board_count": len(fund_rows), "classification_mode": coverage.get("classification_mode"),
                            "mapping_date": coverage.get("mapping_date"),
                            "price_window_status": {key: info["status"] for key, info in archived.get("window_status", {}).items()}},
               "sources": {"return": "通达信日K与归档行业成分等权收益" if group == "industry" else "东方财富概念板块指数日线",
                           "fund_flow": funding_coverage.get("source"), "fund_scope": funding_coverage.get("scope")}}
    pairs: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = [
        (board, by_fund.get(board[identity]) if by_price.get(board[identity]) else None) for board in boards
    ]
    pairs.extend((None, item) for item in fund_rows if item[identity] not in by_price)
    rows = []
    for board, cash in pairs:
        source = board or cash
        assert source is not None
        p = board or {}
        amounts = (cash or {}).get("fund_flow_days", [])
        selected = _window(p.get("windows", {}).get(str(window), {}), amounts, window)
        row = {**selected, "board_id": source["board_id"], "name": source["name"], "group": group,
               "code": source.get("code") or (cash or {}).get("code"),
               "rank": selected["price_rank"] if metric == "return" and direction == "up" else None,
               "signals": rotation_signals(p.get("state"), selected["return_pct"], selected["net_inflow_cny"]),
               "state_label": p.get("state_label"), "_price": p, "_amounts": amounts, "_fund_id": (cash or {}).get("board_id")}
        rows.append(row)
    payload["coverage"]["fund_observed_board_count"] = sum(row["net_inflow_cny"] is not None for row in rows)
    payload["coverage"]["same_window_pairs"] = sum(
        row["net_inflow_cny"] is not None and row["price_rank"] is not None for row in rows
    )
    if metric == "fund_flow":
        fund._rank_funds(rows, direction)
    elif direction == "down":
        price._matrix_decline_ranks([row for row in rows if row["return_pct"] is not None and row["return_pct"] < 0], limit=None)
    return payload, rows, archived


def _enrich_rows(rows: list[dict[str, Any]], metadata: dict[str, Any], archived: dict[str, Any],
                 snapshot: dict[str, Any] | None, days: tuple[date, ...], *, detailed: bool,
                 named: bool, cutoff: datetime | None) -> None:
    """沿用同窗口动能与同版本成分证据，按查询范围限制日序列长度。"""
    if not rows or not days:
        return
    latest = days[-1]
    group, window = metadata["group"], metadata["window"]
    lookback = min(len(days), MOMENTUM_LOOKBACK)
    dates = days[-lookback:]
    history: dict[date, dict[str, Any]] = {}
    ranks: dict[date, MomentumSession] = {}
    benchmark = archived.get("benchmark", {})
    if snapshot:
        key = str(window)
        for record in price._read_matrix_history(dates[:-1], group, cutoff=cutoff) + [snapshot]:
            day = record["trade_date"]
            previous = archived if day == latest else json.loads(record["summary_json"])
            base = previous["benchmark"]
            if base.get("code") and base.get("source") and record["rule_version"] == snapshot["rule_version"] and (base.get("code"), base.get("source")) == (
                benchmark.get("code"), benchmark.get("source")
            ):
                history[day] = previous
            if record.get("published_at") and record["published_at"].date() > latest:
                metadata["retrospective"] = True
            ranks[day] = {"benchmark": price._benchmark_identity(base.get("code"), base.get("source")),
                          "rule_version": record["rule_version"], "window_status": previous["window_status"].get(key, {}).get("status", "unavailable"),
                          "pool": previous["boards"].keys(), "ranks": {key_id: board["windows"].get(key, {}).get("rank")
                                                                     for key_id, board in previous["boards"].items()}}
    for row in rows:
        board = row.pop("_price")
        amounts = row.pop("_amounts")
        fund_id = row.pop("_fund_id")
        ident = row["board_id"]
        price_windows = board.get("windows", {})
        row["windows"] = [_window(price_windows.get(str(w), {}), amounts, w) for w in price.WINDOWS] if detailed else []
        for item in [row, *row["windows"]]:
            for field in ("return_pct", "excess_pp", "breadth_pct"):
                item[field] = _pct(item[field])
        if detailed:
            for field in ("sessions", "fund_observed_sessions", "fund_positive_sessions", "price_gap"):
                row.pop(field, None)
        if board:
            previous_boards = [history.get(day, {}).get("boards", {}).get(ident, {}) for day in dates]
            daily = [item.get("windows", {}).get("1", {}) for item in previous_boards]
            states = [_observation(history.get(day, {}), ident) for day in dates]
            state = states[-1].get("state")
            row["momentum"] = build_sector_momentum(dates, ranks, ident, top_n=3 if group == "concept" else 10)["momentum"]
            row["state_streak"] = _streak(dates, [item["state"] == state if item and state else None for item in states])
            for field, streak in (("excess_pp", "outperformance"), ("return_pct", "rise_streak")):
                row[streak] = _streak(dates, [value > 0 if item.get("rank") is not None and (value := item.get(field)) is not None
                                              else None for item in daily])
            if len(states) > 1:
                row["previous_state"] = states[-2].get("state_label")
            evidence = price._read_snapshot(latest, metadata["version"], ident, group, cutoff=cutoff) if detailed and named else None
            members = json.loads(evidence["board_evidence"]).get("windows", {}).get(str(window), {}).get("members", []) if evidence and evidence.get("board_evidence") else []
            row["participation"] = _participation(price_windows.get(str(window), {}), board, group, members)
            row["turnover"] = {key: board.get(key) for key in
                               ("amount", "amount_share_pct", "amount_share_change_pp", "amount_vs_avg5_pct") if board.get(key) is not None}
        else:
            daily, states = [{} for _ in dates], [{} for _ in dates]
        if detailed:
            net_by_day = {point["trade_date"]: point["net_inflow_cny"] for point in amounts}
            trail = [{"trade_date": str(day), "return_pct": _pct(item.get("return_pct")) if item.get("rank") is not None else None,
                      "excess_pp": _pct(item.get("excess_pp")) if item.get("rank") is not None else None,
                      "state": state_item.get("state"), "rank": ranks[day]["ranks"].get(ident) if day in ranks else None,
                      "net_inflow_cny": net_by_day.get(str(day))} for day, item, state_item in zip(dates, daily, states, strict=True)]
            row["timeline"] = trail if named else trail[-5:]
        params: dict[str, Any] = {"date": str(latest), "group": group, "window": window, "board_id": ident}
        if board:
            params.update(version=metadata["version"])
            if metadata["fund_version"]:
                params["comparison_version"] = metadata["fund_version"]
            if metadata["metric"] == "fund_flow" and metadata["fund_version"] and row["rank"] is not None:
                params.update(version=metadata["fund_version"], comparison_version=metadata["version"],
                              measure="fund_flow", board_id=fund_id, direction=metadata["direction"])
        else:
            params.update(version=metadata["fund_version"], measure="fund_flow", board_id=fund_id)
        row["evidence_link"] = "/sector-rotation?" + urlencode(params)


def query_rotation_context(*, trade_date: str, group: str, window: int, metric: str, direction: str, signal: str,
                           board_id: str, board_names: list[str] | None, version: str, fund_version: str, limit: int,
                           profile: str, known_at: str) -> dict[str, Any]:
    """读取一批对齐的板块证据，返回确切候选及有界上下文。"""
    if group not in {"all", *price.ROTATION_GROUPS} or type(window) is not int or window not in price.WINDOWS:
        raise ValueError("板块类别或交易日窗口不受支持")
    if metric not in {"return", "fund_flow"} or direction not in {"up", "down"} or profile not in {"brief", "analysis"}:
        raise ValueError("排行依据、方向或上下文档位不受支持")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("每组板块数量必须在 1 到 20 之间")
    if signal not in {"", "all", *ROTATION_SIGNALS}:
        raise ValueError("轮动变化筛选不受支持")
    if board_names is not None and (not isinstance(board_names, list) or not 1 <= len(board_names) <= _NAMED_LIMIT or board_id
        or any(not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 for name in board_names)):
        raise ValueError("请提供最多四个板块名称，或使用一个稳定板块标识")
    day = price._parse_trade_date(trade_date)
    cutoff = datetime.fromisoformat(known_at) if known_at else None
    if cutoff is not None and (cutoff.utcoffset() is None or (day and cutoff.astimezone(BEIJING).date() < day)):
        raise ValueError("轮动证据可见时间须包含时区且不得早于查询交易日")
    groups = tuple(price.ROTATION_GROUPS) if group == "all" else (group,)
    anchors = {key: price._read_snapshot(day, version, "", key, cutoff=cutoff) for key in groups}
    funds = {key: fund._read_anchor(day, key, fund_version, cutoff=cutoff, published_only=cutoff is not None) for key in groups}
    primary = funds if metric == "fund_flow" else anchors
    if day is None:
        day = max((record["trade_date"] for record in primary.values() if record), default=None)
    base = {"profile": profile, "metric": metric, "direction": direction, "signal": signal, "group": group, "mode": "daily",
            "window": window, "trade_date": str(day) if day else None, "known_at": cutoff.isoformat() if cutoff else None}
    if day is None:
        return {**base, "status": "unavailable", "reason": "该范围没有可用日终归档", "rows": []}
    try:
        days = get_calendar().verified_days().through(day)
    except ValueError:
        return {**base, "status": "unavailable", "reason": "无法核验指定交易日", "rows": []}
    detail = profile == "analysis"
    scopes = {}
    for key in groups:
        snapshot, cash = anchors[key], funds[key]
        if snapshot and snapshot["trade_date"] != day:
            snapshot = price._read_snapshot(day, version, "", key, cutoff=cutoff)
        if cash and cash["trade_date"] != day:
            cash = fund._read_anchor(day, key, fund_version, cutoff=cutoff, published_only=cutoff is not None)
        money = (fund.read_fund_windows((day,), key, max(price.WINDOWS) if detail else window,
                  version=fund._version(cash), include_days=True, cutoff=cutoff, published_only=cutoff is not None).get(day, {}) if cash else {})
        metadata, rows, archived = _scope(key, day, snapshot, money, window, direction, metric)
        scopes[key] = ({**base, **metadata}, rows, archived, snapshot)

    selected: set[str] = set()
    gaps: list[dict[str, Any]] = []
    pool = [row for _, rows, _, _ in scopes.values() for row in rows]
    for name in board_names or ([board_id] if board_id else []):
        normalized = sector_name_key(name)
        matches = [row for row in pool if normalized in {
            sector_name_key(value) for value in (row["name"], row["board_id"], row["code"], row["_fund_id"]) if value
        }]
        if not matches and board_names:
            matches = [row for row in pool if normalized.removesuffix("概念") == sector_name_key(row["name"]).removesuffix("概念")]
        if len(matches) == 1:
            selected.add(matches[0]["board_id"])
        else:
            gaps.append({"input": name, "reason": "板块名称存在歧义" if matches else "所选归档没有同名板块",
                         "candidates": [{key: match[key] for key in ("board_id", "name", "group")} for match in matches[:6]]})
    named = bool(board_id or board_names)
    output = {}
    for key, (metadata, rows, archived, snapshot) in scopes.items():
        if named:
            candidates = [row for row in rows if row["board_id"] in selected]
            if selected and not candidates and group == "all":
                continue
        elif signal and metric == "return" and direction == "up":
            candidates = [row for row in rows if row["signals"]]
        else:
            candidates = [row for row in rows if row["rank"] is not None]
        if signal not in {"", "all"}:
            candidates = [row for row in candidates if signal in row["signals"]]
        elif signal == "all" and not named:
            candidates = [row for row in candidates if row["signals"]]
        candidates.sort(key=lambda row: (row["rank"] is None, row["rank"] or 0, row["board_id"]))
        ceiling = _COMBINED_ANALYSIS_LIMIT if group == "all" else _ANALYSIS_LIMIT
        displayed = candidates if named else candidates[:min(limit, ceiling) if detail else limit]
        coverage = metadata["coverage"]
        observed = coverage["ranked_count"] if metric == "return" else coverage["fund_observed_board_count"]
        if signal == "divergence":
            observed = coverage["same_window_pairs"]
        elif signal and metric == "return" and direction == "up":
            state_count = sum(row["_price"].get("state") not in {None, "unverified"} for row in rows)
            observed = state_count + (coverage["same_window_pairs"] if signal == "all" else 0)
        _enrich_rows(displayed, metadata, archived, snapshot, days, detailed=detail, named=named, cutoff=cutoff)
        versions_ready = metadata["version"] is not None and metadata["fund_version"] is not None
        status = "unavailable" if not displayed and (not observed or (named and gaps)) else (
            "partial" if gaps or not versions_ready or any(row["price_rank"] is None or row["net_inflow_cny"] is None for row in displayed) else "ready")
        output[key] = {**metadata, "status": status, "rows": displayed, "unresolved": gaps,
                       "matched_count": len(candidates), "returned_count": len(displayed),
                       "reason": "没有可核验的指定板块或排行归档" if status == "unavailable" else
                                 "部分板块或价资指标缺少同窗证据" if status == "partial" else None}
    if group != "all":
        return output[group]
    statuses = {value["status"] for value in output.values()}
    return {**base, "status": next(iter(statuses)) if len(statuses) == 1 else "partial", "rows": [], "groups": output, "unresolved": gaps}
