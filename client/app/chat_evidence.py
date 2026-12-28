"""对话输入、执行终态与 SSE 发送边界的 Spec 113 适配。"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextvars import copy_context
import json
import re
from typing import Any

from client.infra import execution_evidence as evidence
from client.infra.evidence_stream import SseArchive
from client.services import execution_evidence_storage as storage


_ACCOUNT_TOOLS = {"get_trade_plan", "generate_trade_plan", "get_portfolio", "get_today_orders", "get_today_deals"}
_PERSONAL_TOOLS = {"search_memory", "save_memory", "list_stock_files", "read_stock_file", "write_stock_file"}


def _private_receipt(row: dict[str, Any]) -> str | None:
    """按实际任务和工具记录区分账户读取与操作者权限，公开角色回答不凭内容猜测。"""
    completion = row.get("completion")
    completion = completion if isinstance(completion, dict) else {}
    names = set()
    process = completion.get("process")
    if isinstance(process, dict):
        names.update(entry["tool"].get("name") for entry in process.get("entries") or []
                     if isinstance(entry, dict) and isinstance(entry.get("tool"), dict))
    if row.get("role") == "tool":
        names.add(row.get("name"))
    for tool in (*(row.get("tool_calls") or []), *(row.get("tool_results") or [])):
        names.add(tool.get("name"))
        if isinstance(tool.get("function"), dict):
            names.add(tool["function"].get("name"))
        if tool.get("plan_confirmation"):
            names.add("generate_trade_plan")
    if names & _PERSONAL_TOOLS:
        return "operator"
    if names & _ACCOUNT_TOOLS or any(isinstance(item, dict) and item.get("kind") in ("plan_read", "plan")
                                     for item in completion.get("outcomes") or []):
        return "account"
    return None


def private_history_scope(stored: list[dict[str, Any]]) -> tuple[set[int], set[str]]:
    """返回不自动外发的消息位置和当前无权引用的来源编号，包括分条工具和旧图复用。"""
    from client.app.chat_access import active
    from client.services.chat_attachment import message_images

    hidden: dict[int, str] = {}
    origins: dict[str, int] = {}
    start = 0
    required = None
    for index, row in enumerate(stored):
        if trace := row.get("trace_id"):
            origins.setdefault(trace, index)
        if row.get("role") == "user":
            start, required = index, None
            for image in message_images(row):
                # 旧单图回执可能是唯一的来源记录。已经公开的原图保留首次上传时的归属。
                if source := image.get("source_trace_id"):
                    inherited = hidden.get(origins.setdefault(source, index))
                    if inherited == "operator" or not required:
                        required = inherited
        elif (access := _private_receipt(row)) and required != "operator" and required != access:
            required = access
            hidden.update(dict.fromkeys(range(start, index), required))
        if required:
            hidden[index] = required
        if row.get("role") == "assistant" and (row.get("completion") or row.get("content") and not row.get("tool_calls")):
            start, required = index + 1, None
    identity = active.get()
    allowed = {"account": identity.account, "operator": identity.operator}
    return set(hidden), {source for source, position in origins.items() if position in hidden and not allowed[hidden[position]]}


def select_session_history(
    session_id: str, stored: list[dict[str, Any]], *, private_rows: set[int] | None = None,
) -> list[dict[str, Any]]:
    """应用会话历史规则，并保留所检查消息的实际取舍和来源。"""
    from client.services.chat_attachment import message_images

    limit = 100
    first = max(0, len(stored) - limit)
    if private_rows is None:
        private_rows, _ = private_history_scope(stored)
    history: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    for index, message in enumerate(stored[first:], start=first):
        role = message.get("role")
        content = message.get("content")
        decision = {"message_index": index, "role": role, "source_trace_id": message.get("trace_id")}
        if index in private_rows:
            decision.update(reason="private_tool_turn")
            decisions.append(decision)
            continue
        if role not in ("user", "assistant"):
            reason = "non_conversational_role"
        elif message.get("execution_error"):
            reason = "failed_turn"
        elif not content and not (role == "user" and message_images(message)):
            reason = "empty_message"
        else:
            reason = None
        if reason is not None:
            decision.update(reason=reason, original_content=content)
        else:
            field = "routing_text" if "routing_text" in message else "content"
            selected = message[field]
            decision.update(selected_index=len(history), content_field=field)
            if (role == "assistant" and field == "routing_text" and index >= len(stored) - 6
                    and message.get("analysis_summary")):
                selected += "\n已复核的历史要点（仅用于理解指代，不作为最新事实或操作授权）" + json.dumps(
                    message["analysis_summary"], ensure_ascii=False, separators=(",", ":"))
                decision["analysis_summary_included"] = True
            if field == "routing_text" and selected != content:
                decision["original_content"] = content
            images = message_images(message) if role == "user" else []
            history.append({"role": role, "content": selected, **({"images": images} if images else {})})
            if role == "assistant":
                replies.append(message)
        decisions.append(decision)

    decision_id = evidence.record("context.history_decisions", decisions, label="session_history_selection", data={
        "source_session_id": session_id, "history_limit": limit, "window_start": first,
    })
    selected_id = evidence.record("context.history_selected", history, label="selected_history", data={
        "source_session_id": session_id, "stored_messages": len(stored),
        "examined_messages": len(decisions), "selected_messages": len(history),
        "rule": "last100_user_assistant_without_failure", "source_payload_id": decision_id,
        "source_trace_ids": [reply["trace_id"] for reply in replies if reply.get("trace_id")],
    })
    run = evidence.current_run()
    if run is not None and selected_id is not None:
        run.session_history = (history, selected_id)
    link_session_replies(session_id, replies)
    return history


def session_history_source(history: list[dict[str, Any]] | None) -> dict[str, str] | None:
    """只关联被当前模型阶段实际接收的那份会话历史。"""
    run = evidence.current_run()
    source = run.session_history if run is not None else None
    if source is not None and source[0] is history:
        return {"source_payload_id": source[1]}
    return None


def link_session_replies(session_id: str, messages: Iterable[dict[str, Any]]) -> None:
    """把实际使用的历史回合连到本会话已提交的正文，旧历史写明来源状态。"""
    run = evidence.current_run()
    if run is None:
        return
    trace_ids = list(dict.fromkeys(
        trace_id for message in messages
        if isinstance(trace_id := message.get("trace_id"), str) and re.fullmatch(r"[0-9a-f]{32}", trace_id)
        and trace_id != run.trace_id
    ))
    node = evidence.current_span()
    for start in range(0, len(trace_ids), 100):
        batch = tuple(trace_ids[start:start + 100])
        try:
            sources = storage.session_reply_sources(run.principal, session_id, batch)
        except Exception as error:
            run.reject_capture("context.session_source.failed", node.span_id if node else None, error)
        for trace_id in batch:
            source = sources.get(trace_id)
            if source is not None and source["expired_at"] is None:
                run.reference_payload(trace_id, source["payload_id"], "session_reply_source",
                                      consumer_span_id=node.span_id if node else None)
            else:
                evidence.record("context.session_source.unavailable", data={
                    "source_trace_id": trace_id, "session_id": session_id,
                    "reason": "expired" if source is not None else "source_capture_unavailable",
                })


class SseDelivery:
    """用发送者的实际 UTF-8 范围区分已提交、交给 WSGI 和连接中断。"""

    def __init__(self, run: evidence.Execution) -> None:
        self.run = run
        self.archive = SseArchive()
        self.done: dict[str, Any] | None = None
        self.handed_off_to = 0
        self.offered_to = 0
        self.last_payload_id: str | None = None

    def note_terminal(self, frame: str) -> None:
        """从实际生成的终止帧获取业务结局。"""
        if frame.startswith("event: done\n"):
            self.done = json.loads(frame.split("\n", 2)[1].removeprefix("data: "))

    def send(self, frame: str) -> Generator[str, None, None]:
        """先保存发送意图。取流者继续迭代时记录已交给 WSGI 的边界。"""
        self.note_terminal(frame)
        event_type = frame.partition("\n")[0].removeprefix("event: ")
        try:
            raw = frame.encode("utf-8")
            batch = self.archive.append(raw, self.run.credential_values(), terminal=event_type == "done")
        except Exception as error:
            self.run.reject_capture("sse.delivery.classify", None, error)
        payload_id = evidence.record(
            "sse.delivery.intent", batch.body, label="actual_sse_frame",
            data={
                **batch.metadata, "event_type": event_type, "delivery_state": "intent_committed",
                "previous_handoff_to": self.handed_off_to,
            },
        )
        self.last_payload_id = payload_id
        self.offered_to += len(raw)
        yield frame
        start = self.handed_off_to
        self.handed_off_to = self.offered_to
        evidence.record("sse.delivery.handed_off", data={
            "payload_id": payload_id, "from": start, "to": self.handed_off_to, "boundary": "wsgi",
        })

    def record_disconnect(self) -> None:
        """记录连接关闭时最后一次能核验的交付范围。"""
        evidence.record("sse.delivery.closed", data={
            "last_payload_id": self.last_payload_id,
            "last_confirmed_handoff_to": self.handed_off_to, "offered_to": self.offered_to,
            "delivery_state": "unknown" if self.offered_to > self.handed_off_to else "closed",
        })

    def finish(self) -> None:
        """分别结束执行与业务结果，完整度由归档核心计算。"""
        if self.done is None:
            self.run.mark_missing("sse_terminal_unobserved")
            self.run.finish(status="failed", outcome="failed", error_code="missing_sse_terminal")
            return
        reason = self.done.get("reason")
        statuses = {row.get("status") for row in self.done.get("outcomes", [])}
        if reason == "cancelled":
            self.run.finish(status="cancelled", outcome="partial" if self.handed_off_to else "failed")
        elif reason in {"error", "circuit_break"}:
            self.run.finish(status="failed", outcome="failed", error_code=str(reason))
        elif statuses == {"failed"}:
            self.run.finish(status="failed", outcome="failed", error_code="all_subtasks_failed")
        elif statuses & {"failed", "partial"}:
            self.run.finish(outcome="partial")
        elif reason == "clarify" or "waiting_clarification" in statuses:
            self.run.finish(outcome="needs_clarification")
        elif "waiting_confirmation" in statuses:
            self.run.finish(outcome="needs_confirmation")
        elif statuses == {"no_data"}:
            self.run.finish(outcome="no_data")
        elif "completed" in statuses and statuses & {"no_data", "unsupported"}:
            self.run.finish(outcome="partial")
        else:
            self.run.finish()


def observe_turn(
    source: Generator[str, None, None], *, entrypoint: str, trace_id: str, session_id: str,
    origin_trace_id: str | None, inputs: dict[str, Any], cancel_work: Callable[[], bool],
) -> Generator[str, None, None]:
    """仅在本轮生成器和它显式派发的任务中绑定执行上下文。"""
    context = copy_context()

    def observed() -> Generator[str, None, None]:
        with evidence.execution(entrypoint, trace_id=trace_id, session_id=session_id,
                                origin_trace_id=origin_trace_id) as run:
            evidence.record("chat.input", inputs, label="user_request")
            delivery = SseDelivery(run)
            try:
                for frame in source:
                    yield from delivery.send(frame)
            except GeneratorExit:
                try:
                    delivery.record_disconnect()
                    # 原会话策略继续完成本轮保存，断开后的帧只用于确认实际业务结局。
                    for frame in source:
                        delivery.note_terminal(frame)
                    delivery.finish()
                except evidence.EvidenceError:
                    cancel_work()
                    source.close()
                    raise
                raise
            except evidence.EvidenceError:
                cancel_work()
                source.close()
                raise
            except BaseException:
                source.close()
                raise
            else:
                delivery.finish()

    iterator = observed()
    try:
        while True:
            yield context.run(next, iterator)
    except StopIteration:
        return
    finally:
        context.run(iterator.close)
