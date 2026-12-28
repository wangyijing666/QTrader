"""用检索回执、框架动作 ID 和模型出口关联研报证据。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from typing import TYPE_CHECKING, Any

from client.infra.agently_tool_evidence import CollectedToolText, WireActions, prompt_input_locations, read_wire_actions

if TYPE_CHECKING:
    from client.infra.execution_evidence import Span

_TOOL = "search_research_kb"
_URL = re.compile(r"""https?://[^\s<>()\[\]"'，。；、]+""")
_CHUNK_ID = re.compile(r"(?:\bchunk_id\s*[:=]\s*|片段\s*(?:ID|编号)\s*[#：:]?\s*)([0-9]+)", re.I)


@dataclass(frozen=True, slots=True)
class _Delivery:
    """已提交的工具正文及其实际采用的研报版本。"""

    payload_id: str
    accepted_payload_id: str | None
    tool_span_id: str
    snapshots: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class WireInput:
    """一次实际 HTTP 请求中的片段及其生产者回执。"""

    stage_id: str | None
    attempt_id: str
    items: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class _Conclusion:
    """收尾阶段实际装配的工具文本和它所替代的角色请求。"""

    role_stage_id: str
    prompt: str
    items: tuple[dict[str, Any], ...]


def action_phase_id() -> str | None:
    """读取框架当前正在执行的那个动作，而非按工具名关联。"""
    from agently.core.runtime import get_current_tool_phase_run_context

    context = get_current_tool_phase_run_context()
    return context.run_id if context is not None and context.run_kind == "action" else None


def _result_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict) or value.get("verdict") != "answer":
        return []
    items = value.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


class RagEvidence:
    """一次执行内的证据索引。所有正文的事实源仍是已提交的归档。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._accepted: dict[str, tuple[str, tuple[dict[str, Any], ...]]] = {}
        self._deliveries: dict[str, _Delivery] = {}
        self._phases: dict[str, _Delivery] = {}
        self._bound: dict[str, tuple[_Delivery, str | None]] = {}
        self._model_inputs: list[WireInput] = []
        self._response_texts: dict[str, str] = {}
        self._verified: dict[tuple[str, Any], list[dict[str, Any]]] = {}
        self._conclusions: dict[str, _Conclusion] = {}

    def accept(self, span_id: str, payload_id: str, snapshots: list[dict[str, Any]]) -> None:
        """记住这个物理工具实际采用的版本，供预算处理后关联。"""
        with self._lock:
            self._accepted[span_id] = (payload_id, tuple(snapshots))

    def accepted_payload(self, span_id: str) -> str | None:
        """返回这个工具的检索决定正文，不匹配其他并发工具。"""
        with self._lock:
            entry = self._accepted.get(span_id)
            return entry[0] if entry else None

    def deliver(self, tool_span_id: str, payload_id: str, result: dict[str, Any]) -> None:
        """关联实际留下的完整片段及动作执行 ID。"""
        phase = action_phase_id()
        with self._lock:
            accepted = self._accepted.pop(tool_span_id, None)
            if phase is None:
                return
            items = _result_items(result)
            sources = {item["chunk_id"]: item for item in accepted[1]} if accepted else {}
            selected = []
            for item in items:
                source = sources.get(item.get("chunk_id"))
                if source is not None and source["text"] == item.get("text") and source["source"] == item.get("source"):
                    selected.append(source)
            delivery = _Delivery(payload_id, accepted[0] if accepted else None, tool_span_id, tuple(selected))
            self._deliveries[payload_id] = delivery
            self._phases[phase] = delivery

    def action_delivery(self, phase_id: str | None) -> str | None:
        """取得能由本轮工具缓存复用的物理交付回执。"""
        with self._lock:
            entry = self._phases.get(phase_id) if phase_id else None
            return entry.payload_id if entry else None

    def reuse(self, phase_id: str, source_payload_id: str) -> None:
        """把真实缓存消费者关联到同一个工具来源。"""
        with self._lock:
            if delivery := self._deliveries.get(source_payload_id):
                self._phases[phase_id] = delivery

    def bind_action(self, phase_id: str, action_call_id: str, stage_id: str | None) -> dict[str, Any] | None:
        """用框架动作完成事件将物理交付关联到入模所用的动作调用 ID。"""
        with self._lock:
            delivery = self._phases.get(phase_id)
            if delivery is None:
                return None
            before = self._bound.get(action_call_id)
            if before is not None and before != (delivery, stage_id):
                return None
            self._bound[action_call_id] = (delivery, stage_id)
            return {"framework_run_id": phase_id, "action_call_id": action_call_id,
                    "source_span_id": delivery.tool_span_id, "source_payload_id": delivery.payload_id,
                    "accepted_payload_id": delivery.accepted_payload_id}

    def conclusion_material(self, role_stage_id: str, action_call_id: str) -> CollectedToolText | None:
        """向收尾请求交付同一角色已绑定的完整原文及出处。"""
        with self._lock:
            bound = self._bound.get(action_call_id)
            if bound is None or bound[1] != role_stage_id or not bound[0].snapshots:
                return None
            delivery = bound[0]
        items = [{key: snapshot[key] for key in ("chunk_id", "text", "source")} for snapshot in delivery.snapshots]
        text = json.dumps({"verdict": "answer", "items": items}, ensure_ascii=False)
        return CollectedToolText(_TOOL, text, action_call_id, delivery.payload_id)

    def stage_conclusion(
        self, stage_id: str, role_stage_id: str, prompt: str, collected: list[CollectedToolText], limit: int,
    ) -> None:
        """记录收尾模板实际保留的完整研报对象，不将截断的对象认作完整片段。"""
        with self._lock:
            related = {key: value for key, (value, role) in self._bound.items() if role == role_stage_id}
        if not related:
            return
        matches: list[dict[str, Any]] = []
        for entry in collected:
            action_id = entry.action_call_id
            if entry.name != _TOOL or action_id is None or (delivery := related.get(action_id)) is None:
                continue
            try:
                result = json.loads(entry.text)
            except (TypeError, ValueError):
                continue
            for item in _result_items(result):
                exact = json.dumps(item, ensure_ascii=False, default=str)
                if exact not in entry.text[:limit]:
                    continue
                for saved in delivery.snapshots:
                    if all(item.get(key) == saved[key] for key in ("chunk_id", "text", "source")):
                        matches.append({
                            **saved, "action_call_id": action_id, "payload_id": delivery.payload_id,
                            "accepted_payload_id": delivery.accepted_payload_id, "location": "role_conclusion.input",
                        })
        with self._lock:
            self._conclusions[stage_id] = _Conclusion(role_stage_id, prompt, tuple(matches))

    def _conclusion_input(self, node: Span, entity: bytes, conclusion: _Conclusion) -> WireInput:
        present = bool(prompt_input_locations(entity, conclusion.prompt))
        items = tuple({**item, "attempt_id": node.span_id, "request_payload_id": node.input_payload_id}
                      for item in conclusion.items) if present else ()
        node.record("rag.model.input", items, label="rag_chunks_in_http_request", data={
            "request_payload_id": node.input_payload_id, "matched": len(items),
            "mode": "role_conclusion", "assembled_prompt_observed": present,
        })
        return WireInput(conclusion.role_stage_id, node.span_id, items)

    def prepare_wire(
        self, node: Span, entity: bytes, stage_id: str | None, wire: WireActions | None = None,
    ) -> WireInput | None:
        """核对最终序列化请求，记录片段顺序及已交付但未出现在请求里的片段。"""
        with self._lock:
            related = {key: value for key, (value, stage) in self._bound.items() if stage == stage_id}
            conclusion = self._conclusions.get(stage_id) if stage_id else None
        if conclusion is not None:
            return self._conclusion_input(node, entity, conclusion)
        if not related:
            return None
        seen: set[tuple[str, int]] = set()
        items: list[dict[str, Any]] = []
        wire = wire if wire is not None else read_wire_actions(entity)
        for row in wire.records:
            if row.successful is False:
                continue
            call_id = row.call_id
            if delivery := related.get(call_id):
                sources = {item["chunk_id"]: item for item in delivery.snapshots}
                for item in _result_items(row.result):
                    uid = item.get("chunk_id")
                    if type(uid) is not int or (call_id, uid) in seen or uid not in sources:
                        continue
                    saved = sources[uid]
                    if item.get("text") != saved["text"] or item.get("source") != saved["source"]:
                        continue
                    seen.add((call_id, uid))
                    items.append({**saved, "action_call_id": call_id, "payload_id": delivery.payload_id,
                                  "accepted_payload_id": delivery.accepted_payload_id, "location": row.location,
                                  "attempt_id": node.span_id, "request_payload_id": node.input_payload_id})
        missing = [{"action_call_id": call_id, "chunk_id": item["chunk_id"],
                    "reason": "not_observed_on_wire" if wire.inspectable else "uninspectable_model_input"}
                   for call_id, delivery in related.items() for item in delivery.snapshots
                   if (call_id, item["chunk_id"]) not in seen]
        node.record("rag.model.input", items, label="rag_chunks_in_http_request",
                    data={"request_payload_id": node.input_payload_id, "missing": missing, "matched": len(items)})
        return WireInput(stage_id, node.span_id, tuple(items))

    def confirm_request(self, node: Span, value: WireInput, status: int) -> None:
        """区分请求构建和供应商实际响应。只有已接受的请求参与答复映射。"""
        node.record("rag.model.delivery", data={"request_payload_id": node.input_payload_id,
                                               "http_status": status, "matched": len(value.items)}, settle=True)
        if 200 <= status < 300:
            with self._lock:
                self._model_inputs.append(value)

    def response_text(self, node: Span, text: str, raw_payload_id: str | None) -> None:
        """将实际供应商正文的指纹连到这次请求，不按最近一次调用猜测来源。"""
        if not text.strip() or raw_payload_id is None:
            return
        digest = sha256(text.strip().encode("utf-8")).hexdigest()
        node.record("rag.model.response_text", data={"source_payload_id": raw_payload_id,
                                                      "text_sha256": digest}, settle=True)
        with self._lock:
            self._response_texts[node.span_id] = digest

    def citations(self, text: str, stage_id: str | None = None) -> list[dict[str, Any]] | None:
        """识别答复声明的链接和片段编号，返回映射状态而非判断语义支持。"""
        digest = sha256(text.strip().encode("utf-8")).hexdigest()
        with self._lock:
            if not self._deliveries:
                return None
            replies = [view for view in self._model_inputs
                       if view.stage_id == stage_id and self._response_texts.get(view.attempt_id) == digest]
            exact_response = len(replies) == 1
            inputs = replies[0].items if exact_response else ()
            verified = {key: value.copy() for key, value in self._verified.items()} if stage_id is None else {}
        declared: list[tuple[str, str | int]] = [
            ("url", match.group().rstrip(".,;")) for match in _URL.finditer(text)
        ]
        declared.extend(("chunk_id", int(match[1])) for match in _CHUNK_ID.finditer(text))
        result = []
        for kind, value in dict.fromkeys(declared):
            matches = [item for item in inputs
                       if (item["chunk_id"] if kind == "chunk_id" else item["source"].get("url")) == value]
            matches = matches or verified.get((kind, value), [])
            versions = {(item["chunk_id"], item["text_sha256"], item.get("doc_id")) for item in matches}
            status = "matched_chunk" if len(versions) == 1 else ("multiple_chunks" if versions else "unmapped")
            if stage_id is not None and not exact_response:
                status = "response_source_unverified"
            elif stage_id is not None and matches:
                with self._lock:
                    self._verified.setdefault((kind, value), []).extend(matches)
            result.append({
                "kind": kind, "reference": value, "status": status, "sources": [
                    {key: item.get(key) for key in ("chunk_id", "doc_id", "source_snapshot", "payload_id",
                                                    "accepted_payload_id", "attempt_id", "request_payload_id")}
                    for item in matches
                ],
            })
        return result
