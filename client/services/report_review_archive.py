"""Spec 112：按日读取复盘归档，历史首次补建只插入，不更新已有记录。"""
import json
import logging
from datetime import date, datetime
from typing import Any

from pymysql.err import IntegrityError, ProgrammingError  # type: ignore[import-untyped]

from client.infra import execution_evidence as observe
from client.services.db_pool import execute_query, execute_write
from client.services.report_dates import BEIJING
from client.services.report_positions import load_position_snapshot

logger = logging.getLogger(__name__)
PUBLIC_REVIEW_SCHEMA = "public_market_v1"

CREATE_REVIEW_ARCHIVE = """
CREATE TABLE IF NOT EXISTS review_daily_archive (
    trade_date DATE NOT NULL PRIMARY KEY,
    report_json JSON NOT NULL COMMENT '复盘生成时的指标、证据和分层状态'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def _read_optional_table(sql: str, params: tuple) -> list[dict[str, Any]]:
    """旧库尚无新表时表示未生成；其他数据库错误照常向上传递。"""
    try:
        return execute_query(sql, params)
    except ProgrammingError as exc:
        if exc.args[0] == 1146:
            return []
        raise


def has_review_archive(day: date) -> bool:
    """检查所选日期的新旧公开市场报告。"""
    return any(_read_optional_table(sql, (day,)) for sql in (
        "SELECT 1 FROM review_daily_archive WHERE trade_date=%s LIMIT 1",
        "SELECT 1 FROM review_market_daily WHERE trade_date=%s LIMIT 1",
    ))


def read_public_review_archive(day: date, known_by: datetime) -> dict[str, Any] | None:
    """按可见截点读取新报告或旧归档的公共行情字段。"""
    rows = _read_optional_table(
        """SELECT CASE WHEN JSON_UNQUOTE(JSON_EXTRACT(report_json,'$.schema_version'))=%s THEN report_json
                    ELSE JSON_OBJECT(
                        'trade_date',JSON_EXTRACT(report_json,'$.trade_date'),
                        'generated_at',JSON_EXTRACT(report_json,'$.generated_at'),
                        'mode',JSON_EXTRACT(report_json,'$.mode'),
                        'coverage',JSON_EXTRACT(report_json,'$.coverage'),
                        'market',JSON_EXTRACT(report_json,'$.analysis.analysis.market'),
                        'market_as_of',JSON_EXTRACT(report_json,'$.analysis.analysis.market_as_of'),
                        'indices',JSON_EXTRACT(report_json,'$.layers.market.data.indices')) END AS report_json
           FROM review_daily_archive WHERE trade_date=%s""",
        (PUBLIC_REVIEW_SCHEMA, day),
    )
    if rows:
        report = json.loads(rows[0]["report_json"])
        if report.get("trade_date") != str(day):
            raise ValueError("归档内容日期与所选日期不一致")
        if not (timestamp := report.get("generated_at")):
            return None
        stamp = datetime.fromisoformat(timestamp)
        if stamp.utcoffset() is None or stamp > known_by:
            return None
        if report.get("schema_version") == PUBLIC_REVIEW_SCHEMA:
            return {"trade_date": str(day), "status": "archived", "report": report}
        if report.get("market_as_of") == str(day) and report.get("market"):
            return {"trade_date": str(day), "status": "legacy", "report": {
                "trade_date": str(day), "mode": report.get("mode"), "generated_at": timestamp,
                "coverage": report.get("coverage"),
                "sections": {"market": {"status": "ready", "data": report["market"],
                                         "indices": report.get("indices") or [], "legacy": True}},
                "pending": [],
            }}
    legacy_rows = _read_optional_table(
        "SELECT indices_json,breadth_json,created_at FROM review_market_daily WHERE trade_date=%s AND created_at<=%s",
        (day, known_by.astimezone(BEIJING).replace(tzinfo=None)),
    )
    if not legacy_rows:
        return None
    row = legacy_rows[0]
    return {"trade_date": str(day), "status": "legacy", "report": {
        "trade_date": str(day), "generated_at": row["created_at"].replace(tzinfo=BEIJING).isoformat(),
        "sections": {"market": {"status": "ready", "legacy": True, "data": {},
                                 "indices": json.loads(row["indices_json"] or "[]"),
                                 "legacy_breadth": json.loads(row["breadth_json"] or "{}")}},
        "pending": [],
    }}


def read_legacy_plan_layer(day: date) -> dict[str, Any] | None:
    """在独立计划入口读取旧复盘曾冻结的同日条件与提醒。"""
    rows = _read_optional_table(
        """SELECT JSON_EXTRACT(report_json,'$.layers.plans.data') AS data
           FROM review_daily_archive WHERE trade_date=%s""", (day,),
    )
    payload = json.loads(rows[0]["data"]) if rows and rows[0]["data"] else None
    if not isinstance(payload, dict) or payload.get("date") != str(day):
        return None
    if any(item.get("review_date") != str(day) for item in payload.get("items", [])):
        raise ValueError("计划历史层含其他交易日")
    return payload


def _legacy_layers(day: str) -> dict[str, Any]:
    """读取旧层，适配其兼容读接口并保留读取失败状态。"""
    from client.services.market_review import get_market_review
    from client.services.plan_review import list_reviews
    from client.services.stock_review import get_stock_reviews

    layers: dict[str, Any] = {}
    for name, read in (("market", get_market_review), ("stocks", get_stock_reviews), ("plans", list_reviews)):
        failed = False

        def query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
            nonlocal failed
            try:
                # 最旧的计划归档没有版本列；旧规则明细仍应可读。
                if name == "plans":
                    columns = execute_query("SHOW COLUMNS FROM plan_reviews LIKE %s", ("versions_json",))
                    if not columns:
                        sql = sql.replace("versions_json FROM", "NULL AS versions_json FROM")
                return execute_query(sql, params)
            except Exception:
                failed = True
                raise

        try:
            data = read(day, query_fn=query)
            if failed:
                layers[name] = {"status": "read_failed", "data": None}
            elif data.get("created_at") or data.get("items"):
                if ((data.get("date") != day) or
                        any(item.get("review_date", item.get("trade_date")) != day for item in data.get("items", []))):
                    raise ValueError("旧复盘层返回其他日期")
                layers[name] = {"status": "legacy", "data": data}
            else:
                layers[name] = {"status": "not_generated", "data": None}
        except Exception as exc:
            logger.warning("旧复盘层读取失败 %s %s：%s", day, name, exc)
            layers[name] = {"status": "read_failed", "data": None}
    return layers


def read_review_archive(day: date) -> dict[str, Any]:
    """仅查指定日期，无需交易日历、现仓或行情计算。"""
    key = str(day)
    try:
        rows = _read_optional_table("SELECT report_json FROM review_daily_archive WHERE trade_date=%s", (day,))
        if rows:
            payload = json.loads(rows[0]["report_json"])
            if payload["trade_date"] != key:
                raise ValueError("归档内容日期与查询日期不一致")
            return {"trade_date": key, "status": "archived", "report": payload}
    except Exception as exc:
        logger.warning("复盘归档读取失败 %s：%s", key, exc)
        return {"trade_date": key, "status": "read_failed", "report": None}

    layers = _legacy_layers(key)
    if any(layer["status"] == "legacy" for layer in layers.values()):
        status = "legacy"
    elif any(layer["status"] == "read_failed" for layer in layers.values()):
        status = "read_failed"
    else:
        status = "not_archived"
    try:
        snapshot = load_position_snapshot(day)
        layer = {"status": "available" if snapshot else "position_unverified",
                 "source": snapshot.source if snapshot else None,
                 "read_at": snapshot.read_at.isoformat() if snapshot else None}
    except ProgrammingError as exc:
        layer = {"status": "position_unverified" if exc.args[0] == 1146 else "read_failed"}
    except Exception as exc:
        logger.warning("复盘持仓截面读取失败 %s：%s", key, exc)
        layer = {"status": "read_failed"}
    return {"trade_date": key, "status": status, "report": None, "layers": dict(layers, positions=layer)}


def save_first_historical_review(day: date, report: dict[str, Any]) -> dict[str, Any]:
    """完整重算结果只有无归档时允许首次写入；否则返回独立预览。"""
    if report.get("mode") != "historical_recalculation":
        raise ValueError("只允许归档历史重算结果")
    return save_review_archive(day, report)


def save_review_archive(day: date, report: dict[str, Any]) -> dict[str, Any]:
    """当日和历史复盘共用按日冻结的首次写入。"""
    key = str(day)
    if (report.get("trade_date") != key or report.get("mode") not in {"formal", "historical_recalculation"}
            or report.get("status") != "ready"):
        raise ValueError("只允许归档所选日期已就绪的复盘结果")
    execute_write(CREATE_REVIEW_ARCHIVE)
    payload = json.dumps(report, ensure_ascii=False, allow_nan=False)
    # 公开市场与计划分别归档。主键协调并发的首次出稿。
    public = report.get("schema_version") == PUBLIC_REVIEW_SCHEMA
    check_market = "WHERE NOT EXISTS (SELECT 1 FROM review_market_daily WHERE trade_date=%s)"
    other_layers = (" AND NOT EXISTS (SELECT 1 FROM review_stock_daily WHERE trade_date=%s)"
                    " AND NOT EXISTS (SELECT 1 FROM plan_reviews WHERE review_date=%s)")
    with observe.span("storage", "review.archive", data={"trade_date": key}) as write:
        try:
            inserted = execute_write(
                "INSERT INTO review_daily_archive (trade_date,report_json) SELECT %s,%s FROM DUAL "
                + check_market + ("" if public else other_layers),
                (day, payload, day) if public else (day, payload, day, day, day),
            )
        except IntegrityError as exc:
            if exc.args[0] != 1062:
                raise
            inserted = 0
        if write is not None:
            if inserted:
                write.note_effect(status="committed", operation="review.archive.insert", trade_date=key)
            write.finish(data={"saved": bool(inserted)})
    return {"trade_date": key, "status": "archived" if inserted else "preview",
            "saved": bool(inserted), "report": report}


def review_archive_dates(limit: int) -> list[str]:
    """列出独立于旧复盘层而存在的归档日期。"""
    rows = _read_optional_table(
        "SELECT trade_date FROM review_daily_archive ORDER BY trade_date DESC LIMIT %s", (limit,),
    )
    legacy = _read_optional_table(
        "SELECT trade_date FROM review_market_daily ORDER BY trade_date DESC LIMIT %s", (limit,),
    )
    return sorted({str(row["trade_date"]) for row in (*rows, *legacy)}, reverse=True)[:limit]


def review_dates_in_range(start: date, end: date) -> dict[date, str]:
    """在左闭右开的日期范围内读取完整归档和旧版复盘日期，不读取报表正文。"""
    legacy = _read_optional_table(
        "SELECT trade_date FROM review_market_daily WHERE trade_date >= %s AND trade_date < %s", (start, end),
    )
    dates = {row["trade_date"]: "legacy" for row in legacy}
    rows = _read_optional_table(
        """SELECT trade_date AS day, CASE WHEN JSON_UNQUOTE(JSON_EXTRACT(report_json,'$.schema_version'))=%s
               THEN 'archived' ELSE 'legacy' END AS status
           FROM review_daily_archive WHERE trade_date >= %s AND trade_date < %s""",
        (PUBLIC_REVIEW_SCHEMA, start, end),
    )
    dates.update((row["day"], row["status"]) for row in rows)
    return dates
