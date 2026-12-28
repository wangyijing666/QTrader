"""Spec 113 执行证据只读接口，按本机来源和服务端主体授权。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from ipaddress import IPv6Address, ip_address
import logging
import os
import re
from typing import Any
from urllib.parse import urlsplit

from flask import Blueprint, Response, current_app, jsonify, request
from pymysql import MySQLError
from pymysql.err import InterfaceError, OperationalError
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from client.infra.evidence_lifecycle import maintenance_health
from client.infra.execution_evidence import capture_config, default_principal, record_integrity_failure, write_health
from client.infra.metrics import scrape_health
from client.infra.tracing import otlp_health
from client.services import app_config
from client.services import execution_evidence_storage as storage

observability_bp = Blueprint("observability", __name__)
logger = logging.getLogger(__name__)
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_STATUS = frozenset({"running", "succeeded", "failed", "cancelled", "interrupted"})
_ID = re.compile(r"[0-9a-f]{32}\Z")
_NONNEGATIVE = re.compile(r"(?:0|[1-9][0-9]{0,19})\Z")


def _error(code: int, message: str) -> tuple[Response, int]:
    return jsonify({"code": code, "ok": False, "msg": message, "data": None}), code


def _display(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: (
            value.replace(tzinfo=UTC).isoformat() if isinstance(value, datetime)
            else float(value) if isinstance(value, Decimal) else value
        )
        for key, value in row.items()
    }


def _result(data: dict[str, Any]) -> Response:
    return jsonify({"code": 200, "ok": True, "data": data})


def _is_loopback(value: str) -> bool:
    try:
        address = ip_address(value)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def _trusted_url(value: str, ports: tuple[int, ...], *, allow_path: bool = False) -> bool:
    if not value or any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return False
    try:
        url = urlsplit(value)
        expected = (
            url.scheme == "http" and url.hostname in _LOCAL_HOSTS and url.port in ports
            and url.username is None and url.password is None
        )
        return expected and (allow_path or not (url.path or url.query or url.fragment))
    except ValueError:
        return False


@observability_bp.before_request
def _authorize() -> tuple[Response, int] | None:
    """以实际回环连接和配置的前后端端口约束证据读取范围。"""
    backend_port, frontend_port = current_app.config["EXECUTION_EVIDENCE_PORTS"]
    if not _is_loopback(request.remote_addr or "") or not _trusted_url(
        "http://" + request.host, (backend_port, frontend_port),
    ):
        return _error(403, "执行证据只允许配置的本机服务读取")
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return _error(403, "跨站请求不能读取执行证据")
    for header in ("Origin", "Referer"):
        value = request.headers.get(header)
        if value is not None and not _trusted_url(value, (backend_port, frontend_port), allow_path=header == "Referer"):
            return _error(403, "请求来源不属于本机前端")
    return None


@observability_bp.after_request
def _private(response: Response) -> Response:
    """受控正文及索引禁用浏览器和中间缓存。"""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@observability_bp.errorhandler(ValueError)
def _invalid(error: ValueError) -> tuple[Response, int]:
    return _error(400, str(error))


@observability_bp.errorhandler(storage.EvidenceNotFound)
def _not_found(error: storage.EvidenceNotFound) -> tuple[Response, int]:
    return _error(404, str(error))


@observability_bp.errorhandler(storage.EvidenceAccessError)
def _forbidden(error: storage.EvidenceAccessError) -> tuple[Response, int]:
    return _error(403, str(error))


@observability_bp.errorhandler(storage.PayloadExpired)
def _expired(error: storage.PayloadExpired) -> tuple[Response, int]:
    return _error(410, str(error))


@observability_bp.errorhandler(storage.CorruptPayload)
def _corrupt(_: storage.CorruptPayload) -> tuple[Response, int]:
    record_integrity_failure()
    return _error(500, "证据正文完整性校验失败")


@observability_bp.errorhandler(MySQLError)
@observability_bp.errorhandler(DBAPIError)
@observability_bp.errorhandler(PoolTimeout)
def _database_failed(error: Exception) -> tuple[Response, int]:
    original = error.orig if isinstance(error, DBAPIError) else error
    logger.warning("查询执行证据失败 type=%s", type(original).__name__)
    if isinstance(original, (InterfaceError, OperationalError, PoolTimeout)):
        return _error(503, "执行证据数据库不可用")
    return _error(500, "执行证据查询失败")


def _id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ValueError("记录标识必须为 32 位小写十六进制")
    return value


def _uint(name: str, default: int, maximum: int, *, minimum: int = 0) -> int:
    value = request.args.get(name, str(default))
    if not _NONNEGATIVE.fullmatch(value) or not minimum <= int(value) <= maximum:
        raise ValueError(f"{name} 取值超出允许范围")
    return int(value)


def _text_param(name: str, maximum: int) -> str | None:
    value = request.args.get(name)
    if value is not None and (not value.strip() or len(value) > maximum):
        raise ValueError(f"{name} 参数无效")
    return value


def _utc(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or "T" not in value:
            raise ValueError("需要时区")
        return stamp.astimezone(UTC).replace(tzinfo=None)
    except (ValueError, OverflowError) as error:
        raise ValueError("时间必须为带时区的 ISO 8601 日期时间") from error


def _cursor() -> tuple[datetime, str] | None:
    raw = _text_param("cursor", 100)
    if raw is None:
        return None
    date, delimiter, identifier = raw.partition("|")
    if not delimiter:
        raise ValueError("游标格式无效")
    return _utc(date), _id(identifier)


def _page(rows: list[dict[str, Any]], limit: int, id_key: str) -> Response:
    items = [_display(row) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = f"{items[-1]['started_at']}|{items[-1][id_key]}"
    return _result({"items": items, "next_cursor": next_cursor})


@observability_bp.get("/executions")
def executions() -> Response:
    """列出当前主体的执行摘要。"""
    limit = _uint("limit", 50, 100, minimum=1)
    status = _text_param("status", 20)
    if status is not None and status not in _STATUS:
        raise ValueError("执行状态无效")
    start = _text_param("started_from", 64)
    end = _text_param("started_to", 64)
    lower, upper = _utc(start) if start else None, _utc(end) if end else None
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("开始时间晚于结束时间")
    rows = storage.list_traces(
        default_principal(), limit=limit + 1, entrypoint=_text_param("entrypoint", 64),
        session_id=_text_param("session_id", 160), status=status, started_from=lower,
        started_to=upper, before=_cursor(),
        task_run_id=_uint("task_run_id", 0, 2**64 - 1, minimum=1) if "task_run_id" in request.args else None,
    )
    return _page(rows, limit, "trace_id")


@observability_bp.get("/executions/<trace_id>")
def execution_detail(trace_id: str) -> Response:
    """读取执行、业务与证据三种状态及来源。"""
    return _result(_display(storage.read_trace(default_principal(), _id(trace_id))))


@observability_bp.get("/executions/<trace_id>/spans")
def execution_spans(trace_id: str) -> Response:
    """按稳定顺序读取节点页和正文索引。"""
    limit = _uint("limit", 100, 500, minimum=1)
    rows = storage.span_page(default_principal(), _id(trace_id), limit=limit + 1, after=_cursor())
    return _page(rows, limit, "span_id")


@observability_bp.get("/executions/<trace_id>/clarifications")
def execution_clarifications(trace_id: str) -> Response:
    """分页回读已归档的澄清发起轮和续答轮。"""
    limit = _uint("limit", 25, 100, minimum=1)
    rows = storage.clarification_links(
        default_principal(), _id(trace_id), limit=limit + 1, after_seq=_uint("after_seq", 0, 2**64 - 1),
    )
    items = [_display(row) for row in rows[:limit]]
    return _result({"items": items, "next_after_seq": items[-1]["seq"] if len(rows) > limit else None})


@observability_bp.get("/executions/<trace_id>/events")
def execution_events(trace_id: str) -> Response:
    """读取事件提交序列，不加载正文。"""
    limit = _uint("limit", 100, 500, minimum=1)
    span_id = request.args.get("span_id")
    rows = storage.event_page(
        default_principal(), _id(trace_id), limit=limit + 1, after_seq=_uint("after_seq", 0, 2**64 - 1),
        span_id=_id(span_id) if span_id is not None else None,
    )
    items = [_display(row) for row in rows[:limit]]
    return _result({"items": items, "next_after_seq": items[-1]["seq"] if len(rows) > limit else None})


@observability_bp.get("/executions/<trace_id>/payloads/<payload_id>")
def execution_payload(trace_id: str, payload_id: str) -> Response:
    """读取当前执行或已授权引用的一个完整 UTF-8 分块。"""
    return _result(storage.read_chunk(
        default_principal(), _id(trace_id), _id(payload_id), _uint("chunk", 0, 2**32 - 1),
    ))


@observability_bp.get("/health")
def health() -> Response:
    """读取核心存储以及外部指标和导出的独立运行状态。"""
    cutoff = storage.utc_now() - timedelta(seconds=capture_config().suspect_after_seconds)
    stale = storage.stale_trace_count(default_principal(), cutoff)
    configured = app_config.section("observability")
    return _result({
        "storage": {"connected": True, **_display(write_health()), "suspect_executions": stale,
                    "maintenance": _display(maintenance_health())},
        "external": {
            "prometheus_enabled": bool((configured.get("metrics") or {}).get("enabled", False)),
            "otlp_configured": bool((configured.get("tracing") or {}).get("endpoint")
                                    or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")),
            "prometheus": _display(scrape_health()),
            "otlp": _display(otlp_health()),
        },
    })
