"""Spec 113 执行关联、同步证据提交以及模型和工具派发许可。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from functools import cache
from hashlib import sha256
import logging
from pathlib import Path
import re
import subprocess
from threading import BoundedSemaphore, Lock, RLock
from time import monotonic
from typing import Any, NoReturn
from uuid import uuid4

from opentelemetry import trace as otel

from client.infra import evidence_lifecycle as lifecycle
from client.infra.evidence_payload import PayloadTooLarge, configured_secrets, event_data, prepare_payload
from client.infra.agently_tool_evidence import FrameworkToolDelivery, ToolConclusion, ToolPreview
from client.infra.rag_evidence import RagEvidence
from client.services import app_config
from client.services import execution_evidence_storage as store

logger = logging.getLogger(__name__)
PERSIST_FAILURE = "observability_persist_failed"
_ID = re.compile(r"[a-f0-9]{32}\Z")
_TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
_OUTCOMES = {
    "completed", "partial", "no_data", "needs_clarification", "needs_confirmation",
    "condition_false", "condition_unknown", "unsupported", "failed",
}
_UNSET = object()
_MAX_WRITES = 8
_workers = ThreadPoolExecutor(max_workers=_MAX_WRITES, thread_name_prefix="agent-evidence")
_slots = BoundedSemaphore(_MAX_WRITES)
_readbacks = ThreadPoolExecutor(max_workers=_MAX_WRITES, thread_name_prefix="evidence-confirm")
_readback_slots = BoundedSemaphore(_MAX_WRITES)
_health_lock = Lock()
_health: dict[str, Any] = {
    "pending": 0, "max_pending": _MAX_WRITES, "last_commit_at": None,
    "last_write_ms": None, "last_error": None, "last_failure_at": None,
    "write_failures": 0, "recovered_commits": 0, "write_retries": 0,
    "duplicate_events": 0, "integrity_failures": 0, "missing_parents": 0,
}
_observed_entries: set[str] = set()


class CommitUnconfirmed(TimeoutError):
    """原事务可能仍在提交，确认窗口内没有得到可用收据。"""


class EvidenceError(RuntimeError):
    """核心归档失败时交给调用方的固定错误，不含业务正文。"""

    def __init__(self, reason: str = PERSIST_FAILURE) -> None:
        super().__init__(PERSIST_FAILURE)
        self.reason = reason
        self.trace_id: str | None = None
        self.effects: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class CaptureConfig:
    """核心归档的配置，流式与查询上限按 Spec 113 执行。"""

    stream_flush_ms: int = 1000
    stream_chunk_bytes: int = 65536
    payload_chunk_bytes: int = 262144
    max_payload_bytes: int = 16777216
    persist_timeout_ms: int = 3000
    heartbeat_seconds: int = 10
    suspect_after_seconds: int = 30
    payload_retention_days: int | None = None
    storage_budget_bytes: int | None = None
    commit_confirmation_ms: int = 3000

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if value is None and field.name in {"payload_retention_days", "storage_budget_bytes"}:
                continue
            if type(value) is not int or value <= 0:
                raise ValueError(f"observability.capture.{field.name} 必须是正整数")
        if not 4 <= self.payload_chunk_bytes <= 262144:
            raise ValueError("payload_chunk_bytes 必须介于 4 和 262144 字节之间")
        if not 4 <= self.stream_chunk_bytes <= 65536 or self.stream_flush_ms > 1000:
            raise ValueError("流式证据必须至多每 65536 字节或 1000 毫秒提交")
        if self.suspect_after_seconds <= self.heartbeat_seconds:
            raise ValueError("可疑失联时限必须大于心跳间隔")


def capture_config() -> CaptureConfig:
    """读取归档配置，缺省键使用规范默认值，显式错误配置直接报错。"""
    observability = app_config.load_settings().get("observability", {})
    if not isinstance(observability, dict):
        raise ValueError("observability 必须是配置对象")
    capture = observability.get("capture", {})
    if not isinstance(capture, dict):
        raise ValueError("observability.capture 必须是配置对象")
    return CaptureConfig(**capture)


def default_principal() -> str:
    """读取宿主已验证的主体，后台工作沿用原本地身份。"""
    from client.app.chat_access import active
    return active.get().key


@cache
def build_revision() -> str | None:
    """记录进程首次读取时的代码版本与工作区状态。"""
    root = Path(__file__).resolve().parents[2]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
            check=True, text=True, timeout=2, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        changes = subprocess.run(
            ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"], cwd=root,
            capture_output=True, check=True, timeout=2, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = result.stdout.strip()
    if not re.fullmatch(r"[a-f0-9]{40,64}", commit):
        return None
    return f"{commit}:dirty" if changes.stdout else commit


def _otel_ids() -> dict[str, str]:
    span = otel.get_current_span().get_span_context()
    if not span.is_valid:
        return {}
    return {"otel_trace_id": f"{span.trace_id:032x}", "otel_span_id": f"{span.span_id:016x}"}


def _released(_: Future[Any]) -> None:
    with _health_lock:
        _health["pending"] -= 1
    _slots.release()


def _confirm_commit(
    writer: Future[store.Receipt], commit: store.EventCommit, deadline: float,
) -> store.Receipt:
    """只等原回执或独立连接的锁定读；写线程全部占用时回查仍可进行。"""
    pending = {writer}
    reader = None
    absent = False
    if _readback_slots.acquire(blocking=False):
        try:
            reader = _readbacks.submit(commit.read_committed, deadline)
        except BaseException:
            _readback_slots.release()
            raise
        reader.add_done_callback(lambda _: _readback_slots.release())
        pending.add(reader)
    try:
        while pending and monotonic() < deadline:
            done, pending = wait(pending, timeout=max(0.0, deadline - monotonic()), return_when=FIRST_COMPLETED)
            for future in done:
                if future.exception() is None:
                    return future.result()
            if writer in done and isinstance(writer.exception(), store.WriteNotCommitted):
                return writer.result()
            if reader is not None and reader in done and isinstance(reader.exception(), store.EvidenceNotFound):
                absent = True
        if absent:
            if writer.done():
                return writer.result()
            raise store.EvidenceNotFound("已核实原事件未提交")
        raise CommitUnconfirmed("原事务提交结果在确认时限内仍未知")
    finally:
        if reader is not None:
            reader.cancel()


def _write_once(
    operation: Callable[[float], store.Receipt], commit: store.EventCommit, deadline: float, recovery_deadline: float,
) -> store.Receipt:
    """等待本次工作线程退出或独立确认；排队和执行都计入同一笔预算。"""
    if not _slots.acquire(timeout=max(0.0, deadline - monotonic())):
        raise store.WriteNotCommitted("等待核心证据写入槽超时")
    with _health_lock:
        _health["pending"] += 1
    try:
        future = _workers.submit(operation, deadline)
    except BaseException:
        with _health_lock:
            _health["pending"] -= 1
        _slots.release()
        raise
    future.add_done_callback(_released)
    try:
        return future.result(timeout=max(0.0, deadline - monotonic()))
    except store.WriteNotCommitted:
        raise
    except Exception:
        if commit.candidate is None:
            if future.cancel():
                raise store.WriteNotCommitted("证据写入尚未开始") from None
            # 在原工作线程退出事务前，不能依据尚无收据就重发 INSERT。
            return future.result(timeout=max(0.0, recovery_deadline - monotonic()))
        result = _confirm_commit(future, commit, recovery_deadline)
        with _health_lock:
            _health["recovered_commits"] += 1
        return result


def _commit(
    operation: Callable[[float], store.Receipt], commit: store.EventCommit, config: CaptureConfig,
) -> store.Receipt:
    """只有确知未提交才重试一次证据写入，回查和重试共享同一个恢复截止时刻。"""
    started = monotonic()
    deadline = started + config.persist_timeout_ms / 1000
    recovery_deadline = deadline + config.commit_confirmation_ms / 1000
    try:
        result = _write_once(operation, commit, deadline, recovery_deadline)
    except store.WriteNotCommitted:
        if monotonic() >= recovery_deadline:
            raise
        commit.candidate = None
        with _health_lock:
            _health["write_retries"] += 1
        result = _write_once(operation, commit, recovery_deadline, recovery_deadline)
    with _health_lock:
        _health["last_commit_at"] = store.utc_now()
        _health["last_write_ms"] = (monotonic() - started) * 1000
        _health["duplicate_events"] += int(result.duplicate)
        _health["missing_parents"] += result.missing_parents
    return result


def write_health() -> dict[str, Any]:
    """核心写入状态只提供计数和时间。"""
    with _health_lock:
        return {**_health, "covered_entrypoints": sorted(_observed_entries)}


def record_integrity_failure() -> None:
    """将正文完整性错误与写入失败独立计数。"""
    with _health_lock:
        _health["integrity_failures"] += 1


def _failure_reason(error: Exception) -> str:
    if isinstance(error, PayloadTooLarge):
        return "payload_too_large"
    if isinstance(error, store.QuotaExceeded):
        return "storage_quota_exceeded"
    if isinstance(error, CommitUnconfirmed):
        return "commit_unconfirmed"
    if isinstance(error, TimeoutError):
        return "persist_timeout"
    if isinstance(error, store.EvidenceConflict):
        return "evidence_conflict"
    return PERSIST_FAILURE


class Execution:
    """执行根及其唯一的派发门禁，跨线程复用同一个实例。"""

    def __init__(
        self, entrypoint: str, trace_id: str, *, session_id: str | None,
        origin_trace_id: str | None, task_run_id: int | None, index_run_id: int | None,
        plan_execution_id: str | None,
    ) -> None:
        if not _ID.fullmatch(trace_id) or (origin_trace_id is not None and not _ID.fullmatch(origin_trace_id)):
            raise ValueError("执行标识必须是 32 位小写十六进制")
        self.trace_id = trace_id
        self.session_id = session_id
        self.principal = default_principal()
        self.chat_references: list[dict[str, Any]] = []
        from client.services.chat_limits import for_execution
        self.chat_limits = for_execution(self.principal, trace_id, entrypoint)
        self.config = capture_config()
        self._gate = RLock()
        self._failure: str | None = None
        self._sealed = False
        self._terminal_unconfirmed = False
        self._active: set[str] = set()
        self._missing: list[dict[str, Any]] = []
        self._effects: dict[str, dict[str, Any]] = {}
        self._attempts: dict[str, int] = {}
        self._request_versions: dict[tuple[str, str, str], tuple[str, str | None]] = {}
        self._last_request_version: dict[str, str] = {}
        self._framework_tools: dict[str, ToolCallReceipt | None] = {}
        self._framework_deliveries: dict[str | None, dict[str, FrameworkToolDelivery | None]] = {}
        self._pending_tool_previews: dict[str, ToolPreview | None] = {}
        self.session_history: tuple[list[dict[str, Any]], str] | None = None
        self.rag = RagEvidence()
        self._status: str | None = None
        self._outcome: str | None = None
        settings = app_config.load_settings()
        self._secrets = configured_secrets(settings)
        config_fingerprint = sha256(store.json_text(event_data({
            "capture": asdict(self.config), "settings": settings,
        }, self._secrets)).encode("utf-8")).hexdigest()
        now = store.utc_now()
        process = lifecycle.process_identity()
        initial = {
            "trace_id": trace_id, "principal": self.principal, "entrypoint": entrypoint, "session_id": session_id,
            "origin_trace_id": origin_trace_id, "task_run_id": task_run_id, "index_run_id": index_run_id,
            "plan_execution_id": plan_execution_id, "process_instance": process.instance,
            "process_host": process.host, "process_id": process.pid, "process_token": process.token,
            "code_version": build_revision(), "config_fingerprint": config_fingerprint,
            "started_at": now, "heartbeat_at": now, **_otel_ids(),
        }
        try:
            event_id = uuid4().hex
            commit = store.EventCommit(trace_id, self.principal, event_id)
            _commit(lambda deadline: store.create_trace(initial, event_id, deadline=deadline, commit=commit),
                    commit, self.config)
        except Exception as error:
            raise self._fault("trace.started", None, error) from None
        with _health_lock:
            _observed_entries.add(entrypoint)

    @property
    def failed(self) -> bool:
        """判断执行根是否已因证据异常关闭派发许可。"""
        with self._gate:
            return self._failure is not None

    def has_committed_effect(self) -> bool:
        """判断当前执行是否已有确认的业务提交。"""
        with self._gate:
            return any(effect["effect_status"] == "committed" for effect in self._effects.values())

    def bind_framework_tool(self, phase_id: str, receipt: ToolCallReceipt) -> None:
        """把框架的单个命令作用域关联到宿主执行回执。"""
        with self._gate:
            self._framework_tools[phase_id] = None if phase_id in self._framework_tools else receipt

    def framework_tool(self, phase_id: str) -> ToolCallReceipt | None:
        """仅返回可唯一对应的同轮工具回执。"""
        with self._gate:
            return self._framework_tools.get(phase_id)

    def remember_tool_preview(self, action_call_id: str, preview: ToolPreview) -> None:
        """在框架交付前关联其观察到的初次预览。"""
        with self._gate:
            if action_call_id not in self._pending_tool_previews:
                self._pending_tool_previews[action_call_id] = preview
            elif self._pending_tool_previews[action_call_id] != preview:
                self._pending_tool_previews[action_call_id] = None

    def record_framework_delivery(
        self, stage_id: str | None, phase_id: str, action_call_id: str, record: dict[str, Any], data: dict[str, Any],
    ) -> None:
        """提交框架交付的原样记录，用角色节点和调用 ID 限定下游关联。"""
        with self._gate:
            deliveries = self._framework_deliveries.setdefault(stage_id, {})
            if action_call_id in deliveries:
                self._pending_tool_previews.pop(action_call_id, None)
                original = deliveries[action_call_id]
                if original is not None and original.links["framework_run_id"] != phase_id:
                    deliveries[action_call_id] = None
                    self.mark_missing("ambiguous_framework_action_call", span_id=stage_id)
                return
            tool = self._framework_tools.get(phase_id)
            links = {
                "framework_run_id": phase_id, "action_call_id": action_call_id,
                "tool": data.get("tool") or record.get("tool_name"),
                "raw_tool_span_id": (tool.span_id or tool.reused_from_span_id) if tool else None,
                "raw_tool_payload_id": tool.raw_payload_id if tool else None,
                "consumption_span_id": tool.consumption_span_id if tool else None,
                "consumed_payload_id": tool.consumed_payload_id if tool else None,
                "reused": tool.reused if tool else None,
            }
            node_id = (tool.consumption_span_id or tool.span_id) if tool else None
            preview = self._pending_tool_previews.pop(action_call_id, None)
            archived = {"record": record, "initial_preview_projection": preview.facts if preview else None}
            saved = self._write(
                "tool.framework.delivery", span_id=node_id or stage_id, value=archived,
                label="框架交付和裁剪记录", data={**data, **links},
            )
            deliveries[action_call_id] = FrameworkToolDelivery(
                {**links, "framework_payload_id": saved.payload_id}, preview.fingerprint if preview else None,
            )

    def framework_deliveries(self, stage_id: str | None) -> dict[str, FrameworkToolDelivery]:
        """取该节点已唯一关联的工具交付，供实际请求核对。"""
        with self._gate:
            return {key: item for key, item in self._framework_deliveries.get(stage_id, {}).items()
                    if item is not None}

    def ensure_open(self) -> None:
        """在同一个许可锁内核对能否继续调用下游。"""
        with self._gate:
            if self._failure is not None:
                raise EvidenceError(self._failure)
            if self._sealed:
                raise RuntimeError("执行根已终结")

    def add_credentials(self, *values: str) -> None:
        """补充实际调用使用的凭据，仅留在执行进程内参与脱敏。"""
        with self._gate:
            self._secrets = tuple(sorted(set(self._secrets).union(filter(None, values)), key=lambda s: (-len(s), s)))

    def credential_values(self) -> tuple[str, ...]:
        """返回仅用于本进程原始响应脱敏的凭据副本。"""
        with self._gate:
            return self._secrets

    def request_version(
        self, runtime_request: str, runtime_response: str, actual_content: bytes,
    ) -> tuple[str, str | None]:
        """同一运行请求和实体保留逻辑 ID。新的运行响应或实体保留前因。"""
        key = runtime_request, runtime_response, sha256(actual_content).hexdigest()
        with self._gate:
            self.ensure_open()
            version = self._request_versions.get(key)
            if version is None:
                version = uuid4().hex, self._last_request_version.get(runtime_request)
                self._request_versions[key] = version
                self._last_request_version[runtime_request] = version[0]
            return version

    def link_otel_context(self) -> None:
        """以 SDK 实际返回的跨度标识关联当前执行。"""
        ids = _otel_ids()
        if ids:
            self._write("trace.otel_linked", data=ids, update_run=ids)
            otel.get_current_span().set_attribute("qtrader.trace_id", self.trace_id)

    def link_index_run(self, index_run_id: int) -> None:
        """关联已由业务库分配的索引运行 ID。"""
        fields = {"index_run_id": index_run_id}
        self._write("rag.index.run.linked", data=fields, update_run=fields)

    def link_plan_approval(self, execution_id: str, *, origin_trace_id: str | None = None) -> None:
        """关联服务端已验证的审批执行和预览来源。"""
        fields = {"plan_execution_id": execution_id}
        if origin_trace_id is not None:
            if not _ID.fullmatch(origin_trace_id):
                raise ValueError("预览来源标识无效")
            fields["origin_trace_id"] = origin_trace_id
        self._write("plan.approval.linked", data=fields, update_run=fields)

    def record_interruption(self, event_type: str, *, data: dict[str, Any], confirmed_work: bool) -> None:
        """记录归档故障后已知的终止范围和业务效果。"""
        with self._gate:
            if self._failure is None:
                raise RuntimeError("执行许可仍开放，不是证据故障中止")
            if confirmed_work:
                self._outcome = "partial"
            self._write(event_type, data=data, settle=True)

    def next_attempt(self, logical_request_id: str) -> int:
        """为同一逻辑请求发行有序的实际尝试编号。"""
        with self._gate:
            self.ensure_open()
            index = self._attempts.get(logical_request_id, 0) + 1
            self._attempts[logical_request_id] = index
            return index

    def reject_capture(self, event_type: str, span_id: str | None, error: Exception) -> NoReturn:
        """无法保存已知必需正文时，记录原因并关闭后续派发。"""
        raise self._fault(event_type, span_id, error) from None

    def _fault(self, event_type: str, span_id: str | None, error: Exception) -> EvidenceError:
        reason = _failure_reason(error)
        with self._gate:
            if self._failure is None:
                self._failure = reason
            self._missing.append({
                "event_type": event_type, "span_id": span_id, "reason": reason,
                "in_flight": sorted(self._active),
            })
        with _health_lock:
            _health["write_failures"] += 1
            _health["last_error"] = reason
            _health["last_failure_at"] = store.utc_now()
        logger.error("执行证据提交失败 trace=%s event=%s reason=%s", self.trace_id, event_type, reason)
        return EvidenceError(reason)

    def _retained_until(self) -> datetime | None:
        if self.config.payload_retention_days is None:
            return None
        return store.utc_now() + timedelta(days=self.config.payload_retention_days)

    def _write(
        self, event_type: str, *, span_id: str | None = None, value: Any = _UNSET,
        label: str | None = None, format: str | None = None, event_id: str | None = None,
        data: dict[str, Any] | None = None, reference: store.PayloadReference | None = None,
        start_span: dict[str, Any] | None = None, end_span: dict[str, Any] | None = None,
        update_run: dict[str, Any] | None = None, producer_complete: bool | None = None,
        capture_complete: bool = True, settle: bool = False,
        summarize_payload: Callable[[store.Payload], dict[str, Any]] | None = None,
    ) -> store.Receipt:
        # 输入提交确认和许可发放在同一把锁内，与故障关闭互斥。
        with self._gate:
            if not settle:
                self.ensure_open()
            occurred_at = store.utc_now()
            stable_id = event_id or uuid4().hex
            try:
                payload: store.Payload | store.PayloadReference | None = reference
                if value is not _UNSET:
                    if not label:
                        raise ValueError("必需正文须声明用途")
                    payload = prepare_payload(
                        value, label=label, format=format, chunk_bytes=self.config.payload_chunk_bytes,
                        max_bytes=self.config.max_payload_bytes, retained_until=self._retained_until(),
                        producer_complete=producer_complete, capture_complete=capture_complete, secrets=self._secrets,
                    )
                if summarize_payload is not None:
                    assert isinstance(payload, store.Payload)
                    data = {**(data or {}), **summarize_payload(payload)}
                clean_data = event_data(data, self._secrets) if data else None
                if end_span is not None and end_span.get("response_id") is not None:
                    end_span["response_id"] = event_data(
                        {"response_id": end_span["response_id"]}, self._secrets,
                    )["response_id"][:160]
                commit = store.EventCommit(self.trace_id, self.principal, stable_id)
                receipt = _commit(lambda deadline: store.write_event(
                    self.trace_id, self.principal, event_type, event_id=stable_id, occurred_at=occurred_at,
                    deadline=deadline, span_id=span_id, data=clean_data, payload=payload,
                    start_span=start_span, end_span=end_span, update_run=update_run,
                    budget_bytes=self.config.storage_budget_bytes, commit=commit,
                ), commit, self.config)
            except Exception as error:
                if event_type == "trace.finished" and isinstance(error, CommitUnconfirmed):
                    self._terminal_unconfirmed = True
                raise self._fault(event_type, span_id, error) from None
            if not capture_complete:
                self._missing.append({
                    "event_type": event_type, "span_id": span_id,
                    "payload_id": receipt.payload_id, "reason": "capture_incomplete",
                })
            if span_id is not None and start_span is not None:
                self._active.add(span_id)
            if span_id is not None and end_span is not None:
                self._active.discard(span_id)
            return receipt

    def reference_payload(
        self, source_trace_id: str, source_payload_id: str, label: str, *,
        consumer_span_id: str | None = None,
    ) -> str:
        """声明实际消费的来源，提交本执行的受控引用后返回本地正文标识。"""
        reference = store.PayloadReference(
            uuid4().hex, label, source_trace_id, source_payload_id, self._retained_until(),
        )
        self._write("payload.referenced", span_id=consumer_span_id, reference=reference,
                    data={"source_trace_id": source_trace_id, "source_payload_id": source_payload_id})
        return reference.payload_id

    def mark_missing(self, reason: str, *, span_id: str | None = None) -> None:
        """保存已知缺口，使执行证据完整度能独立于业务状态计算。"""
        with self._gate:
            self._missing.append({"reason": reason, "span_id": span_id})
            self._write("evidence.missing", span_id=span_id, data={"reason": reason})

    def finish(self, *, status: str = "succeeded", outcome: str = "completed", error_code: str | None = None) -> None:
        """按真实结局提交独立的执行、业务和证据三种状态。"""
        if status not in _TERMINAL or outcome not in _OUTCOMES:
            raise ValueError("执行或业务终态不符合 Spec 113")
        with self._gate:
            self.ensure_open()
            self._status, self._outcome = status, outcome
            self._settle(error_code)

    def _settle(self, error_code: str | None = None) -> None:
        with self._gate:
            if self._sealed or self._terminal_unconfirmed:
                return
            now = store.utc_now()
            status = self._status or ("failed" if self._failure else "succeeded")
            committed = self.has_committed_effect()
            outcome = self._outcome or ("completed" if not self._failure else ("partial" if committed else "failed"))
            missing = [*self._missing, *({"span_id": span_id, "reason": "terminal_unobserved"}
                                         for span_id in sorted(self._active))]
            state = "failed" if self._failure else ("partial" if missing else "complete")
            error = PERSIST_FAILURE if self._failure else error_code
            receipt = self._write("trace.finished", data={
                "status": status, "outcome": outcome, "evidence_state": state,
                "in_flight": sorted(self._active), "error_code": error,
                **({"business_effects": list(self._effects.values())} if self._failure and self._effects else {}),
            }, update_run={
                "status": status, "outcome": outcome, "evidence_state": state, "error_code": error,
                "missing": store.json_text(missing), "finished_at": now, "heartbeat_at": now,
            }, settle=True)
            self._sealed = True
            logger.info("执行证据已终结 trace=%s status=%s evidence=%s", self.trace_id, status,
                        "partial" if state == "complete" and receipt.missing_parents else state)


@dataclass(slots=True)
class Span:
    """宿主发行的执行节点，原始结果提交后才能供业务消费。"""

    run: Execution
    span_id: str
    started: float
    terminal: bool = False
    input_payload_id: str | None = None
    tool_receipt: ToolCallReceipt | None = None
    tool_conclusion: ToolConclusion | None = None

    def note_effect(self, *, status: str, operation: str, **identifiers: int | str) -> None:
        """保留已获许可的写入回执，正文提交故障时仍能区分已确认和未知。"""
        if status not in {"committed", "unknown"}:
            raise ValueError("写入效果必须已确认或未知")
        with self.run._gate:
            self.run._effects[self.span_id] = {
                "span_id": self.span_id, "operation": operation, "effect_status": status, **identifiers,
            }

    def record(
        self, event_type: str, value: Any = _UNSET, *, label: str | None = None,
        format: str | None = None, data: dict[str, Any] | None = None,
        producer_complete: bool | None = None, capture_complete: bool = True, settle: bool = False,
    ) -> str | None:
        """为该节点提交中间证据，适用于响应完成前的流式分批。"""
        return self.run._write(
            event_type, span_id=self.span_id, value=value, label=label, format=format, data=data,
            producer_complete=producer_complete, capture_complete=capture_complete, settle=settle,
        ).payload_id

    def finish(
        self, value: Any = _UNSET, *, label: str | None = None, format: str | None = None,
        status: str = "succeeded", error_code: str | None = None,
        response_presence: str | None = None, response_id: str | None = None,
        producer_complete: bool | None = None, capture_complete: bool = True,
        data: dict[str, Any] | None = None,
    ) -> str | None:
        """提交原始返回与事实终态，已获许可的在途结果仍可归档。"""
        if self.terminal:
            raise RuntimeError("节点已结束")
        receipt = self.run._write(
            "span.finished", span_id=self.span_id, value=value, label=label, format=format, data=data,
            producer_complete=producer_complete, capture_complete=capture_complete, settle=True,
            end_span={"status": status, "error_code": error_code, "response_presence": response_presence,
                      "response_id": response_id, "finished_at": store.utc_now(),
                      "duration_ms": round((monotonic() - self.started) * 1000, 3)},
        )
        self.terminal = True
        if self.tool_receipt is not None and label == "raw_tool_result":
            self.tool_receipt.raw_payload_id = receipt.payload_id
        if self.run.failed:
            raise EvidenceError(self.run._failure or PERSIST_FAILURE)
        return receipt.payload_id


_current_run: ContextVar[Execution | None] = ContextVar("agent_evidence_run", default=None)
_current_span: ContextVar[Span | None] = ContextVar("agent_evidence_span", default=None)


@dataclass(slots=True)
class ToolCallReceipt:
    """框架命令关联的持久化回执，span_id 只计本次物理执行。"""

    span_id: str | None = None
    raw_payload_id: str | None = None
    consumption_span_id: str | None = None
    consumed_payload_id: str | None = None
    reused_from_span_id: str | None = None
    reused: bool = False


_tool_receipt: ContextVar[tuple[Execution | None, Span | None, str, ToolCallReceipt] | None] = ContextVar(
    "agent_evidence_tool_receipt", default=None,
)


@contextmanager
def capture_tool_span(name: str, receipt: ToolCallReceipt | None) -> Iterator[None]:
    """把本次调用的直接执行节点传回宿主，复用及跳过不设置标识。"""
    if receipt is None:
        yield
        return
    token = _tool_receipt.set((current_run(), current_span(), name, receipt))
    try:
        yield
    finally:
        _tool_receipt.reset(token)


def current_run() -> Execution | None:
    """返回当前任务显式携带的执行根。"""
    return _current_run.get()


def current_span() -> Span | None:
    """返回当前任务显式携带的执行节点。"""
    return _current_span.get()


@contextmanager
def execution(
    entrypoint: str, *, trace_id: str | None = None, session_id: str | None = None,
    origin_trace_id: str | None = None, task_run_id: int | None = None, index_run_id: int | None = None,
    plan_execution_id: str | None = None,
) -> Iterator[Execution]:
    """提交根记录再进入请求；归档故障退出时保留可确认的事实。"""
    run = Execution(entrypoint, trace_id or uuid4().hex, session_id=session_id, origin_trace_id=origin_trace_id,
                    task_run_id=task_run_id, index_run_id=index_run_id, plan_execution_id=plan_execution_id)
    root_token = _current_run.set(run)
    span_token = _current_span.set(None)
    lifecycle.track(run.trace_id)
    try:
        lifecycle.start_maintenance(run.config)
        try:
            yield run
            if run.failed:
                raise EvidenceError(run._failure or PERSIST_FAILURE)
            run._settle()
        except EvidenceError as error:
            try:
                run._settle(PERSIST_FAILURE)
            except EvidenceError:
                # 原故障已经显式返回，根仍可由进程状态核对并标出未确认。
                pass
            with run._gate:
                error.trace_id = run.trace_id
                error.effects = tuple(event_data(effect, run._secrets) for effect in run._effects.values())
            raise
        except BaseException as error:
            if run._sealed:
                raise
            if run.failed:
                run._settle(PERSIST_FAILURE)
                raise EvidenceError(run._failure or PERSIST_FAILURE) from None
            status = "failed" if isinstance(error, Exception) else "cancelled"
            run.finish(status=status, outcome="partial" if run.has_committed_effect() else "failed",
                       error_code=type(error).__name__)
            raise
    finally:
        lifecycle.untrack(run.trace_id)
        _current_span.reset(span_token)
        _current_run.reset(root_token)


def start_span(
    kind: str, name: str, *, inputs: Any = _UNSET, label: str = "actual_input",
    format: str | None = None, owner: str = "qtrader", task_id: int | str | None = None,
    logical_request_id: str | None = None, attempt_index: int | None = None,
    data: dict[str, Any] | None = None,
    summarize_input: Callable[[store.Payload], dict[str, Any]] | None = None,
) -> Span | None:
    """保存实际输入并授予节点执行许可。独立入口须先建立执行根。"""
    run = current_run()
    if run is None:
        return None
    parent = current_span()
    child = Span(run, uuid4().hex, monotonic())
    receipt = run._write(
        "span.started", span_id=child.span_id, value=inputs, label=label, format=format, data=data,
        summarize_payload=summarize_input,
        start_span={
            "parent_span_id": parent.span_id if parent else None, "kind": kind, "owner": owner, "name": name,
            "task_id": str(task_id) if task_id is not None else None, "logical_request_id": logical_request_id,
            "attempt_index": attempt_index, "started_at": store.utc_now(), **_otel_ids(),
        },
    )
    child.input_payload_id = receipt.payload_id
    tool = _tool_receipt.get()
    if kind == "tool" and tool is not None:
        tool_run, tool_parent, tool_name, tool_receipt = tool
        if tool_run is run and tool_parent is parent and tool_name == name and tool_receipt.span_id is None:
            tool_receipt.span_id = child.span_id
            child.tool_receipt = tool_receipt
    return child


@contextmanager
def span(
    kind: str, name: str, *, inputs: Any = _UNSET, label: str = "actual_input",
    format: str | None = None, owner: str = "qtrader", task_id: int | str | None = None,
    logical_request_id: str | None = None, attempt_index: int | None = None,
    data: dict[str, Any] | None = None,
) -> Iterator[Span | None]:
    """带父子关联的节点作用域，适合在同一上下文内生产结果。"""
    child = start_span(
        kind, name, inputs=inputs, label=label, format=format, owner=owner, task_id=task_id,
        logical_request_id=logical_request_id, attempt_index=attempt_index, data=data,
    )
    if child is None:
        yield None
        return
    run = child.run
    token = _current_span.set(child)
    try:
        yield child
        if not child.terminal:
            child.finish()
    except BaseException as error:
        if not child.terminal and not run.failed:
            child.finish(status="failed" if isinstance(error, Exception) else "cancelled",
                         error_code=type(error).__name__)
        raise
    finally:
        _current_span.reset(token)


def record(
    event_type: str, value: Any = _UNSET, *, label: str | None = None, format: str | None = None,
    data: dict[str, Any] | None = None, event_id: str | None = None,
    producer_complete: bool | None = None, capture_complete: bool = True,
) -> str | None:
    """保存当前节点的实际证据或关联事件并返回正文标识。"""
    run = current_run()
    if run is None:
        return None
    node = current_span()
    return run._write(
        event_type, span_id=node.span_id if node else None, value=value, label=label, format=format,
        data=data, event_id=event_id, producer_complete=producer_complete, capture_complete=capture_complete,
    ).payload_id
