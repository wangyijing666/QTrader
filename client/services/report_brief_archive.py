"""保存显式补全生成的历史盘前行情快照。"""
import json
from datetime import date, datetime
from typing import Any

from pymysql.err import IntegrityError, ProgrammingError  # type: ignore[import-untyped]

from client.infra import execution_evidence as observe
from client.services.db_pool import execute_query, execute_write
from client.services.report_dates import BEIJING, PREOPEN_END

CREATE_BRIEF_ARCHIVE = """
CREATE TABLE IF NOT EXISTS brief_market_archive (
    trade_date DATE NOT NULL PRIMARY KEY,
    report_json JSON NOT NULL COMMENT '历史晨报行情回算快照'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
CREATE_FORMAL_BRIEF_ARCHIVE = """
CREATE TABLE IF NOT EXISTS brief_formal_archive (
    trade_date DATE NOT NULL PRIMARY KEY,
    published_at DATETIME(6) NOT NULL,
    report_json JSON NOT NULL COMMENT '首次正式晨报及其板块观察'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def _read_archive_rows(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    """旧库首次补全前没有历史晨报快照表。"""
    try:
        return execute_query(sql, params)
    except ProgrammingError as error:
        if error.args[0] == 1146:
            return []
        raise


def read_formal_brief(day: date, known_by: datetime) -> dict[str, Any] | None:
    """按同日和可见时点读取首次正式出刊的原稿。"""
    rows = _read_archive_rows(
        "SELECT report_json,published_at FROM brief_formal_archive WHERE trade_date=%s AND published_at<=%s",
        (day, known_by.astimezone(BEIJING).replace(tzinfo=None)),
    )
    if not rows:
        return None
    report = json.loads(rows[0]["report_json"])
    if report.get("trade_date") != str(day) or report.get("mode") != "formal" or report.get("status") != "available":
        raise ValueError("正式晨报归档日期或状态不一致")
    return {**report, "published_at": rows[0]["published_at"].replace(tzinfo=BEIJING).isoformat(), "archived": True}


def publish_formal_brief(report: dict[str, Any], at: datetime) -> dict[str, Any]:
    """写入首份正式晨报，重复出刊读取同一原稿。"""
    local = at.astimezone(BEIJING)
    day = date.fromisoformat(report["trade_date"])
    if (day != local.date() or local.time() >= PREOPEN_END or report.get("mode") != "formal"
            or report.get("status") != "available" or date.fromisoformat(report["market_as_of"]) >= day):
        raise ValueError("正式晨报须在同日开盘前发布")
    execute_write(CREATE_FORMAL_BRIEF_ARCHIVE)
    with observe.span("storage", "brief.formal_archive", data={"trade_date": str(day)}) as write:
        try:
            inserted = execute_write(
                "INSERT INTO brief_formal_archive (trade_date,published_at,report_json) VALUES (%s,%s,%s)",
                (day, local.replace(tzinfo=None), json.dumps(report, ensure_ascii=False, allow_nan=False)),
            )
        except IntegrityError as error:
            if error.args[0] != 1062:
                raise
            inserted = 0
        if write is not None:
            if inserted:
                write.note_effect(status="committed", operation="brief.formal_archive.insert", trade_date=str(day))
            write.finish(data={"saved": bool(inserted)})
    frozen = read_formal_brief(day, datetime.now(BEIJING))
    if frozen is None:
        raise RuntimeError("正式晨报归档后未读到原稿")
    return frozen


def read_brief_archive(day: date) -> dict[str, Any] | None:
    """只读所选交易日的已归档盘前行情。"""
    rows = _read_archive_rows("SELECT report_json FROM brief_market_archive WHERE trade_date=%s", (day,))
    if not rows:
        return None
    payload = json.loads(rows[0]["report_json"])
    if payload["trade_date"] != str(day) or payload["mode"] != "market_recalculation":
        raise ValueError("历史晨报归档日期或类型不一致")
    return {**payload, "archived": True}


def formal_briefs_in_range(start: date, end: date, known_by: datetime) -> dict[date, dict[str, Any]]:
    """只读取月历所需的正式出刊时间和行情截止日。"""
    rows = _read_archive_rows(
        "SELECT trade_date,published_at,JSON_UNQUOTE(JSON_EXTRACT(report_json,'$.market_as_of')) AS market_as_of "
        "FROM brief_formal_archive WHERE trade_date >= %s AND trade_date < %s AND published_at <= %s",
        (start, end, known_by.astimezone(BEIJING).replace(tzinfo=None)),
    )
    return {r["trade_date"]: {"status": "generated", "market_as_of": r["market_as_of"],
                              "finished_at": str(r["published_at"])} for r in rows}


def brief_archive_dates_in_range(start: date, end: date) -> dict[date, str]:
    """读取左闭右开的日期范围内已保存快照的行情截止日。"""
    rows = _read_archive_rows(
        "SELECT trade_date, JSON_UNQUOTE(JSON_EXTRACT(report_json, '$.market_as_of')) AS market_as_of "
        "FROM brief_market_archive WHERE trade_date >= %s AND trade_date < %s", (start, end),
    )
    return {row["trade_date"]: row["market_as_of"] for row in rows}


def save_brief_archive(day: date, payload: dict[str, Any]) -> bool:
    """只插入同日有效的历史回算结果，重复请求保留首份快照。"""
    market_as_of = payload.get("market_as_of")
    if (payload.get("trade_date") != str(day) or payload.get("mode") != "market_recalculation"
            or payload.get("status") != "available" or not isinstance(market_as_of, str)
            or date.fromisoformat(market_as_of) >= day):
        raise ValueError("只能归档有效的同日盘前行情回算")
    execute_write(CREATE_BRIEF_ARCHIVE)
    report = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    with observe.span("storage", "brief.archive", data={"trade_date": str(day)}) as write:
        try:
            inserted = execute_write("INSERT INTO brief_market_archive (trade_date,report_json) VALUES (%s,%s)", (day, report))
        except IntegrityError as error:
            if error.args[0] != 1062:
                raise
            inserted = 0
        if write is not None:
            if inserted:
                write.note_effect(status="committed", operation="brief.archive.insert", trade_date=str(day))
            write.finish(data={"saved": bool(inserted)})
    return bool(inserted)
