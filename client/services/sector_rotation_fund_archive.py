"""按交易日保存和读取同一口径的板块主力资金净额。"""
from __future__ import annotations

import json
import re
from bisect import bisect_left
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlencode

from pymysql.err import IntegrityError, MySQLError  # type: ignore[import-untyped]

from client.services.db_pool import execute_query, execute_write, get_connection
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.sector_rotation_analysis import WINDOWS
from client.services.trading_calendar import get_calendar

CREATE_FUND_ARCHIVE = """
CREATE TABLE IF NOT EXISTS sector_rotation_fund_daily_archive (
    revision BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    board_group VARCHAR(16) NOT NULL,
    input_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    observed_at DATETIME(6) NOT NULL COMMENT '北京时间，本次获取已验证日终净额的时间',
    published_at DATETIME(6) NULL COMMENT '北京时间，归档正式发布时点',
    payload_json JSON NOT NULL COMMENT '当日板块池、人民币主力资金净额和取证范围',
    UNIQUE KEY uq_rotation_fund_daily_input (trade_date, board_group, input_hash),
    KEY idx_rotation_fund_daily_lookup (board_group, trade_date, observed_at, revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
_VERSION = re.compile(r"fund-r([1-9][0-9]{0,17})\Z")
_REASONS = {
    "fund_archive_missing": "该交易日暂无已核验的板块资金归档",
    "fund_version_missing": "指定的板块资金归档版本不存在",
    "fund_board_missing": "该资金归档中没有指定板块",
    "fund_window_incomplete": "该窗口缺少同一来源的完整日终主力资金净额",
}


class FundBoard(TypedDict):
    """来源已验证的当日板块及以人民币元计的主力资金净额。"""

    board_id: str
    name: str
    code: str
    net_inflow_cny: int | float | Decimal | None
    large_net_inflow_cny: NotRequired[int | float | Decimal | None]
    super_large_net_inflow_cny: NotRequired[int | float | Decimal | None]


class FundDay(TypedDict):
    """范围内的完整预期板块名录，包括暂无净额的板块。"""

    source: str
    scope: str
    boards: dict[str, FundBoard]
    reason: str | None


def _archive_read(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    try:
        return execute_query(sql, params)
    except MySQLError as error:
        if error.args[0] == 1146 or (error.args[0] == 1054 and "published_at" in sql):
            return []
        raise


@lru_cache(maxsize=1)
def _ensure_fund_archive() -> None:
    execute_write(CREATE_FUND_ARCHIVE)
    if not execute_query("SHOW COLUMNS FROM sector_rotation_fund_daily_archive LIKE %s", ("published_at",)):
        try:
            execute_write("ALTER TABLE sector_rotation_fund_daily_archive ADD COLUMN published_at DATETIME(6) NULL")
        except MySQLError as error:
            if error.args[0] != 1060:
                raise


def _money(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("主力资金净额需要人民币数值") from error
    if not amount.is_finite():
        raise ValueError("主力资金净额需要有限数值")
    return amount


def _packed_day(payload: FundDay) -> dict[str, Any]:
    if not payload["source"].strip() or not payload["scope"].strip():
        raise ValueError("板块资金归档需要明确的来源及范围")
    boards: dict[str, Any] = {}
    for board_id, board in payload["boards"].items():
        if not board_id or board_id != board["board_id"] or not board["code"].strip() or not board["name"].strip():
            raise ValueError("板块资金归档需要各板块已确认的标识、代码和名称")
        packed = dict(board)
        for field in ("net_inflow_cny", "large_net_inflow_cny", "super_large_net_inflow_cny"):
            if field in board:
                amount = _money(board[field])
                packed[field] = format(amount.normalize(), "f") if amount else "0" if amount is not None else None
        boards[board_id] = packed
    return {**payload, "boards": boards}


def _merge_day(prior: dict[str, Any], current: dict[str, Any], *, stale: bool) -> None:
    """从同日已有的名录补缺，保留已取得金额和板块身份。"""
    before, after = prior["boards"], current["boards"]
    if not before:
        return
    if _identity(prior) != _identity(current):
        raise ValueError("本次资金来源及范围与该日已冻结的口径不一致")
    merged = {}
    for board_id, old in before.items():
        item = after.get(board_id)
        amount = (item["net_inflow_cny"] if item and item["code"] == old["code"]
                  and (not stale or old["net_inflow_cny"] is None) else None)
        merged[board_id] = {**old, "net_inflow_cny": old["net_inflow_cny"] if amount is None else amount}
        if amount is not None and item:
            for field in ("large_net_inflow_cny", "super_large_net_inflow_cny"):
                if field in item or amount != old["net_inflow_cny"]:
                    merged[board_id][field] = item.get(field)
    current["boards"] = merged
    if all(item["net_inflow_cny"] is not None for item in merged.values()):
        current["reason"] = None
    elif merged == before:
        current["reason"] = prior["reason"]


def publish_fund_day(day: date, group: str, payload: FundDay, *, now: datetime) -> bool:
    """串行合并同日补缺，按输入指纹追加不可变修订。"""
    _check_query(group, 1)
    if now.tzinfo is None:
        raise ValueError("资金观测时间需要时区")
    local = now.astimezone(BEIJING)
    if day > local.date() or day == local.date() and local.time() < POSTCLOSE_START:
        raise ValueError("资金归档日期必须已收盘")
    stored = _packed_day(payload)
    _ensure_fund_archive()
    lock = f"qtrader.rotation.fund.{group}.{day}"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s,5)", (lock,))
            if cur.fetchone()[0] != 1:
                raise TimeoutError("该交易日的板块资金正在发布")
            try:
                cur.execute(
                    "SELECT payload_json,observed_at FROM sector_rotation_fund_daily_archive "
                    "WHERE board_group=%s AND trade_date=%s ORDER BY revision DESC LIMIT 1", (group, day),
                )
                prior = cur.fetchone()
                observed = local.replace(tzinfo=None)
                if prior is not None:
                    _merge_day(json.loads(prior[0]), stored, stale=observed < prior[1])
                    observed = max(observed, prior[1])
                body = json.dumps(stored, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
                ident = sha256(body.encode("utf-8")).hexdigest()
                try:
                    cur.execute(
                        "INSERT INTO sector_rotation_fund_daily_archive "
                        "(trade_date,board_group,input_hash,observed_at,published_at,payload_json) VALUES (%s,%s,%s,%s,%s,%s)",
                        (day, group, ident, observed, datetime.now(BEIJING).replace(tzinfo=None), body),
                    )
                except IntegrityError as error:
                    if error.args[0] != 1062:
                        raise
                    conn.rollback()
                    return False
                conn.commit()
            finally:
                cur.execute("SELECT RELEASE_LOCK(%s)", (lock,))
                cur.fetchone()
    finally:
        conn.close()
    return True


def _check_query(group: str, window: int, direction: str = "up") -> None:
    if group not in {"industry", "concept"} or window not in WINDOWS or direction not in {"up", "down"}:
        raise ValueError("板块资金查询类型、交易日窗口或方向不受支持")


def _parse_day(value: str) -> date | None:
    if not value:
        return None
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("板块资金交易日需要 YYYY-MM-DD 格式")
    return day


def _version(row: dict[str, Any]) -> str:
    return f"fund-r{row['revision']}"


def _read_anchor(day: date | None, group: str, version: str, *, cutoff: datetime | None = None,
                 published_only: bool = False) -> dict[str, Any] | None:
    where = ["board_group=%s"]
    params: list[Any] = [group]
    if day is not None:
        where.append("trade_date=%s")
        params.append(day)
    if cutoff is not None:
        where.append("published_at<=%s" if published_only else "observed_at<=%s")
        params.append(cutoff.astimezone(BEIJING).replace(tzinfo=None))
    if version:
        match = _VERSION.fullmatch(version)
        if match is None:
            return None
        where.append("revision=%s")
        params.append(int(match[1]))
    query = ("SELECT revision,trade_date,observed_at,payload_json FROM sector_rotation_fund_daily_archive "
             "WHERE revision=(SELECT revision FROM sector_rotation_fund_daily_archive "
             f"WHERE {' AND '.join(where)} ORDER BY trade_date DESC, revision DESC LIMIT 1)")
    rows = _archive_read(query, tuple(params))
    return rows[0] if rows else None


def _read_fund_days(days: tuple[date, ...], group: str, *, cutoff: datetime | None = None,
                    published_only: bool = False) -> dict[date, dict[str, Any]]:
    if not days:
        return {}
    marks = ",".join(["%s"] * len(days))
    timing = (" AND published_at<=%s" if published_only else " AND observed_at<=%s") if cutoff is not None else ""
    values = (cutoff.astimezone(BEIJING).replace(tzinfo=None),) if cutoff is not None else ()
    rows = _archive_read(
        "SELECT a.trade_date,a.revision,a.observed_at,a.payload_json FROM sector_rotation_fund_daily_archive a "
        "JOIN (SELECT MAX(revision) AS revision FROM sector_rotation_fund_daily_archive "
        f"WHERE board_group=%s AND trade_date IN ({marks}){timing} GROUP BY trade_date) recent ON recent.revision=a.revision",
        (group, *days, *values),
    )
    return {row["trade_date"]: row for row in rows}


def list_fund_coverage(days: tuple[date, ...], group: str) -> dict[date, set[str]]:
    """列出已观察到确切日终净额的当日板块，实际的零也算已观察。"""
    _check_query(group, 1)
    return {day: {board_id for board_id, item in json.loads(row["payload_json"])["boards"].items()
                  if item["net_inflow_cny"] is not None}
            for day, row in _read_fund_days(days, group).items()}


def read_fund_days(days: tuple[date, ...], group: str) -> dict[date, dict[str, Any]]:
    """供后台补缺与月历查询读取逐日范围、冻结板块、金额和归档版本。"""
    _check_query(group, 1)
    result = {}
    for day, row in _read_fund_days(days, group).items():
        payload = json.loads(row["payload_json"])
        for item in payload["boards"].values():
            item["net_inflow_cny"] = _money(item["net_inflow_cny"])
        result[day] = {**payload, "version": _version(row)}
    return result


def _identity(payload: dict[str, Any]) -> tuple[str, str]:
    return payload["source"], payload["scope"]


def _project_window(sessions: tuple[date, ...], window: int, group: str, anchor: dict[str, Any],
                    payloads: dict[date, dict[str, Any]], *, include_days: bool = False) -> dict[str, Any]:
    day, revision = anchor["trade_date"], _version(anchor)
    payload = payloads[day]
    source, scope = _identity(payload)
    compatible = {d: payloads[d]["boards"] for d in sessions
                  if d in payloads and _identity(payloads[d]) == (source, scope)}
    rows = []
    for board_id, board in payload["boards"].items():
        values = []
        for session in sessions:
            item = compatible.get(session, {}).get(board_id)
            values.append(_money(item["net_inflow_cny"]) if item and item["code"] == board["code"] else None)
        observed = [amount for amount in values if amount is not None]
        amount = sum(observed, Decimal(0)) if len(observed) == window else None
        query = urlencode({"mode": "daily", "measure": "fund_flow", "date": str(day), "group": group,
                           "window": window, "board_id": board_id, "version": revision,
                           "direction": "down" if amount is not None and amount < 0 else "up"})
        row = {
            "board_id": board_id, "name": board["name"], "code": board["code"], "group": group, "rank": None,
            "net_inflow_cny": amount, "return_pct": None, "excess_pp": None, "breadth_pct": None,
            "state_label": ("待核验" if amount is None else "净流出" if amount < 0 else "净流入" if amount > 0 else "净额为零"),
            "evidence_link": "/sector-rotation?" + query,
        }
        if window == 1:
            for field in ("large_net_inflow_cny", "super_large_net_inflow_cny"):
                if (part := _money(board.get(field))) is not None:
                    row[field] = float(part)
        if include_days:
            row["fund_flow_days"] = [{"trade_date": str(session), "net_inflow_cny": float(value) if value is not None else None}
                                      for session, value in zip(sessions, values)]
        rows.append(row)
    board_count = len(rows)
    known = sum(row["net_inflow_cny"] is not None for row in rows)
    status = "ready" if known and known == board_count else "partial" if known else "unavailable"
    return {"status": status, "reason": (payload["reason"] or _REASONS["fund_window_incomplete"])
            if status != "ready" else None, "reason_code": "fund_window_incomplete" if status != "ready" else None,
            "coverage": {"source": source, "scope": scope, "board_count": board_count, "ranked_count": 0,
                         "observed_board_count": known},
            "rows": rows}


def _rank_funds(rows: list[dict[str, Any]], direction: str) -> list[dict[str, Any]]:
    sign = 1 if direction == "up" else -1
    candidates = sorted((row for row in rows if row["net_inflow_cny"] is not None and row["net_inflow_cny"] * sign > 0),
                        key=lambda row: (-row["net_inflow_cny"] * sign, row["board_id"]))
    prior: Decimal | None = None
    rank = 0
    for position, row in enumerate(candidates, 1):
        value = row["net_inflow_cny"]
        if value != prior:
            rank, prior = position, value
        row["rank"] = rank
    return candidates


def _numbered(row: dict[str, Any]) -> dict[str, Any]:
    value = row["net_inflow_cny"]
    return {**row, "net_inflow_cny": float(value) if value is not None else None}


def read_fund_windows(days: tuple[date, ...], group: str, window: int, *, version: str = "", include_days: bool = False,
                      cutoff: datetime | None = None, published_only: bool = False) -> dict[date, dict[str, Any]]:
    """批量读取收益榜的同窗净额，保留零和负值，并允许最后一日固定修订。"""
    _check_query(group, window)
    if not days:
        return {}
    try:
        sessions = get_calendar().verified_days().days
    except ValueError:
        return {}
    positions = {day: pos for day in days if (pos := bisect_left(sessions, day)) < len(sessions) and sessions[pos] == day}
    if not positions:
        return {}
    selected = sessions[max(0, min(positions.values()) - window + 1):max(positions.values()) + 1]
    pinned = days[-1] if version else None
    options: dict[str, Any] = {"cutoff": cutoff} if cutoff is not None else {}
    if published_only:
        options["published_only"] = True
    records = _read_fund_days(tuple(day for day in selected if day != pinned), group, **options)
    if pinned is not None and pinned in positions and (anchor := _read_anchor(pinned, group, version, **options)) is not None:
        records[pinned] = anchor
    payloads = {day: json.loads(row["payload_json"]) for day, row in records.items()}
    result = {}
    for day, pos in positions.items():
        if day in records:
            selected_days = sessions[max(0, pos - window + 1):pos + 1]
            projected = _project_window(selected_days, window, group, records[day], payloads, include_days=include_days)
            observed = max((stamp for date in selected_days if date in records and (stamp := records[date].get("observed_at"))),
                           default=None)
            result[day] = {"version": _version(records[day]), "coverage": projected["coverage"],
                           "observed_at": observed.replace(tzinfo=BEIJING).isoformat() if observed else None,
                           "rows": [_numbered(row) for row in projected["rows"]]}
            if include_days:
                result[day]["day_versions"] = {str(session): _version(records[session])
                                               for session in selected_days if session in records}
    return result


def _missing(day: date | None, group: str, window: int, version: str, reason_code: str) -> dict[str, Any]:
    return {"metric": "fund_flow", "trade_date": str(day) if day is not None else None,
            "window": window, "group": group, "mode": "daily", "status": "unavailable", "version": version or None,
            "reason_code": reason_code, "reason": _REASONS[reason_code], "rows": [], "coverage": {}}


def query_fund_rotation(*, group: str = "industry", trade_date: str = "", window: int = 5,
                        board_id: str = "", version: str = "", limit: int | None = 8,
                        direction: str = "up") -> dict[str, Any]:
    """读取指定交易日版本及同口径累计净额，查询单板块时提供逐日金额。"""
    _check_query(group, window, direction)
    if limit is not None and not 1 <= limit <= 20:
        raise ValueError("板块资金榜单条数需要在 1 至 20 之间")
    requested = _parse_day(trade_date)
    anchor = _read_anchor(requested, group, version)
    if anchor is None:
        return _missing(requested, group, window, version, "fund_version_missing" if version else "fund_archive_missing")
    day = anchor["trade_date"]
    sessions = get_calendar().verified_days().through(day)[-window:]
    records = {**_read_fund_days(sessions[:-1], group), day: anchor}
    payloads = {d: json.loads(row["payload_json"]) for d, row in records.items()}
    revision = _version(anchor)
    if board_id and board_id not in payloads[day]["boards"]:
        return _missing(day, group, window, revision, "fund_board_missing")
    result = _project_window(sessions, window, group, anchor, payloads, include_days=bool(board_id))
    rows = result["rows"]
    ranked = _rank_funds(rows, direction)
    result["coverage"]["ranked_count"] = len(ranked)
    if board_id:
        board = next(row for row in rows if row["board_id"] == board_id)
        amount = board["net_inflow_cny"]
        if amount is None:
            result.update(status="unavailable", reason_code="fund_window_incomplete", reason=_REASONS["fund_window_incomplete"])
        elif amount != 0 and (amount < 0) != (direction == "down"):
            result["coverage"]["ranked_count"] = len(_rank_funds(rows, "down" if amount < 0 else "up"))
        result["rows"] = [_numbered(board)]
    elif limit is None:
        remaining = sorted((row for row in rows if row["rank"] is None), key=lambda row: row["board_id"])
        result["rows"] = [_numbered(row) for row in (*ranked, *remaining)]
    else:
        result["rows"] = [_numbered(row) for row in ranked[:limit]]
    return {**result, "metric": "fund_flow", "trade_date": str(day), "version": revision, "window": window,
            "group": group, "mode": "daily", "benchmark": None,
            "as_of": datetime.combine(day, POSTCLOSE_START, BEIJING).isoformat()}


def query_fund_matrix(*, group: str = "industry", trade_date: str = "", window: int = 5,
                      version: str = "", direction: str = "up") -> dict[str, Any]:
    """一次批量读取五列各自需要的全部日终净额，按方向展示前十名。"""
    _check_query(group, window, direction)
    requested = _parse_day(trade_date)
    anchor = _read_anchor(requested, group, version)
    day = anchor["trade_date"] if anchor is not None else requested
    if day is None:
        return {"metric": "fund_flow", "direction": direction, "columns": []}
    sessions = get_calendar().verified_days().through(day)[-(window + 4):]
    records = _read_fund_days(sessions[:-1], group)
    if anchor is not None:
        records[day] = anchor
    payloads = {d: json.loads(row["payload_json"]) for d, row in records.items()}
    columns: list[dict[str, Any]] = []
    for position in reversed(range(max(0, len(sessions) - 5), len(sessions))):
        end = sessions[position]
        record = records.get(end)
        if record is None:
            reason = "fund_version_missing" if end == day and version else "fund_archive_missing"
            columns.append({"date": str(end), "status": "unavailable", "reason": _REASONS[reason],
                            "version": None, "rows": []})
            continue
        selected = sessions[max(0, position + 1 - window):position + 1]
        result = _project_window(selected, window, group, record, payloads)
        ranked = _rank_funds(result["rows"], direction)
        result["coverage"]["ranked_count"] = len(ranked)
        reason = result["reason"]
        if not ranked and result["status"] != "unavailable":
            reason = "所选窗口无资金净流出板块" if direction == "down" else "所选窗口无资金净流入板块"
        columns.append({"date": str(end), "status": result["status"], "reason": reason, "version": _version(record),
                        "coverage": result["coverage"], "rows": [_numbered(row) for row in ranked if row["rank"] <= 10]})
    return {"metric": "fund_flow", "direction": direction, "columns": columns}
