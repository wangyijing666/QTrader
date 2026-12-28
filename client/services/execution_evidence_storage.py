"""Spec 113 执行证据的 MySQL 建表与持久化。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from typing import Any, Iterator
from uuid import uuid4

from pymysql.err import OperationalError

from client.services.db_pool import execute_query, get_conn, rows_as_dicts

_schema_ready = False
_schema_lock = Lock()


class EvidenceNotFound(LookupError):
    """请求的 Trace 或正文不存在。"""


class EvidenceAccessError(PermissionError):
    """记录不属于当前主体或指定的 Trace。"""


class PayloadExpired(LookupError):
    """正文已按留存策略过期。"""


class CorruptPayload(RuntimeError):
    """正文分块、清单、哈希或来源已损坏。"""


class QuotaExceeded(RuntimeError):
    """主体的证据空间已用完。"""


class EvidenceConflict(RuntimeError):
    """持久化标识冲突或状态已改变。"""


class WriteNotCommitted(TimeoutError):
    """等待资源或提交前的时限已到，当前证据事务没有发出 COMMIT。"""


@dataclass(frozen=True, slots=True)
class Payload:
    """进入存储的脱敏正文及其不可变清单。"""

    payload_id: str
    label: str
    format: str
    chunks: tuple[bytes, ...]
    original_bytes: int
    stored_bytes: int
    redacted: bool
    capture_complete: bool
    producer_complete: bool | None
    sha256: str
    manifest: str
    manifest_sha256: str
    retained_until: datetime | None


@dataclass(frozen=True, slots=True)
class PayloadReference:
    """消费其他执行的正文时，在当前执行声明的只读引用。"""

    payload_id: str
    label: str
    source_trace_id: str
    source_payload_id: str
    retained_until: datetime | None


@dataclass(frozen=True, slots=True)
class Receipt:
    """事务确认的事件顺序号、正文标识及重复状态。"""

    seq: int
    payload_id: str | None
    duplicate: bool = False
    missing_parents: int = 0


@dataclass(slots=True)
class EventCommit:
    """保存原事务最后生成的收据，独立连接核实后才可交给调用方。"""

    trace_id: str
    principal: str
    event_id: str
    candidate: Receipt | None = None

    def prepared(self, receipt: Receipt) -> Receipt:
        """此时全部 SQL 已执行，退出事务时仍须通过时限检查并真正提交。"""
        self.candidate = receipt
        return receipt

    def read_committed(self, deadline: float) -> Receipt:
        """按主键和主体核实提交；锁冲突和短暂断连在确认时限内用新事务重读。"""
        receipt = self.candidate
        if receipt is None:
            raise ValueError("尚未生成待确认收据")
        pause = 0.025
        while True:
            _check_deadline(deadline)
            try:
                rows = execute_query(
                    "SELECT e.seq FROM agent_trace_event e JOIN agent_trace_run r ON r.trace_id=e.trace_id "
                    "WHERE e.seq=%s AND e.trace_id=%s AND e.event_id=%s AND e.payload_id <=> %s "
                    "AND r.principal=%s FOR SHARE NOWAIT",
                    (receipt.seq, self.trace_id, self.event_id, receipt.payload_id, self.principal),
                )
                if not rows:
                    raise EvidenceNotFound("无法核对原事务的事件收据")
                return receipt
            except OperationalError as error:
                if error.args[0] not in {1205, 1213, 2003, 2006, 2013, 3572}:
                    raise
                sleep(min(pause, max(0.0, deadline - monotonic())))
                pause = min(pause * 2, 0.2)


@cache
def schema_statements() -> tuple[str, ...]:
    """从统一建表脚本读取执行证据表的幂等迁移语句。"""
    path = Path(__file__).resolve().parents[2] / "Mysql" / "QTrader.sql"
    _, begin, sql = path.read_text(encoding="utf-8").partition("-- SPEC 113 BEGIN\n")
    block, end, _ = sql.partition("-- SPEC 113 END")
    statements = tuple(stmt.strip() for stmt in block.split(";") if stmt.strip())
    if not begin or not end or not statements:
        raise ValueError("QTrader.sql 缺少 Spec 113 的执行证据建表语句")
    return statements


def install_schema(cur: Any) -> None:
    """创建证据表并为已有的澄清事件补查询索引。"""
    for statement in schema_statements():
        cur.execute(statement)
    cur.execute("SHOW COLUMNS FROM agent_trace_event WHERE Field='clarification_origin_id'")
    if cur.fetchone() is not None:
        return
    try:
        cur.execute("""
            ALTER TABLE agent_trace_event ADD COLUMN clarification_origin_id CHAR(32)
              CHARACTER SET ascii COLLATE ascii_bin GENERATED ALWAYS AS (
                CASE WHEN event_type='clarification.resumed'
                  AND CHAR_LENGTH(JSON_UNQUOTE(JSON_EXTRACT(data,'$.origin_trace_id')))=32
                  AND REGEXP_LIKE(JSON_UNQUOTE(JSON_EXTRACT(data,'$.origin_trace_id')),'^[0-9a-f]{32}$','c')
                THEN JSON_UNQUOTE(JSON_EXTRACT(data,'$.origin_trace_id')) END
              ) VIRTUAL,
              ADD KEY idx_trace_clarification_origin (clarification_origin_id, seq)
        """)
    except OperationalError as error:
        if error.args[0] != 1060:  # 其他进程已完成同一条迁移时才接受重复列。
            raise


def utc_now() -> datetime:
    """返回用于 MySQL DATETIME(6) 的 UTC 时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


def json_text(value: Any) -> str:
    """以可校验的 UTF-8 JSON 表达结构证据。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _one(cur: Any) -> dict[str, Any] | None:
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip((field[0] for field in cur.description), row))


def _insert(cur: Any, table: str, fields: dict[str, Any]) -> None:
    # 表名和列名由本模块及记录器固定生成，所有数据值参数化。
    names = ", ".join(f"`{name}`" for name in fields)
    placeholders = ", ".join("%s" for _ in fields)
    cur.execute(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", tuple(fields.values()))


def _update(cur: Any, table: str, fields: dict[str, Any], where: str, params: tuple[Any, ...]) -> int:
    assignments = ", ".join(f"`{name}`=%s" for name in fields)
    return int(cur.execute(f"UPDATE {table} SET {assignments} WHERE {where}", (*fields.values(), *params)))


def _check_deadline(deadline: float) -> None:
    if monotonic() >= deadline:
        raise WriteNotCommitted("执行证据事务已超出时限")


@contextmanager
def _transaction(deadline: float) -> Iterator[Any]:
    _check_deadline(deadline)
    conn = get_conn()
    try:
        _check_deadline(deadline)
        with conn.cursor() as cur:
            yield cur
            _check_deadline(deadline)
            conn.commit()
    finally:
        conn.close()


@contextmanager
def _quota_transaction(principal: str, deadline: float) -> Iterator[Any]:
    """用 MySQL 服务端锁串行核算该库同一主体的实际正文占用。"""
    _check_deadline(deadline)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT SHA2(CONCAT('spec113:', DATABASE(), ':', %s), 256)", (principal,))
            lock_name = cur.fetchone()[0]
            _check_deadline(deadline)
            cur.execute("SELECT GET_LOCK(%s, %s)", (lock_name, max(0.0, deadline - monotonic())))
            if cur.fetchone()[0] != 1:
                raise WriteNotCommitted("证据配额检查超时")
            try:
                yield cur
                _check_deadline(deadline)
                conn.commit()
            finally:
                try:
                    cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                    cur.fetchone()
                except Exception:
                    conn.invalidate()
                    raise
    finally:
        conn.close()


def _append_event(
    cur: Any, trace_id: str, event_id: str, event_type: str,
    occurred_at: datetime, span_id: str | None, payload_id: str | None,
    data: dict[str, Any] | None,
) -> Receipt:
    _insert(cur, "agent_trace_event", {
        "trace_id": trace_id, "event_id": event_id, "event_type": event_type,
        "span_id": span_id, "payload_id": payload_id, "data": None if data is None else json_text(data),
        "occurred_at": occurred_at, "committed_at": utc_now(),
    })
    return Receipt(int(cur.lastrowid), payload_id)


def create_trace(fields: dict[str, Any], event_id: str, *, deadline: float, commit: EventCommit | None = None) -> Receipt:
    """在同一事务建立执行根与首条事件。"""
    ensure_schema(deadline=deadline)
    with _transaction(deadline) as cur:
        _insert(cur, "agent_trace_run", fields)
        receipt = _append_event(cur, fields["trace_id"], event_id, "trace.started", fields["started_at"], None, None, None)
        return commit.prepared(receipt) if commit is not None else receipt


def ensure_schema(*, deadline: float) -> None:
    """允许单独启动的分析和索引进程初始化证据表。"""
    global _schema_ready
    if _schema_ready:
        return
    if not _schema_lock.acquire(timeout=max(0.0, deadline - monotonic())):
        raise WriteNotCommitted("证据表初始化等待超时")
    try:
        if not _schema_ready:
            with _transaction(deadline) as cur:
                install_schema(cur)
            _schema_ready = True
    finally:
        _schema_lock.release()


def _read_payload_row(
    cur: Any, principal: str, trace_id: str, payload_id: str, *, lock: bool = False,
) -> dict[str, Any]:
    cur.execute(
        "SELECT p.*, r.principal AS trace_principal FROM agent_trace_payload p "
        "JOIN agent_trace_run r ON r.trace_id=p.trace_id WHERE p.payload_id=%s"
        + (" FOR SHARE OF p" if lock else ""), (payload_id,),
    )
    row = _one(cur)
    if row is None:
        raise EvidenceNotFound("正文不存在")
    if row["trace_id"] != trace_id or row["principal"] != principal or row["trace_principal"] != principal:
        raise EvidenceAccessError("正文不属于指定的执行与主体")
    if row["expired_at"] is not None:
        raise PayloadExpired("正文已过期")
    return row


def _resolve_source(cur: Any, row: dict[str, Any], *, lock: bool = False) -> dict[str, Any]:
    if row["source_payload_id"] is None:
        return row
    try:
        source = _read_payload_row(cur, row["principal"], row["source_trace_id"], row["source_payload_id"], lock=lock)
    except EvidenceNotFound as error:
        raise CorruptPayload("引用记录缺少来源正文") from error
    if source["source_payload_id"] is not None or source["sha256"] != row["sha256"]:
        raise CorruptPayload("引用来源或校验值不匹配")
    return source


def _save_payload(
    cur: Any, trace_id: str, principal: str, span_id: str | None,
    payload: Payload | PayloadReference, budget_bytes: int | None,
) -> None:
    fields: dict[str, Any] = {
        "payload_id": payload.payload_id, "trace_id": trace_id, "principal": principal,
        "span_id": span_id, "label": payload.label, "retained_until": payload.retained_until,
        "created_at": utc_now(),
    }
    if isinstance(payload, PayloadReference):
        source = _resolve_source(cur, _read_payload_row(
            cur, principal, payload.source_trace_id, payload.source_payload_id, lock=True,
        ), lock=True)
        fields.update({key: source[key] for key in (
            "format", "original_bytes", "stored_bytes", "redacted", "capture_complete",
            "producer_complete", "sha256", "chunk_count", "manifest_sha256",
        )})
        fields.update(source_trace_id=source["trace_id"], source_payload_id=source["payload_id"])
        _insert(cur, "agent_trace_payload", fields)
        return

    if budget_bytes is not None:
        cur.execute(
            "SELECT COALESCE(SUM(stored_bytes), 0) FROM agent_trace_payload "
            "WHERE principal=%s AND expired_at IS NULL AND source_payload_id IS NULL", (principal,),
        )
        if int(cur.fetchone()[0]) + payload.stored_bytes > budget_bytes:
            raise QuotaExceeded("执行证据已达到配置的存储配额")
    fields.update({key: getattr(payload, key) for key in (
        "format", "original_bytes", "stored_bytes", "redacted", "capture_complete", "producer_complete",
        "sha256", "manifest", "manifest_sha256",
    )})
    fields["chunk_count"] = len(payload.chunks)
    _insert(cur, "agent_trace_payload", fields)
    # 单条语句只写单个块，避免 executemany 把整份正文打包到超过 max_allowed_packet。
    for index, chunk in enumerate(payload.chunks):
        cur.execute(
            "INSERT INTO agent_trace_payload_chunk (payload_id, chunk_index, body) VALUES (%s,%s,%s)",
            (payload.payload_id, index, chunk),
        )


def write_event(
    trace_id: str, principal: str, event_type: str, *, event_id: str, occurred_at: datetime,
    deadline: float, span_id: str | None = None, data: dict[str, Any] | None = None,
    payload: Payload | PayloadReference | None = None, start_span: dict[str, Any] | None = None,
    end_span: dict[str, Any] | None = None, update_run: dict[str, Any] | None = None,
    budget_bytes: int | None = None, commit: EventCommit | None = None,
) -> Receipt:
    """串行提交同一执行的节点、正文、事件和状态。重复事件返回首份收据。"""
    tx = _quota_transaction(principal, deadline) if budget_bytes is not None and isinstance(payload, Payload) else _transaction(deadline)
    with tx as cur:
        cur.execute("SELECT principal, status FROM agent_trace_run WHERE trace_id=%s FOR UPDATE", (trace_id,))
        owner = cur.fetchone()
        if owner is None:
            raise EvidenceNotFound("执行根不存在")
        if owner[0] != principal:
            raise EvidenceAccessError("执行根不属于当前主体")
        cur.execute(
            "SELECT seq, event_type, span_id, payload_id FROM agent_trace_event WHERE trace_id=%s AND event_id=%s",
            (trace_id, event_id),
        )
        previous = cur.fetchone()
        if previous is not None:
            if previous[1:3] != (event_type, span_id):
                raise EvidenceConflict("事件标识已被其他事件使用")
            receipt = Receipt(int(previous[0]), previous[3], duplicate=True)
            return commit.prepared(receipt) if commit is not None else receipt
        if owner[1] != "running":
            raise EvidenceConflict("执行已终结")
        if start_span is not None:
            _insert(cur, "agent_trace_span", {**start_span, "span_id": span_id, "trace_id": trace_id})
        if end_span is not None and _update(
            cur, "agent_trace_span", end_span, "span_id=%s AND trace_id=%s AND status='running'", (span_id, trace_id),
        ) != 1:
            raise EvidenceConflict("节点不存在或已终结")
        if payload is not None:
            _save_payload(cur, trace_id, principal, span_id, payload, budget_bytes)
        missing_parents = 0
        if update_run is not None:
            if update_run.get("status") in {"succeeded", "failed", "interrupted", "cancelled"}:
                # 未收到终态的在途节点保留未知事实，不能借根的结局推断其业务效果。
                cur.execute(
                    "UPDATE agent_trace_span SET status='interrupted', error_code='terminal_unobserved', "
                    "response_presence=CASE WHEN kind IN ('model_attempt','embedding','rerank') "
                    "THEN COALESCE(response_presence, 'unknown') ELSE response_presence END, finished_at=%s "
                    "WHERE trace_id=%s AND status='running'", (update_run["finished_at"], trace_id),
                )
                cur.execute(
                    "SELECT s.span_id, s.parent_span_id FROM agent_trace_span s "
                    "LEFT JOIN agent_trace_span p ON p.trace_id=s.trace_id AND p.span_id=s.parent_span_id "
                    "WHERE s.trace_id=%s AND s.parent_span_id IS NOT NULL AND p.span_id IS NULL", (trace_id,),
                )
                orphans = [{"span_id": child, "parent_span_id": parent, "reason": "missing_parent"}
                           for child, parent in cur.fetchall()]
                if orphans:
                    missing_parents = len(orphans)
                    missing = json.loads(update_run.get("missing") or "[]")
                    update_run = {**update_run, "missing": json_text([*missing, *orphans])}
                    if update_run.get("evidence_state") == "complete":
                        update_run["evidence_state"] = "partial"
                        data = {**(data or {}), "evidence_state": "partial"}
                    _append_event(cur, trace_id, uuid4().hex, "trace.association_missing", occurred_at, None, None,
                                  {"missing_parents": missing_parents})
            _update(cur, "agent_trace_run", update_run, "trace_id=%s", (trace_id,))
        receipt = _append_event(cur, trace_id, event_id, event_type, occurred_at, span_id,
                                payload.payload_id if payload else None, data)
        receipt = Receipt(receipt.seq, receipt.payload_id, missing_parents=missing_parents)
        return commit.prepared(receipt) if commit is not None else receipt


def read_chunk(principal: str, trace_id: str, payload_id: str, chunk_index: int) -> dict[str, Any]:
    """读取一个经主体、归属和完整性检查的 UTF-8 正文块。"""
    if type(chunk_index) is not int or chunk_index < 0:
        raise ValueError("正文分块索引必须为非负整数")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _authorized_root(cur, principal, trace_id)
            local = _read_payload_row(cur, principal, trace_id, payload_id)
            source = _resolve_source(cur, local)
            count = source["chunk_count"]
            if chunk_index >= count:
                raise ValueError("正文分块索引超出范围")
            cur.execute(
                "SELECT body FROM agent_trace_payload_chunk WHERE payload_id=%s AND chunk_index=%s",
                (source["payload_id"], chunk_index),
            )
            body = cur.fetchone()
    finally:
        conn.close()

    try:
        manifest = json.loads(source["manifest"])
        listed_bytes = sum(chunk[0] for chunk in manifest)
        size, digest = manifest[chunk_index]
        if (len(manifest) != count or listed_bytes != source["stored_bytes"]
                or sha256(f"{source['sha256']}\n{json_text(manifest)}".encode()).hexdigest()
                    != source["manifest_sha256"]
                or local["manifest_sha256"] != source["manifest_sha256"]):
            raise CorruptPayload("正文清单校验失败")
    except (ValueError, TypeError, KeyError, IndexError) as error:
        raise CorruptPayload("正文清单格式非法") from error
    if not body or len(body[0]) != size or size > 262144 or sha256(body[0]).hexdigest() != digest:
        raise CorruptPayload("正文分块缺失或校验失败")
    if count == 1 and digest != source["sha256"]:
        raise CorruptPayload("正文哈希校验失败")
    try:
        decoded = body[0].decode("utf-8")
    except UnicodeDecodeError as error:
        raise CorruptPayload("正文分块不是完整的 UTF-8") from error
    return {
        "payload_id": payload_id, "trace_id": trace_id, "label": local["label"],
        "source_trace_id": local["source_trace_id"], "source_payload_id": local["source_payload_id"],
        "format": source["format"], "sha256": source["sha256"], "chunk_sha256": digest,
        "redacted": bool(source["redacted"]), "capture_complete": bool(source["capture_complete"]),
        "producer_complete": None if source["producer_complete"] is None else bool(source["producer_complete"]),
        "original_bytes": source["original_bytes"], "stored_bytes": source["stored_bytes"],
        "chunk_index": chunk_index, "chunk_count": count,
        "next_chunk": chunk_index + 1 if chunk_index + 1 < count else None, "text": decoded,
    }


_SUMMARY_FIELDS = (
    "trace_id, entrypoint, session_id, origin_trace_id, task_run_id, index_run_id, plan_execution_id, "
    "record_version, status, outcome, evidence_state, error_code, started_at, heartbeat_at, finished_at"
)


def list_traces(
    principal: str, *, limit: int, entrypoint: str | None = None, session_id: str | None = None,
    status: str | None = None, started_from: datetime | None = None, started_to: datetime | None = None,
    before: tuple[datetime, str] | None = None, task_run_id: int | None = None,
) -> list[dict[str, Any]]:
    """按所有者和稳定游标读取执行摘要，不访问任何正文块。"""
    filters: list[tuple[str, Any]] = [("principal=%s", principal)]
    filters.extend((where, value) for where, value in (
        ("entrypoint=%s", entrypoint), ("session_id=%s", session_id), ("status=%s", status),
        ("task_run_id=%s", task_run_id),
        ("started_at>=%s", started_from), ("started_at<=%s", started_to),
    ) if value is not None)
    where = [clause for clause, _ in filters]
    params = [value for _, value in filters]
    if before is not None:
        where.append("(started_at<%s OR (started_at=%s AND trace_id<%s))")
        params.extend((before[0], before[0], before[1]))
    return execute_query(
        f"SELECT {_SUMMARY_FIELDS} FROM agent_trace_run WHERE {' AND '.join(where)} "
        "ORDER BY started_at DESC, trace_id DESC LIMIT %s", (*params, limit),
    )


def _authorized_root(cur: Any, principal: str, trace_id: str, *, details: bool = False) -> dict[str, Any]:
    columns = "trace_id, entrypoint, session_id"
    if details:
        columns = _SUMMARY_FIELDS + ", missing, code_version, config_fingerprint, otel_trace_id, otel_span_id"
    cur.execute(f"SELECT principal, {columns} FROM agent_trace_run WHERE trace_id=%s", (trace_id,))
    row = _one(cur)
    if row is None:
        raise EvidenceNotFound("执行不存在")
    if row.pop("principal") != principal:
        raise EvidenceAccessError("执行不属于当前主体")
    return row


def clarification_links(
    principal: str, trace_id: str, *, limit: int, after_seq: int,
) -> list[dict[str, Any]]:
    """按已提交的澄清续接事件连接同一主体和会话的两轮记录。"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            root = _authorized_root(cur, principal, trace_id)
            if not root["session_id"] or root["entrypoint"] not in {"chat.web", "chat.feishu"}:
                return []
            # 先查已归档的关联，再按另一个执行的主键校验会话和主体。
            cur.execute("""
                SELECT e.seq, peer.trace_id AS peer_trace_id, peer.started_at,
                    IF(e.trace_id=%s, 'origin', 'continuation') AS direction,
                    JSON_UNQUOTE(JSON_EXTRACT(e.data,'$.clarification_id')) AS clarification_id,
                    JSON_UNQUOTE(JSON_EXTRACT(e.data,'$.task_id')) AS task_id
                FROM agent_trace_event e
                STRAIGHT_JOIN agent_trace_run peer
                    ON peer.trace_id=IF(e.trace_id=%s, e.clarification_origin_id, e.trace_id)
                WHERE e.clarification_origin_id IS NOT NULL AND e.seq>%s
                    AND (e.trace_id=%s OR e.clarification_origin_id=%s)
                    AND peer.trace_id<>%s AND peer.principal=%s
                    AND CAST(peer.session_id AS BINARY)=CAST(%s AS BINARY)
                    AND peer.entrypoint IN ('chat.web','chat.feishu')
                ORDER BY e.seq LIMIT %s
                """, (trace_id, trace_id, after_seq, trace_id, trace_id, trace_id,
                      principal, root["session_id"], limit))
            return rows_as_dicts(cur)
    finally:
        conn.close()


def session_reply_sources(principal: str, session_id: str, trace_ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """找出已有会话存档所对应的正文索引，限定到同一主体和会话。"""
    if not trace_ids:
        return {}
    placeholders = ",".join(["%s"] * len(trace_ids))
    rows = execute_query(
        "SELECT r.trace_id, p.payload_id, p.expired_at FROM agent_trace_run r "
        "JOIN agent_trace_event e ON e.trace_id=r.trace_id AND e.event_type='chat.reply.write_started' "
        "JOIN agent_trace_payload p ON p.payload_id=e.payload_id AND p.trace_id=r.trace_id AND p.principal=r.principal "
        "WHERE r.principal=%s AND r.session_id=%s AND EXISTS (SELECT 1 FROM agent_trace_event saved "
        "WHERE saved.trace_id=r.trace_id AND saved.event_type='chat.reply.saved' AND saved.seq>e.seq) "
        f"AND r.trace_id IN ({placeholders}) ORDER BY e.seq",
        (principal, session_id, *trace_ids),
    )
    return {row["trace_id"]: row for row in rows}


def payload_state(principal: str, trace_id: str, payload_id: str, label: str) -> str:
    """读取本主体源正文的索引状态，供跨执行链接决定是否可以引用。"""
    rows = execute_query(
        "SELECT p.expired_at FROM agent_trace_payload p JOIN agent_trace_run r ON r.trace_id=p.trace_id "
        "WHERE r.principal=%s AND p.principal=r.principal AND p.trace_id=%s AND p.payload_id=%s AND p.label=%s",
        (principal, trace_id, payload_id, label),
    )
    if not rows:
        return "unavailable"
    return "expired" if rows[0]["expired_at"] is not None else "available"


def read_trace(principal: str, trace_id: str) -> dict[str, Any]:
    """读取已授权执行的状态、缺口、版本和实际调用计数。"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            row = _authorized_root(cur, principal, trace_id, details=True)
            cur.execute(
                """
                SELECT
                    COUNT(DISTINCT CASE WHEN kind='model_attempt' THEN logical_request_id END) AS model_requests,
                    COUNT(CASE WHEN kind='model_attempt' AND response_presence IN ('complete','partial','not_received')
                        THEN 1 END) AS model_attempts,
                    COUNT(CASE WHEN kind='model_attempt' AND NOT (error_code <=> 'budget_denied')
                        AND (response_presence IS NULL OR response_presence='unknown')
                        THEN 1 END) AS model_attempts_unconfirmed,
                    COUNT(CASE WHEN kind='tool' AND status IN ('succeeded','failed','cancelled')
                        THEN 1 END) AS tool_executions,
                    COUNT(CASE WHEN kind='tool' AND status IN ('running','interrupted')
                        THEN 1 END) AS tool_executions_unconfirmed,
                    COUNT(CASE WHEN kind='tool_consumption' AND status='succeeded'
                        THEN 1 END) AS tool_consumptions
                FROM agent_trace_span
                WHERE trace_id=%s
                """,
                (trace_id,),
            )
            row["calls"] = _one(cur)
    finally:
        conn.close()
    row["missing"] = json.loads(row["missing"]) if row["missing"] is not None else []
    return row


def span_page(
    principal: str, trace_id: str, *, limit: int,
    after: tuple[datetime, str] | None = None,
) -> list[dict[str, Any]]:
    """按明确关系查询可分页的节点、父节点状态和首尾正文标识。"""
    where = "s.trace_id=%s"
    params: list[Any] = [trace_id]
    if after is not None:
        where += " AND (s.started_at>%s OR (s.started_at=%s AND s.span_id>%s))"
        params.extend((after[0], after[0], after[1]))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _authorized_root(cur, principal, trace_id)
            cur.execute(
                "SELECT s.*, (s.parent_span_id IS NOT NULL AND p.span_id IS NULL) AS parent_missing, "
                "(SELECT e.payload_id FROM agent_trace_event e WHERE e.trace_id=s.trace_id AND e.span_id=s.span_id "
                " AND e.event_type='span.started' ORDER BY e.seq LIMIT 1) AS input_payload_id, "
                "(SELECT e.payload_id FROM agent_trace_event e WHERE e.trace_id=s.trace_id AND e.span_id=s.span_id "
                " AND e.event_type='span.finished' ORDER BY e.seq DESC LIMIT 1) AS output_payload_id "
                "FROM agent_trace_span s LEFT JOIN agent_trace_span p "
                f"ON p.trace_id=s.trace_id AND p.span_id=s.parent_span_id WHERE {where} "
                "ORDER BY s.started_at, s.span_id LIMIT %s", (*params, limit),
            )
            rows = rows_as_dicts(cur)
    finally:
        conn.close()
    for row in rows:
        row["parent_missing"] = bool(row["parent_missing"])
        if row["metadata"] is not None:
            row["metadata"] = json.loads(row["metadata"])
    return rows


def event_page(principal: str, trace_id: str, *, limit: int, after_seq: int,
               span_id: str | None = None) -> list[dict[str, Any]]:
    """按真实提交顺序返回事件与正文索引，保留分页边界。"""
    span_filter = " AND e.span_id=%s" if span_id is not None else ""
    params = (trace_id, after_seq, limit) if span_id is None else (trace_id, after_seq, span_id, limit)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _authorized_root(cur, principal, trace_id)
            cur.execute(
                "SELECT e.seq, e.event_id, e.trace_id, e.span_id, e.event_type, e.payload_id, e.data, "
                "e.occurred_at, e.committed_at, p.label AS payload_label, p.redacted, "
                "p.stored_bytes, p.capture_complete, p.producer_complete, p.expired_at "
                "FROM agent_trace_event e LEFT JOIN agent_trace_payload p "
                "ON p.trace_id=e.trace_id AND p.payload_id=e.payload_id "
                f"WHERE e.trace_id=%s AND e.seq>%s{span_filter} ORDER BY e.seq LIMIT %s",
                params,
            )
            rows = rows_as_dicts(cur)
    finally:
        conn.close()
    for row in rows:
        if row["data"] is not None:
            row["data"] = json.loads(row["data"])
    return rows


def stale_trace_count(principal: str, suspect_before: datetime) -> int:
    """保守统计失联可疑执行，心跳过期本身不判定进程已经终止。"""
    rows = execute_query(
        "SELECT COUNT(*) AS total FROM agent_trace_run "
        "WHERE principal=%s AND status='running' AND heartbeat_at<%s", (principal, suspect_before),
    )
    return int(rows[0]["total"])


def heartbeat_traces(process_instance: str, trace_ids: tuple[str, ...], *, deadline: float) -> None:
    """只更新本进程可立即加锁的运行项，正在写证据的执行在下一轮补心跳。"""
    for start in range(0, len(trace_ids), 100):
        batch = trace_ids[start:start + 100]
        with _transaction(deadline) as cur:
            placeholders = ", ".join("%s" for _ in batch)
            cur.execute(
                "SELECT trace_id FROM agent_trace_run FORCE INDEX (PRIMARY) "
                f"WHERE process_instance=%s AND status='running' AND trace_id IN ({placeholders}) "
                "FOR UPDATE SKIP LOCKED",
                (process_instance, *batch),
            )
            ready = tuple(row[0] for row in cur.fetchall())
            if ready:
                placeholders = ", ".join("%s" for _ in ready)
                cur.execute("UPDATE agent_trace_run FORCE INDEX (PRIMARY) SET heartbeat_at=UTC_TIMESTAMP(6) "
                            f"WHERE trace_id IN ({placeholders})", ready)


def running_on_host(host: str, process_instance: str, *, after: str, limit: int) -> list[dict[str, Any]]:
    """分页清点同一主机其他进程留下的执行，供系统进程身份核对。"""
    return execute_query(
        "SELECT trace_id, principal, process_id, process_token FROM agent_trace_run "
        "WHERE process_host=%s AND status='running' AND process_instance<>%s AND trace_id>%s "
        "ORDER BY trace_id LIMIT %s",
        (host, process_instance, after, limit),
    )


def mark_process_interrupted(principal: str, trace_id: str, *, deadline: float) -> None:
    """仅用于已核实拥有者退出的执行，并保留之前提交的证据。"""
    now = utc_now()
    write_event(
        trace_id, principal, "trace.interrupted", event_id=uuid4().hex, occurred_at=now, deadline=deadline,
        data={"reason": "owning_process_exited", "delivery_state": "unknown", "business_effects": "unknown"},
        update_run={
            "status": "interrupted", "evidence_state": "partial", "finished_at": now,
            "error_code": "owning_process_exited",
            "missing": json_text([{"reason": "owning_process_exited", "delivery_state": "unknown"}]),
        },
    )


_LIVE_REFERENCE = (
    "SELECT 1 FROM agent_trace_payload ref "
    "WHERE ref.source_payload_id=p.payload_id AND ref.expired_at IS NULL "
    "AND (ref.retained_until IS NULL OR ref.retained_until>%s)"
)


def expire_payloads(principal: str | None, *, deadline: float, limit: int = 32) -> int:
    """在留存期到期后删除分块，保留清单、来源、到期事件与主体隔离。"""
    now = utc_now()
    candidates = execute_query(
        "SELECT p.principal, p.trace_id, p.span_id, p.payload_id FROM agent_trace_payload p "
        "JOIN agent_trace_run t ON t.trace_id=p.trace_id AND t.principal=p.principal "
        "WHERE (%s IS NULL OR p.principal=%s) AND p.expired_at IS NULL AND p.retained_until<=%s AND t.status<>'running' "
        f"AND NOT EXISTS ({_LIVE_REFERENCE}) ORDER BY p.retained_until, p.payload_id LIMIT %s",
        (principal, principal, now, now, limit),
    )
    expired = 0
    for row in candidates:
        with _transaction(deadline) as cur:
            cur.execute("SELECT status FROM agent_trace_run WHERE trace_id=%s AND principal=%s FOR UPDATE",
                        (row["trace_id"], row["principal"]))
            owner = cur.fetchone()
            if owner is None or owner[0] == "running":
                continue
            cur.execute(
                "SELECT 1 FROM agent_trace_payload "
                "WHERE payload_id=%s AND expired_at IS NULL AND retained_until<=%s FOR UPDATE",
                (row["payload_id"], now),
            )
            candidate = cur.fetchone()
            if candidate is None:
                continue
            cur.execute(
                "SELECT 1 FROM agent_trace_payload ref "
                "WHERE ref.source_payload_id=%s AND ref.expired_at IS NULL "
                "AND (ref.retained_until IS NULL OR ref.retained_until>%s) LIMIT 1",
                (row["payload_id"], now),
            )
            if cur.fetchone() is not None:
                continue
            cur.execute("DELETE FROM agent_trace_payload_chunk WHERE payload_id=%s", (row["payload_id"],))
            cur.execute("UPDATE agent_trace_payload SET expired_at=%s WHERE payload_id=%s", (now, row["payload_id"]))
            cur.execute(
                "UPDATE agent_trace_run SET evidence_state='expired' "
                "WHERE trace_id=%s AND evidence_state IN ('complete','partial')", (row["trace_id"],),
            )
            _append_event(cur, row["trace_id"], uuid4().hex, "payload.expired", now,
                          row["span_id"], row["payload_id"], {"reason": "retention_policy"})
        expired += 1
    return expired
