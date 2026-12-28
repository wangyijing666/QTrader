"""交易计划持久化审批（109-SPEC）：MySQL 状态与计划版本的唯一提交边界。"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import cache
from typing import Any

import pymysql
from pymysql.cursors import DictCursor
from pymysql.err import IntegrityError

from client.infra.agent_observability import record_plan_approval
from client.infra import execution_evidence as observe
from client.services.approval_gate import new_gate
from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.plan_conditions import PreviewInput, normalize_plan
from client.services.trade_plan import (
    ensure_plan_schema, plan_now, read_plan_volumes, using_plan_account, write_plan_version,
)
from db_config import DB_CONFIG

logger = logging.getLogger(__name__)
_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS trade_plan_approval (
    execution_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    interrupt_id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    state ENUM('pending','saved','cancelled','expired','failed') NOT NULL DEFAULT 'pending',
    pending_session VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin
        GENERATED ALWAYS AS (IF(state='pending', session_id, NULL)) STORED,
    created_at DATETIME(6) NOT NULL,
    ready_at DATETIME(6) NOT NULL,
    expires_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    trace_id VARCHAR(64) DEFAULT NULL,
    preview JSON NOT NULL COMMENT '服务端生成的预览',
    plan_row JSON NOT NULL COMMENT '持仓基准和证据快照',
    confirmed_payload JSON DEFAULT NULL COMMENT '规范化后的可编辑字段',
    plan_version_id BIGINT UNSIGNED DEFAULT NULL,
    error_kind VARCHAR(32) DEFAULT NULL,
    UNIQUE KEY idx_plan_approval_pending_session (pending_session),
    KEY idx_plan_approval_session (session_id, ready_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划人工审批记录'
"""


class PlanConfirmationPending(ValueError):
    """同一会话已有可确认的交易计划。"""


class ApprovalNotFound(LookupError):
    """会话、执行或预览版本不匹配。"""


class ApprovalConflict(ValueError):
    """请求试图修改审批终态。"""

    def __init__(self, state: str) -> None:
        super().__init__("确认门已处理或过期")
        self.state = state


class ApprovalCommitUnknown(RuntimeError):
    """审批事务已请求提交，客户端无法确认提交结果。"""


@contextmanager
def _transaction() -> Iterator[DictCursor]:
    """审批连接单独限制网络和行锁等待，不污染业务连接池的会话设置。"""
    conn = pymysql.connect(**DB_CONFIG, connect_timeout=3, read_timeout=8,
                           write_timeout=5, cursorclass=DictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute("SET SESSION innodb_lock_wait_timeout=3, lock_wait_timeout=3, "
                        "transaction_isolation='READ-COMMITTED'")
            conn.begin()
            yield cur
        try:
            conn.commit()
        except Exception as error:
            raise ApprovalCommitUnknown("审批事务提交结果待核对") from error
    finally:
        conn.close()


@cache
def ensure_approval_schema() -> None:
    """为旧库增量建审批表；调用方必须在审批事务外执行。"""
    with _transaction() as cur:
        cur.execute(_CREATE_SQL)


def _record(event: str, row: dict[str, Any]) -> None:
    """审计不采集预览、持仓或证据正文。"""
    record_plan_approval(event, execution_id=row["execution_id"], session_id=row["session_id"],
                         origin_trace_id=row.get("trace_id"), plan_version_id=row.get("plan_version_id"),
                         state=row.get("state"), error_kind=row.get("error_kind"))


def _expire(cur: DictCursor, row: dict[str, Any], now: datetime) -> bool:
    """持锁处理到期，终态保持不变。"""
    if row["state"] != "pending" or now < row["expires_at"]:
        return False
    cur.execute("UPDATE trade_plan_approval SET state='expired',updated_at=%s WHERE execution_id=%s",
                (now, row["execution_id"]))
    row["state"] = "expired"
    return True


def publish_approval(session_id: str, execution_id: str, interrupt_id: str,
                     preview: dict[str, Any], plan_row: dict[str, Any], created_at: datetime) -> dict[str, Any]:
    """在发卡前提交预览；用唯一索引防止同会话并发发布两张卡。"""
    if type(plan_row.get("volume")) is not int or plan_row["volume"] <= 0:
        raise ValueError("无法确认生成时的持仓数量")
    with observe.span("plan_approval", "publish_preview", inputs={
        "session_id": session_id, "execution_id": execution_id, "interrupt_id": interrupt_id,
        "preview": preview, "plan_row": plan_row, "created_at": created_at,
    }, label="plan_approval_preview") as publication:
        stored = plan_row
        if publication is not None:
            stored = {**plan_row, "evidence_trace_id": publication.run.trace_id,
                      "evidence_payload_id": publication.input_payload_id}
        ensure_approval_schema()
        try:
            ready = _publish_preview(session_id, execution_id, interrupt_id, preview, stored, created_at, publication)
        except ApprovalCommitUnknown:
            if publication is not None:
                publication.note_effect(status="unknown", operation="plan.approval.publish", execution_id=execution_id)
                publication.finish(status="failed", error_code="approval_commit_unknown",
                                   data={"effect_status": "unknown", "execution_id": execution_id})
            raise
        return ready


def _publish_preview(
    session_id: str, execution_id: str, interrupt_id: str, preview: dict[str, Any], plan_row: dict[str, Any],
    created_at: datetime, publication: observe.Span | None,
) -> dict[str, Any]:
    """保留审批事务的提交边界，再确认预览与对应回执。"""
    with _transaction() as cur:
        cur.execute("SELECT * FROM trade_plan_approval WHERE pending_session=%s FOR UPDATE", (session_id,))
        previous = cur.fetchone()
        now = plan_now()
        expires = now + timedelta(seconds=new_gate(execution_id, now=now)["ttl_seconds"])
        if previous and not _expire(cur, previous, now):
            raise PlanConfirmationPending("本会话已有未过期的交易计划确认门")
        try:
            cur.execute(
                "INSERT INTO trade_plan_approval (execution_id,interrupt_id,session_id,stock_code,"
                "created_at,ready_at,expires_at,updated_at,trace_id,preview,plan_row) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (execution_id, interrupt_id, session_id, plan_row["stock_code"],
                 created_at, now, expires, now, plan_row.get("trace_id"),
                 json.dumps(preview, ensure_ascii=False, allow_nan=False),
                 json.dumps(plan_row, ensure_ascii=False, allow_nan=False)),
            )
        except IntegrityError as exc:
            if exc.args[0] == 1062 and "idx_plan_approval_pending_session" in str(exc):
                raise PlanConfirmationPending("本会话已有未过期的交易计划确认门") from exc
            raise
    if publication is not None:
        publication.note_effect(status="committed", operation="plan.approval.publish", execution_id=execution_id)
        publication.run.link_plan_approval(execution_id)
    if previous:
        _record("expired", previous)
    row = {"execution_id": execution_id, "session_id": session_id, "interrupt_id": interrupt_id,
           "stock_code": plan_row["stock_code"], "ready_at": now, "expires_at": expires,
           "trace_id": plan_row.get("trace_id"), "state": "pending",
           "preview": json.dumps(preview), "plan_row": json.dumps(plan_row)}
    _record("ready", row)
    ready = _public(row)
    if publication is not None:
        publication.finish(ready, label="published_plan_approval", data={
            "effect_status": "committed", "execution_id": execution_id, "interrupt_id": interrupt_id,
            "expired_previous_execution_id": previous["execution_id"] if previous else None,
        })
    return ready


def _lock_approval(cur: DictCursor, session_id: str, execution_id: str,
                   interrupt_id: str | None) -> dict[str, Any]:
    """先核对所属会话和预览版本，再向调用方交付审批行。"""
    cur.execute("SELECT * FROM trade_plan_approval WHERE execution_id=%s FOR UPDATE", (execution_id,))
    row = cur.fetchone()
    if not row or row["session_id"] != session_id or (interrupt_id and row["interrupt_id"] != interrupt_id):
        raise ApprovalNotFound("未找到本会话的确认门")
    return row


_ERRORS = {
    "holding_unavailable": "无法核对当前持仓，未保存计划。请检查数据源后重新生成。",
    "holding_changed": "持仓数量已变化，未保存计划。请按当前持仓重新生成。",
}


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """序列化审批状态；终态仅回传结果，不再提供可编辑预览。"""
    state = row["state"]
    result = {key: row.get(key) for key in ("session_id", "execution_id", "interrupt_id", "stock_code",
                                             "plan_version_id", "error_kind")}
    result.update(status="confirmed" if state == "saved" else state, pending=state == "pending",
                  save_status=state if state in ("saved", "failed") else None,
                  error=_ERRORS.get(row.get("error_kind")),
                  expires_at=row["expires_at"].isoformat(),
                  ttl_seconds=round((row["expires_at"] - row["ready_at"]).total_seconds()),
                  remaining_seconds=max(0, int((row["expires_at"] - plan_now()).total_seconds()))
                  if state == "pending" else 0)
    if state == "pending":
        result["preview"] = json.loads(row["preview"])
        result["evidence"] = json.loads(json.loads(row["plan_row"])["snapshot_json"]).get("plan_evidence")
    return result


def read_approval(session_id: str, execution_id: str = "", interrupt_id: str | None = None) -> dict[str, Any]:
    """用有界锁定读查精确结果；按会话查询仅返回当前未过期卡。"""
    ensure_approval_schema()
    if not execution_id:
        with _transaction() as cur:
            cur.execute(
                "SELECT * FROM trade_plan_approval WHERE pending_session=%s AND expires_at>%s",
                (session_id, plan_now()),
            )
            row = cur.fetchone()
        return _public(row) if row else {"pending": False}
    with _transaction() as cur:
        row = _lock_approval(cur, session_id, execution_id, interrupt_id)
        expired = _expire(cur, row, plan_now())
    if expired:
        _record("expired", row)
    _record("checked", row)
    return _public(row)


def _holding_error(plan_row: dict[str, Any]) -> str | None:
    """区分持仓源失败、真正空仓和数量偏离，不读取或修改历史计划。"""
    with observe.span("tool", "plan_holding_recheck", inputs={
        "stock_code": plan_row["stock_code"], "initial_volume": plan_row["volume"],
    }) as recheck:
        try:
            volumes = read_plan_volumes(DataSourceManager().get_active())
        except observe.EvidenceError:
            raise
        except Exception as error:
            logger.warning("交易计划确认读取持仓失败", exc_info=True)
            if recheck is not None:
                recheck.finish(status="failed", error_code=type(error).__name__)
            return "holding_unavailable"
        if recheck is not None:
            recheck.finish(None if volumes is None else [
                {"stock_code": code, "volume": quantity} for code, quantity in volumes.items()
            ], label="confirmation_current_positions")
    if volumes is None:
        return "holding_unavailable"
    code = normalize_stock_code(plan_row["stock_code"]) or plan_row["stock_code"]
    return None if volumes.get(code) == plan_row["volume"] else "holding_changed"


@using_plan_account()
def decide_approval(session_id: str, execution_id: str, interrupt_id: str, status: str,
                    edited: dict[str, Any] | None) -> dict[str, Any]:
    """锁定审批后复核持仓；同事务写入版本、指针和审批结果。"""
    with observe.span("plan_approval", "decide_approval", inputs={
        "session_id": session_id, "execution_id": execution_id, "interrupt_id": interrupt_id,
        "status": status, "preview_edited": edited,
    }, label="effective_confirmation_request") as decision:
        ensure_approval_schema()
        if status == "confirmed":
            ensure_plan_schema()
        try:
            return _decide_approval(session_id, execution_id, interrupt_id, status, edited, decision)
        except ApprovalCommitUnknown:
            if decision is not None:
                decision.note_effect(status="unknown", operation="plan.approval.decide", execution_id=execution_id)
                decision.finish(status="failed", error_code="approval_commit_unknown",
                                data={"effect_status": "unknown", "execution_id": execution_id})
            raise


def _bind_published_preview(node: observe.Span, row: dict[str, Any], plan: dict[str, Any]) -> None:
    """从已核验会话和版本的数据库行取得不可变的预览来源。"""
    from client.services import execution_evidence_storage as storage

    trace_id = plan.get("evidence_trace_id")
    payload_id = plan.get("evidence_payload_id")
    source_state = "legacy_unavailable"
    source_ref = None
    origin = None
    if all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) for value in (trace_id, payload_id)):
        try:
            source_state = storage.payload_state(node.run.principal, trace_id, payload_id, "plan_approval_preview")
        except Exception as error:
            node.run.reject_capture("plan.approval.source", node.span_id, error)
        if source_state in {"available", "expired"}:
            origin = trace_id
        if source_state == "available" and trace_id != node.run.trace_id:
            source_ref = node.run.reference_payload(trace_id, payload_id, "confirmation_preview_source",
                                                    consumer_span_id=node.span_id)
    node.run.link_plan_approval(row["execution_id"], origin_trace_id=origin)
    node.record("plan.confirm.precondition", {
        "preview": json.loads(row["preview"]), "price_tick": plan.get("price_tick"),
    }, label="actual_frozen_preview", data={
        "state": row["state"], "expires_at": row["expires_at"], "execution_id": row["execution_id"],
        "source_state": source_state, "source_payload_id": source_ref,
    })


def _decide_approval(
    session_id: str, execution_id: str, interrupt_id: str, status: str,
    edited: dict[str, Any] | None, decision: observe.Span | None,
) -> dict[str, Any]:
    """只在原有审批事务内产生业务效果。"""
    with _transaction() as cur:
        row = _lock_approval(cur, session_id, execution_id, interrupt_id)
        _record("requested", row)
        expired = _expire(cur, row, plan_now())
        payload = json.loads(row["preview"])
        plan_row = json.loads(row["plan_row"])
        if decision is not None:
            _bind_published_preview(decision, row, plan_row)
        plan_row.pop("evidence_trace_id", None)
        plan_row.pop("evidence_payload_id", None)
        if edited is not None and not expired:
            payload = normalize_plan(PreviewInput.model_validate(edited), plan_row.get("price_tick"))
        if decision is not None:
            decision.record("plan.confirm.normalized", payload, label="normalized_confirmation_payload",
                            data={"edited": edited is not None and not expired, "state": row["state"]})
        state = row["state"]
        replay = state == "saved" and status == "confirmed" and json.loads(row["confirmed_payload"]) == payload
        replay = replay or (state == "cancelled" and status == "cancelled")
        if state == "pending":
            error, version_id = None, None
            if status == "confirmed":
                error = _holding_error(plan_row)
                if _expire(cur, row, plan_now()):
                    state, expired = "expired", True
                elif error:
                    state = "failed"
                else:
                    row_for_save = {**plan_row, **{k: payload[k] for k in ("action", "confidence", "reason", "risk")},
                                    "plan_json": json.dumps(payload["plan"], ensure_ascii=False, allow_nan=False)}
                    if decision is not None:
                        decision.record("plan.confirm.version_input", row_for_save, label="actual_plan_version_input")
                    cur.execute("SAVEPOINT before_plan_version")
                    version_id = write_plan_version(cur, row_for_save, execution_id=execution_id)
                    now = plan_now()
                    if now >= row["expires_at"]:
                        cur.execute("ROLLBACK TO SAVEPOINT before_plan_version")
                        state, expired = "expired", _expire(cur, row, now)
                    else:
                        state = "saved"
            else:
                state = "cancelled"
            if not expired:
                cur.execute(
                    "UPDATE trade_plan_approval SET state=%s, updated_at=%s, confirmed_payload=%s,"
                    "plan_version_id=%s, error_kind=%s WHERE execution_id=%s",
                    (state, plan_now(), json.dumps(payload, ensure_ascii=False) if status == "confirmed" else None,
                     version_id, error, execution_id),
                )
                row.update(state=state, plan_version_id=version_id, error_kind=error)
        elif not replay and not expired:
            raise ApprovalConflict(state)
    if decision is not None and not replay:
        identifiers: dict[str, int | str] = {"execution_id": execution_id, "approval_state": row["state"]}
        if row.get("plan_version_id") is not None:
            identifiers["plan_version_id"] = int(row["plan_version_id"])
        decision.note_effect(status="committed", operation="plan.approval.decide", **identifiers)
    if expired:
        _record("expired", row)
        if decision is not None:
            decision.finish(_public(row), label="plan_confirmation_receipt", status="failed", error_code="expired",
                            data={"effect_status": "committed", "approval_state": "expired"})
        raise ApprovalConflict("expired")
    _record("replayed" if replay else state, row)
    result = _public(row)
    if decision is not None:
        decision.finish(result, label="plan_confirmation_receipt", data={
            "effect_status": "reused" if replay else "committed", "approval_state": state, "replayed": replay,
            "plan_version_id": row.get("plan_version_id"),
        })
    return result
