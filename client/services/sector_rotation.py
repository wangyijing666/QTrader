"""Spec 117 板块日终计算、不可变 MySQL 归档与统一只读查询。"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from pymysql.err import IntegrityError, ProgrammingError  # type: ignore[import-untyped]

from client.services.db_pool import execute_query, execute_write
from client.services.report_dates import BEIJING, POSTCLOSE_START, session_coverage
from client.services.report_market_data import load_analysis_input
from client.services.sector_rotation_analysis import (
    REASONS, RULE_VERSION, WINDOWS, build_sector_rotation, rotation_fingerprint, rotation_market_sessions,
)
from client.services.sector_rotation_momentum import MOMENTUM_LOOKBACK, MomentumSession, build_sector_momentum
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays, get_calendar

if TYPE_CHECKING:
    from client.services.sector_rotation_input_repair import IndustryRotationRepair
    from client.services.sector_rotation_concepts import ConceptRotationSources

ROTATION_GROUPS = {"industry": "行业", "concept": "概念"}

CREATE_ARCHIVE = """
CREATE TABLE IF NOT EXISTS sector_rotation_daily_archive (
    revision BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    trade_date DATE NOT NULL,
    board_group VARCHAR(16) NOT NULL,
    rule_version VARCHAR(32) NOT NULL,
    input_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    observed_at DATETIME(6) NOT NULL COMMENT '北京时间，行情与入库记录的取证上限',
    published_at DATETIME(6) NOT NULL COMMENT '北京时间，归档正式可读时间',
    status VARCHAR(16) NOT NULL,
    summary_json JSON NOT NULL COMMENT '榜单、排名历史、板块成交额和来源覆盖',
    evidence_json JSON NOT NULL COMMENT '冻结板块映射、各窗行情和比较凭据',
    PRIMARY KEY (revision),
    UNIQUE KEY uq_sector_rotation_input (trade_date, board_group, rule_version, input_hash),
    KEY idx_sector_rotation_publish (board_group, trade_date, observed_at, revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_REASONS = {
    **REASONS,
    "archive_missing": "该交易日尚无已发布的板块日终轮动结果",
    "version_missing": "指定的轮动归档版本不存在",
    "board_missing": "该归档中没有指定的板块",
    "window_not_archived": "此归档版本缺少该收益窗口，补全后可查询新修订",
    "group_evidence_missing": "部分板块类型尚无可用排名",
    "market_not_closed": "该交易日尚未收盘",
    "not_trading_day": "所选日期不是交易日",
    "future_date": "所选日期尚未到达",
    "industry_mapping_unavailable": "缺少可核验的 A 股行业分类",
}
_VERSION = re.compile(r"(?P<rule>[0-9]+(?:\.[0-9]+)+)-r(?P<revision>[1-9][0-9]{0,17})\Z")


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _archive_read(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    """旧库从未发布轮动时没有归档表，只读入口保持无归档状态。"""
    try:
        return execute_query(sql, params)
    except ProgrammingError as error:
        if error.args[0] == 1146:
            return []
        raise


def _version(row: dict[str, Any]) -> str:
    return f"{row['rule_version']}-r{row['revision']}"


def _stamp(value: datetime) -> str:
    return value.replace(tzinfo=BEIJING).isoformat()


def _as_of(day: date) -> str:
    return datetime.combine(day, POSTCLOSE_START, BEIJING).isoformat()


def _parse_trade_date(trade_date: str) -> date | None:
    if not trade_date:
        return None
    parsed = date.fromisoformat(trade_date)
    if str(parsed) != trade_date:
        raise ValueError("轮动交易日需要 YYYY-MM-DD 格式")
    return parsed


def _empty(reason_code: str, *, mode: str = "daily", day: date | None = None, group: str = "industry",
           window: int = 5, slot: str = "", version: str = "") -> dict[str, Any]:
    return {
        "status": "unavailable", "reason": _REASONS[reason_code], "reason_code": reason_code,
        "trade_date": str(day) if day is not None else None, "mode": mode, "group": group,
        "window": window, "slot": slot or None, "as_of": None, "published_at": None, "benchmark": None,
        "version": version or None, "coverage": {}, "rows": [],
    }


def _read_snapshot(day: date | None, version: str, board_id: str, group: str, *,
                   include_evidence: bool = False, cutoff: datetime | None = None) -> dict[str, Any] | None:
    columns = "trade_date,rule_version,revision,published_at,observed_at,status,summary_json"
    params: list[Any] = []
    if board_id:
        columns += ",JSON_EXTRACT(evidence_json,%s) AS board_evidence"
        params.append("$." + json.dumps(board_id))
    if include_evidence:
        columns += ",evidence_json AS stored_evidence"
    revision_query = "SELECT revision FROM sector_rotation_daily_archive WHERE board_group=%s"
    params.append(group)
    if day is not None:
        revision_query += " AND trade_date=%s"
        params.append(day)
    if cutoff is not None:
        revision_query += " AND published_at<=%s"
        params.append(cutoff.astimezone(BEIJING).replace(tzinfo=None))
    if version:
        match = _VERSION.fullmatch(version)
        if match is None:
            return None
        revision_query += " AND rule_version=%s AND revision=%s"
        params.extend((match["rule"], int(match["revision"])))
    # 先对版本索引排序，再按主键读取大 JSON，避免归档正文占用排序内存。
    revision_query += " ORDER BY trade_date DESC, observed_at DESC, revision DESC LIMIT 1"
    rows = _archive_read(
        f"SELECT {columns} FROM sector_rotation_daily_archive WHERE revision=({revision_query})",
        tuple(params),
    )
    return rows[0] if rows else None


def _public(row: dict[str, Any], window: int, board_id: str, limit: int | None, group: str, *,
            include_momentum: bool = False) -> dict[str, Any]:
    payload = json.loads(row["summary_json"])
    day, version = row["trade_date"], _version(row)
    boards = payload["boards"]
    if board_id and board_id not in boards:
        return _empty("board_missing", day=day, group=group, window=window, version=version)
    key = str(window)
    if key not in payload["window_status"]:
        return _empty("window_not_archived", day=day, group=group, window=window, version=version)
    selected = [boards[board_id]] if board_id else list(boards.values())
    entries = []
    for values in selected:
        metrics = values["windows"][key]
        board = {name: value for name, value in values.items() if name != "windows"}
        query = urlencode({"mode": "daily", "date": str(day), "group": group, "window": window,
                           "board_id": board["board_id"], "version": version})
        entries.append({**board, **metrics, "evidence_link": "/sector-rotation?" + query})
    if board_id and row.get("board_evidence") is not None:
        entries[0]["evidence"] = json.loads(row["board_evidence"])
    entries.sort(key=lambda item: (item["rank"] is None, item["rank"] or 0, item["board_id"]))
    if not board_id and limit is not None:
        entries = entries[:limit]
    benchmark = dict(payload["benchmark"])
    benchmark["return_pct"] = benchmark.pop("windows")[key]
    coverage = {**payload["coverage"], "ranked_count": payload["coverage"]["window_counts"][key]}
    reasons = Counter(metrics["reason"] for board in boards.values()
                      if (metrics := board["windows"][key])["rank"] is None and metrics.get("reason"))
    coverage["unranked_reasons"] = [{"reason": reason, "count": count} for reason, count in reasons.most_common()]
    status = payload["window_status"][key]
    if board_id and entries[0]["reason_code"]:
        status = {"status": "partial", "reason_code": entries[0]["reason_code"], "reason": entries[0]["reason"]}
    if entries and include_momentum:
        _attach_momentum(entries, day, row["rule_version"], payload, window, group, detail=bool(board_id))
    return {
        **status, "trade_date": str(day), "mode": "daily", "group": group, "slot": None,
        "window": window, "as_of": _as_of(day), "published_at": _stamp(row["published_at"]),
        "observed_at": _stamp(row["observed_at"]), "benchmark": benchmark, "version": version,
        "coverage": coverage, "rows": entries, "archive_status": row["status"],
    }


def query_sector_rotation(*, mode: str = "daily", trade_date: str = "", group: str = "all", window: int = 5,
                          board_id: str = "", slot: str = "", version: str = "",
                          limit: int | None = 8, include_momentum: bool = True,
                          cutoff: datetime | None = None) -> dict[str, Any]:
    """只读已发布快照，指定日期或版本只读取完全匹配的记录。"""
    if mode not in {"daily", "intraday"} or group not in (*ROTATION_GROUPS, "all") or window not in WINDOWS:
        raise ValueError("板块轮动模式、板块类型或交易日窗口不受支持")
    if limit is not None and not 1 <= limit <= 20:
        raise ValueError("板块榜单条数必须在 1 到 20 之间")
    parsed = _parse_trade_date(trade_date)
    if group == "all" and board_id:
        group = "concept" if board_id.startswith("concept-") else "industry"
    kinds = tuple(ROTATION_GROUPS) if group == "all" else (group,)
    if mode == "intraday":
        from client.services.sector_rotation_intraday import read_intraday

        if version or (cutoff is not None and cutoff.utcoffset() is None):
            raise ValueError("盘中查询使用观察时点和带时区的可见时间")
        now = datetime.now(BEIJING)
        local = min(now, cutoff.astimezone(BEIJING)) if cutoff else now
        day = parsed or local.date()
        try:
            calendar = get_calendar().verified_days()
        except ValueError:
            calendar = VerifiedTradingDays("", ())
        outputs = {kind: read_intraday(day, kind, slot, board_id, limit, now=local, calendar=calendar) for kind in kinds}
        if group != "all":
            return outputs[group]
        available = [scope for scope in outputs.values() if scope["status"] != "unavailable"]
        public = {**(available[0] if available else outputs["industry"]), "group": "all", "groups": outputs}
        if available and any(scope["status"] != "ready" for scope in outputs.values()):
            public.update(status="partial", reason_code="group_evidence_missing", reason=_REASONS["group_evidence_missing"])
        return public
    options = {"cutoff": cutoff} if cutoff is not None else {}
    snapshots = {kind: _read_snapshot(parsed, version, board_id, kind, **options) for kind in kinds}
    if parsed is None and group == "all" and not version:
        parsed = max((row["trade_date"] for row in snapshots.values() if row is not None), default=None)
        for kind, row in snapshots.items():
            if row is not None and row["trade_date"] != parsed:
                snapshots[kind] = _read_snapshot(parsed, version, board_id, kind, **options)
    outputs = {
        kind: _public(row, window, board_id, limit, kind, include_momentum=include_momentum) if row is not None else
        _empty("version_missing" if version else "archive_missing", day=parsed, group=kind, window=window,
               version=version)
        for kind, row in snapshots.items()
    }
    if group != "all":
        return outputs[group]
    available = [output for output in outputs.values() if output["status"] != "unavailable"]
    result = {**(available[0] if available else outputs["industry"]), "group": "all", "groups": outputs}
    if available and any(output["status"] != "ready" for output in outputs.values()):
        result.update(status="partial")
        if result["reason_code"] is None:
            result.update(reason_code="group_evidence_missing", reason=_REASONS["group_evidence_missing"])
    return result


def _read_momentum_sessions(days: tuple[date, ...], group: str, window: int) -> dict[date, MomentumSession]:
    """按交易日和类型读取最新归档的排名投影，避免加载归档正文和成分证据。"""
    if not days:
        return {}
    marks = ",".join(["%s"] * len(days))
    rows = _archive_read(
        "SELECT a.trade_date,a.rule_version,b.board_id,b.rank_number,"
        "JSON_UNQUOTE(JSON_EXTRACT(a.summary_json,%s)) AS window_status,"
        "JSON_UNQUOTE(JSON_EXTRACT(a.summary_json,'$.benchmark.code')) AS benchmark_code,"
        "JSON_UNQUOTE(JSON_EXTRACT(a.summary_json,'$.benchmark.source')) AS benchmark_source "
        "FROM sector_rotation_daily_archive a JOIN "
        "(SELECT revision, ROW_NUMBER() OVER (PARTITION BY trade_date ORDER BY observed_at DESC, revision DESC) AS position "
        f"FROM sector_rotation_daily_archive WHERE board_group=%s AND trade_date IN ({marks})) recent "
        "ON recent.revision=a.revision AND recent.position=1 "
        "JOIN JSON_TABLE(a.summary_json, '$.boards.*' COLUMNS(board_id VARCHAR(128) PATH '$.board_id', "
        f"rank_number INT PATH '$.windows.\"{window}\".rank')) AS b",
        (f'$.window_status."{window}".status', group, *days),
    )
    ranks: dict[date, dict[str, int | None]] = {}
    snapshots = {}
    for row in rows:
        session = row["trade_date"]
        ranks.setdefault(session, {})[row["board_id"]] = row["rank_number"]
        snapshots[session] = row
    return {
        session: MomentumSession(rule_version=row["rule_version"], window_status=row["window_status"] or "unavailable",
                                 ranks=ranks[session], pool=ranks[session].keys(),
                                 benchmark=_benchmark_identity(row["benchmark_code"], row["benchmark_source"]))
        for session, row in snapshots.items()
    }


def _benchmark_identity(code: str | None, source: str | None) -> str | None:
    return f"{code}:{source}" if code and source else None


def _attach_momentum(entries: list[dict[str, Any]], day: date, rule: str, payload: dict[str, Any],
                     window: int, group: str, *, detail: bool) -> None:
    """以当前选中归档为最后一日，向前统计同口径历史。"""
    try:
        days = get_calendar().verified_days().through(day)[-MOMENTUM_LOOKBACK:]
    except ValueError:
        return
    sessions = _read_momentum_sessions(days[:-1], group, window)
    key = str(window)
    boards = payload["boards"]
    benchmark = payload["benchmark"]
    sessions[day] = MomentumSession(
        rule_version=rule, window_status=payload["window_status"][key]["status"],
        ranks={board_id: board["windows"][key]["rank"] for board_id, board in boards.items()}, pool=boards.keys(),
        benchmark=_benchmark_identity(benchmark.get("code"), benchmark.get("source")),
    )
    threshold = 3 if group == "concept" else 10
    for entry in entries:
        evidence = build_sector_momentum(days, sessions, entry["board_id"], top_n=threshold)
        entry["momentum"] = evidence["momentum"]
        if detail:
            entry["momentum_history"] = evidence["momentum_history"]


def _read_matrix_history(days: tuple[date, ...], group: str, *, cutoff: datetime | None = None) -> list[dict[str, Any]]:
    """按索引确定每个交易日的最新修订，再仅批量读取榜单摘要。"""
    if not days:
        return []
    marks = ",".join(["%s"] * len(days))
    timing = " AND published_at<=%s" if cutoff is not None else ""
    values = (cutoff.astimezone(BEIJING).replace(tzinfo=None),) if cutoff is not None else ()
    return _archive_read(
        "SELECT a.trade_date,a.rule_version,a.revision,a.published_at,a.summary_json FROM sector_rotation_daily_archive a JOIN "
        "(SELECT revision, ROW_NUMBER() OVER (PARTITION BY trade_date ORDER BY observed_at DESC, revision DESC) AS position "
        f"FROM sector_rotation_daily_archive WHERE board_group=%s AND trade_date IN ({marks}){timing}) recent "
        "ON recent.revision=a.revision AND recent.position=1",
        (group, *days, *values),
    )


def _read_daily_returns(days: tuple[date, ...], group: str, boards: set[str]) -> dict[date, dict[str, float]]:
    """仅批量投影排行榜所需板块的已归档单日涨跌幅。"""
    if not days or not boards:
        return {}
    day_marks = ",".join(["%s"] * len(days))
    board_marks = ",".join(["%s"] * len(boards))
    rows = _archive_read(
        "SELECT a.trade_date,b.board_id,b.daily_return FROM sector_rotation_daily_archive a JOIN "
        "(SELECT revision, ROW_NUMBER() OVER (PARTITION BY trade_date ORDER BY observed_at DESC, revision DESC) AS position "
        f"FROM sector_rotation_daily_archive WHERE board_group=%s AND trade_date IN ({day_marks})) recent "
        "ON recent.revision=a.revision AND recent.position=1 "
        "JOIN JSON_TABLE(a.summary_json, '$.boards.*' COLUMNS(board_id VARCHAR(128) PATH '$.board_id', "
        "daily_return DOUBLE PATH '$.windows.\"1\".return_pct')) AS b "
        f"WHERE b.daily_return IS NOT NULL AND b.board_id IN ({board_marks})",
        (group, *days, *sorted(boards)),
    )
    result: dict[date, dict[str, float]] = {}
    for row in rows:
        result.setdefault(row["trade_date"], {})[row["board_id"]] = row["daily_return"]
    return result


def _attach_matrix_rises(columns: list[dict[str, Any]], dates: tuple[date, ...],
                         daily: dict[date, dict[str, float]], group: str, *, board_id_field: str = "board_id") -> None:
    """按格子对应日期向前核对连涨连跌，遇到缺口按已知下界显示。"""
    if not daily:
        return
    boards = {key for column in columns for entry in column["rows"] if (key := entry.get(board_id_field))}
    older: tuple[date, ...] = ()
    if boards.intersection(board for board, value in daily.get(dates[0], {}).items() if value != 0):
        try:
            older = get_calendar().verified_days().through(dates[0])[-MOMENTUM_LOOKBACK:-1]
        except ValueError:
            pass
        daily.update(_read_daily_returns(older, group, boards))
    days = older + dates
    for column, day in zip(columns, reversed(dates)):
        as_of = days.index(day) + 1
        for entry in column["rows"]:
            board_id = entry.get(board_id_field)
            if board_id is None:
                continue
            initial = daily.get(day, {}).get(board_id)
            if initial is None:
                continue
            if initial == 0:
                entry.update(rise_streak=0, rise_streak_is_lower_bound=False,
                             fall_streak=0, fall_streak_is_lower_bound=False)
                continue
            count = 0
            rising = initial > 0
            for compared in reversed(days[max(0, as_of - MOMENTUM_LOOKBACK):as_of]):
                value = daily.get(compared, {}).get(board_id)
                if value is None or value == 0 or (value > 0) != rising:
                    lower_bound = value is None
                    break
                count += 1
            else:
                lower_bound = True
            entry.update(rise_streak=count if rising else 0, rise_streak_is_lower_bound=rising and lower_bound,
                         fall_streak=0 if rising else count, fall_streak_is_lower_bound=not rising and lower_bound)


def _matrix_decline_ranks(entries: list[dict[str, Any]], limit: int | None = 10) -> list[dict[str, Any]]:
    """按负的绝对区间收益重排名次，保留截止名次的并列。"""
    entries.sort(key=lambda item: (item["return_pct"], item["board_id"]))
    previous_return: float | None = None
    ranked: list[dict[str, Any]] = []
    rank = 0
    for position, entry in enumerate(entries, 1):
        value = entry["return_pct"]
        if value != previous_return:
            if limit is not None and position > limit:
                break
            rank, previous_return = position, value
        entry["rank"] = rank
        ranked.append(entry)
    return ranked


def query_sector_rotation_matrix(*, trade_date: str = "", version: str = "", window: int = 5,
                                 group: str = "industry", direction: str = "up") -> dict[str, Any]:
    """按真实开市日读取五列独立归档，锚定列可固定到指定修订。"""
    if group not in ROTATION_GROUPS or window not in WINDOWS:
        raise ValueError("板块类型或交易日窗口不受支持")
    if direction not in {"up", "down"}:
        raise ValueError("板块排行方向必须为 up 或 down")
    requested = _parse_trade_date(trade_date)
    anchor = _read_snapshot(requested, version, "", group)
    day = anchor["trade_date"] if anchor is not None else requested
    if day is None:
        return {"columns": [], "direction": direction}

    anchor_payload = json.loads(anchor["summary_json"]) if anchor is not None else {}
    frozen = tuple(sorted(date.fromisoformat(d) for d in anchor_payload.get("rank_pool", {})))
    if frozen and frozen[-1] == day and anchor_payload.get("calendar_source") == VERIFIED_SOURCE:
        days = frozen[-5:]
    else:
        days = get_calendar().verified_days().through(day)[-5:]

    snapshots = {row["trade_date"]: row for row in _read_matrix_history(days[:-1], group)}
    if anchor is not None:
        snapshots[day] = anchor
    columns: list[dict[str, Any]] = []
    daily: dict[date, dict[str, float]] = {}
    key = str(window)
    for session in reversed(days):
        snapshot = snapshots.get(session)
        if snapshot is None:
            reason = "version_missing" if session == day and version else "archive_missing"
            columns.append({"date": str(session), "status": "unavailable", "reason": _REASONS[reason],
                            "version": None, "rows": []})
            continue
        payload = anchor_payload if session == day else json.loads(snapshot["summary_json"])
        returns = {board["board_id"]: value for board in payload["boards"].values()
                   if (value := board["windows"].get("1", {}).get("return_pct")) is not None}
        if returns:
            daily[session] = returns
        if key not in payload["window_status"]:
            columns.append({"date": str(session), "status": "unavailable", "reason": _REASONS["window_not_archived"],
                            "version": _version(snapshot), "rows": []})
            continue
        entries: list[dict[str, Any]] = []
        has_rank = False
        for board in payload["boards"].values():
            metrics = board["windows"].get(key, {})
            rank = metrics.get("rank")
            if rank is None:
                continue
            has_rank = True
            value = metrics["return_pct"]
            if direction == "down":
                if value is None or value >= 0:
                    continue
            elif rank > 10:
                continue
            entries.append({
                "board_id": board["board_id"], "name": board["name"], "rank": rank,
                "return_pct": value, "excess_pp": metrics["excess_pp"],
                "breadth_pct": metrics["breadth_pct"], "state_label": board["state_label"],
            })
        if direction == "down":
            entries = _matrix_decline_ranks(entries)
        else:
            entries.sort(key=lambda item: (item["rank"], item["board_id"]))
        status = payload["window_status"][key]
        reason = ("当日无下跌板块" if direction == "down" and has_rank and not entries
                  else status["reason"])
        columns.append({"date": str(session), "status": status["status"], "reason": reason,
                        "version": _version(snapshot), "rows": entries})
    _attach_matrix_rises(columns, days, daily, group)
    return {"columns": columns, "direction": direction}


def _unique_boards(rows: list[dict[str, Any]], identity: str) -> dict[str, dict[str, Any] | None]:
    """为当日板块建立唯一索引，重复身份保留待核验。"""
    indexed: dict[str, dict[str, Any] | None] = {}
    for board in rows:
        key = board[identity]
        indexed[key] = None if key in indexed else board
    return indexed


def attach_rotation_comparison(result: dict[str, Any], *, group: str, window: int, metric: str, version: str) -> None:
    """按同组同日同窗读取另一项归档指标，仅补数值和证据引用。"""
    if group not in ROTATION_GROUPS:
        raise ValueError("双指标排行需要指定行业或概念")
    is_matrix = "columns" in result
    outputs = ({date.fromisoformat(column["date"]): column for column in result["columns"]} if is_matrix
               else {date.fromisoformat(result["trade_date"]): result} if result.get("trade_date") else {})
    if not outputs:
        return
    days = tuple(sorted(outputs))
    daily: dict[date, dict[str, float]] = {}
    comparison: dict[date, dict[str, Any]]
    if metric == "fund_flow":
        snapshots = _read_matrix_history(days[:-1] if version else days, group)
        if version and (anchor := _read_snapshot(days[-1], version, "", group)) is not None:
            snapshots.append(anchor)
        comparison = {}
        for snapshot in snapshots:
            day = snapshot["trade_date"]
            stored = json.loads(snapshot["summary_json"])["boards"]
            rows = []
            day_returns = {}
            for board in stored.values():
                metrics = board["windows"].get(str(window), {})
                rows.append({"board_id": board["board_id"], "name": board["name"],
                             "return_pct": metrics.get("return_pct") if metrics.get("rank") is not None else None})
                if is_matrix and (close_change := board["windows"].get("1", {}).get("return_pct")) is not None:
                    day_returns[board["board_id"]] = close_change
            if day_returns:
                daily[day] = day_returns
            comparison[day] = {"version": _version(snapshot), "rows": rows}
        field = "return_pct"
    else:
        from client.services.sector_rotation_fund_archive import read_fund_windows

        comparison = read_fund_windows(days, group, window, version=version)
        field = "net_inflow_cny"

    identity = "board_id" if group == "concept" else "name"
    for day, output in outputs.items():
        peer = comparison.get(day, {})
        output["comparison_version"] = peer.get("version")
        if field == "net_inflow_cny":
            output["comparison_coverage"] = peer.get("coverage")
        found = _unique_boards(peer.get("rows", []), identity)
        counts = Counter(row[identity] for row in output.get("rows", []))
        for row in output.get("rows", []):
            key = row[identity]
            counterpart = (found.get(key) or {}) if counts[key] == 1 else {}
            row[field] = counterpart.get(field)
            row["comparison_board_id"] = counterpart.get("board_id")
    if daily:
        _attach_matrix_rises([outputs[day] for day in reversed(days)], days, daily, group, board_id_field="comparison_board_id")


def _publish(day: date, now: datetime, payload: dict[str, Any], evidence: dict[str, Any],
             fingerprint: str, group: str) -> tuple[dict[str, Any], bool]:
    """由 MySQL 唯一键同时处理重试和并发提交，不覆盖已发布修订。"""
    execute_write(CREATE_ARCHIVE)
    observed = now.astimezone(BEIJING).replace(tzinfo=None)
    published = max(observed, datetime.now(BEIJING).replace(tzinfo=None))
    rule_version = payload.get("rule_version", RULE_VERSION)
    try:
        inserted = execute_write(
            "INSERT INTO sector_rotation_daily_archive "
            "(trade_date,board_group,rule_version,input_hash,observed_at,published_at,status,summary_json,evidence_json) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (day, group, rule_version, fingerprint, observed, published, payload["status"], _json(payload), _json(evidence)),
        )
    except IntegrityError as error:
        if error.args[0] != 1062:
            raise
        inserted = 0
    rows = execute_query(
        "SELECT trade_date,rule_version,revision,published_at,observed_at,status,summary_json "
        "FROM sector_rotation_daily_archive WHERE trade_date=%s AND board_group=%s AND rule_version=%s AND input_hash=%s",
        (day, group, rule_version, fingerprint),
    )
    if not rows:
        raise RuntimeError("板块轮动归档提交后缺少对应修订")
    return rows[0], bool(inserted)


def _merge_repaired_windows(prior: dict[str, Any], prior_evidence: dict[str, Any], payload: dict[str, Any],
                            evidence: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """在旧归档的板块范围内仅更新已补证窗口，保留原有完整窗口的记录。"""
    old_boards, new_boards = prior["boards"], payload["boards"]
    if old_boards.keys() != new_boards.keys():
        return None
    old_windows, new_windows = prior["window_status"], payload["window_status"]
    prior_counts = prior["coverage"]["window_counts"]
    new_counts = payload["coverage"]["window_counts"]
    accepted: set[str] = set()
    for key, window in new_windows.items():
        old_window = old_windows.get(key, {})
        if (old_window.get("status") == "ready" or new_counts[key] < prior_counts.get(key, 0)
                or (old_window.get("status") == "partial" and window["status"] == "unavailable")):
            continue
        if any(board["windows"].get(key, {}).get("rank") is not None
               and new_boards[board_id]["windows"][key]["rank"] is None for board_id, board in old_boards.items()):
            continue
        accepted.add(key)
        old_windows[key] = window
        prior_counts[key] = new_counts[key]
        prior["benchmark"]["windows"][key] = payload["benchmark"]["windows"][key]
        for board_id, board in old_boards.items():
            board["windows"][key] = new_boards[board_id]["windows"][key]
            prior_evidence[board_id]["windows"][key] = evidence[board_id]["windows"][key]
            if key == "5":
                board["rank_history"] = new_boards[board_id]["rank_history"]
                prior_evidence[board_id]["rank_history"] = evidence[board_id]["rank_history"]
        if key == "5":
            prior["rank_pool"] = payload["rank_pool"]

    if not accepted:
        return prior, prior_evidence
    if {"1", "5"} <= accepted:
        for board_id, board in old_boards.items():
            for field in ("state", "state_label", "rank_jump", "dispersion"):
                board[field] = new_boards[board_id][field]
            for field in ("comparison", "dispersion"):
                if field in evidence[board_id]:
                    prior_evidence[board_id][field] = evidence[board_id][field]
    ready = all(old_windows.get(str(window), {}).get("status") == "ready" for window in WINDOWS)
    prior["rule_version"] = payload.get("rule_version", RULE_VERSION)
    prior["status"] = "ready" if ready else "partial"
    prior["reason_code"] = None if ready else "partial_coverage"
    prior["reason"] = None if ready else "部分收益窗口仍有数据或凭据缺口"
    coverage = prior["coverage"]
    coverage["ranked_count"] = prior_counts.get("5", 0)
    missing = {day for item in old_windows.values() for day in item.get("diagnostics", {}).get("missing_dates", [])}
    if not ready and any(item.get("status") != "ready" and "diagnostics" not in item for item in old_windows.values()):
        missing.update(coverage.get("missing_dates", []))
    coverage["missing_dates"] = sorted(missing)
    if ready:
        coverage["failed_sources"] = []
    return prior, prior_evidence


def compute_sector_rotation(day: date, calendar: VerifiedTradingDays, *, now: datetime,
                            group: str = "industry", sources: ConceptRotationSources | None = None,
                            windows: tuple[int, ...] = WINDOWS,
                            repair: IndustryRotationRepair | None = None) -> dict[str, Any]:
    """在后台依据可信日历和板块行情证据生成目标交易日轮动归档。"""
    if now.tzinfo is None or group not in ROTATION_GROUPS or not windows or not set(windows) <= set(WINDOWS):
        raise ValueError("板块轮动需要有效类型、收益窗口及带时区的生成时间")
    local = now.astimezone(BEIJING)
    if day > local.date():
        return _empty("future_date", day=day, group=group)
    if calendar.source != VERIFIED_SOURCE or not calendar.days or not calendar.days[0] <= day <= calendar.days[-1]:
        return _empty("calendar_unverified", day=day, group=group)
    if day not in calendar.days:
        return _empty("not_trading_day", day=day, group=group)
    if day == local.date() and local.time() < POSTCLOSE_START:
        return _empty("market_not_closed", day=day, group=group)
    prior = _read_snapshot(day, "", "", group, include_evidence=True)
    stored = json.loads(prior["summary_json"]) if prior else None
    stored_evidence = json.loads(prior["stored_evidence"]) if prior else {}
    selected = (tuple(window for window in windows if stored["window_status"].get(str(window), {}).get("status") != "ready")
                if stored else WINDOWS)
    if prior and not selected:
        return {**_public(prior, 5, "", None, group), "status": prior["status"], "archived": False}
    if group == "concept":
        from client.services.sector_rotation_concepts import build_concept_rotation

        frozen = {
            item["board_code"]: item["member_snapshot"]
            for item in stored_evidence.values() if item.get("member_snapshot")
        }
        payload, evidence, fingerprint = build_concept_rotation(day, calendar, now=local, sources=sources,
                                                                frozen_members=frozen, windows=selected)
        if payload["status"] == "unavailable" and not prior:
            return {**_empty("source_failed", day=day, group=group), "coverage": payload["coverage"],
                    "reason": payload["reason"], "reason_code": payload["reason_code"], "archived": False,
                    "version": None}
    else:
        inputs = load_analysis_input(calendar.through(day), known_by=local, market_sessions=rotation_market_sessions(selected))
        if stored:
            frozen_mapping = {code: board["name"] for board_id, board in stored["boards"].items()
                              for code in stored_evidence[board_id]["mapped_members"]}
            inputs = replace(inputs, industry=frozen_mapping)
        if repair is not None and not inputs.failures and session_coverage(inputs.days, day, inputs.counts).ready:
            inputs, states, origins = repair.prepare(inputs, selected)
            if repair.cancel():
                return {**_empty("source_failed", day=day), "reason_code": "cancelled", "reason": "行业轮动核验已停止"}
            if inputs.known_by is not None:
                local = max(local, inputs.known_by)
            payload, evidence, fingerprint = build_sector_rotation(inputs, calendar.source, windows=selected,
                                                                    trade_states=states, price_sources=origins)
        else:
            payload, evidence, fingerprint = build_sector_rotation(inputs, calendar.source, windows=selected)
        payload["coverage"].update(
            classification_mode="historical" if day == local.date() else "current_classification",
            mapping_date=str(local.date()),
        )
        if not payload["coverage"]["market_ready"] or not payload["coverage"]["board_count"]:
            reason = ("source_failed" if inputs.failures else "market_coverage" if not payload["coverage"]["market_ready"]
                      else "industry_mapping_unavailable")
            if prior:
                return {**_public(prior, 5, "", None, group), "status": prior["status"], "archived": False,
                        "reason_code": reason, "reason": _REASONS[reason]}
            return {**_empty(reason, day=day), "coverage": payload["coverage"], "archived": False}
    if prior and stored is not None:
        merged = _merge_repaired_windows(stored, stored_evidence, payload, evidence)
        if merged is None:
            return {**_public(prior, 5, "", None, group), "status": prior["status"], "archived": False,
                    "reason_code": "board_pool_changed", "reason": "本次板块名录与归档不一致，保留历史版本"}
        payload, evidence = merged
        if payload == json.loads(prior["summary_json"]) and evidence == json.loads(prior["stored_evidence"]):
            return {**_public(prior, 5, "", None, group), "status": prior["status"], "archived": False}
        fingerprint = rotation_fingerprint(payload, evidence)
    row, inserted = _publish(day, local, payload, evidence, fingerprint, group)
    return {**_public(row, 5, "", None, group), "status": row["status"], "reason": payload["reason"],
            "reason_code": payload["reason_code"], "archived": inserted}


def list_sector_rotation_archives(start: date, end: date, group: str = "industry") -> dict[str, Any]:
    """读取左闭右开范围内每个交易日最新的同类归档摘要。"""
    if end <= start:
        raise ValueError("轮动归档查询终止日期必须晚于起始日期")
    rows = _archive_read(
        "SELECT trade_date,rule_version,revision,published_at,observed_at,status,"
        "JSON_EXTRACT(summary_json,'$.coverage') AS coverage, "
        "JSON_EXTRACT(summary_json,'$.window_status') AS window_status, "
        "JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.reason')) AS reason, "
        "JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.reason_code')) AS reason_code "
        "FROM sector_rotation_daily_archive a WHERE board_group=%s AND trade_date >= %s AND trade_date < %s "
        "AND NOT EXISTS (SELECT 1 FROM sector_rotation_daily_archive b WHERE b.board_group=a.board_group "
        "AND b.trade_date=a.trade_date AND (b.observed_at>a.observed_at OR "
        "(b.observed_at=a.observed_at AND b.revision>a.revision))) ORDER BY trade_date",
        (group, start, end),
    )
    return {
        str(row["trade_date"]): {
            "status": row["status"], "reason": None if row["reason"] == "null" else row["reason"],
            "reason_code": None if row["reason_code"] == "null" else row["reason_code"],
            "version": _version(row), "as_of": _as_of(row["trade_date"]),
            "published_at": _stamp(row["published_at"]), "coverage": json.loads(row["coverage"]),
            "window_status": json.loads(row["window_status"]) if row["window_status"] else {},
        }
        for row in rows
    }
