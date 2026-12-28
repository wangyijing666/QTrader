"""用 Agently 交付及实际 HTTP 装配中的动作调用 ID 核对工具结果。"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
from importlib.metadata import version
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager
    from agently.types.data import ActionArtifact, ActionResult

_SDK_VERSION = version("agently")
_PREVIEW_COLLECTION_LIMIT = 40


@dataclass(frozen=True, slots=True)
class ToolPreview:
    """框架生成初次工具预览时的实测变化及仅供内存匹配的摘要。"""

    fingerprint: str
    facts: dict[str, Any]


@dataclass(frozen=True, slots=True)
class FrameworkToolDelivery:
    """同一框架调用已提交的正文链接及其预览匹配标识。"""

    links: dict[str, Any]
    preview_fingerprint: str | None


@dataclass(frozen=True, slots=True)
class WireAction:
    """实际请求中一个框架工具结果的位置和值。"""

    call_id: str
    result: Any
    location: str
    has_result: bool
    successful: bool | None


@dataclass(frozen=True, slots=True)
class WireActions:
    """实际消息里的工具记录及可识别范围。"""

    records: tuple[WireAction, ...]
    inspectable: bool


@dataclass(frozen=True, slots=True)
class CollectedToolText:
    """已由角色消费、可投递给收尾模型的工具正文。"""

    name: str
    text: str
    action_call_id: str | None
    payload_id: str | None


@dataclass(frozen=True, slots=True)
class ToolConclusion:
    """已提交的收尾输入和逐条字符预算。"""

    prompt: str
    context_payload_id: str | None
    budget_payload_id: str | None


def _preview_fingerprint(value: Any) -> str:
    """比较实际预览版本，摘要只在同一次执行的进程内使用。"""
    encoded = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def _preview_changes(
    original: Any, preview: Any, path: tuple[str | int, ...] = (),
) -> Iterator[dict[str, Any]]:
    """对照框架实际产生的预览，保存可逐段脱敏的字段路径和半开区间。"""
    if isinstance(original, dict) and isinstance(preview, dict):
        omitted = []
        for key, value in original.items():
            field = str(key)
            if field not in preview:
                omitted.append(field)
                continue
            yield from _preview_changes(value, preview[field], (*path, field))
        if omitted:
            yield {"path": path, "omitted_keys": omitted}
        return
    if isinstance(original, (list, tuple)) and isinstance(preview, list):
        retained = len(preview)
        # Agently 4.1.4.11 保留数组前缀，并为剩余条目追加单独的占位字符串。
        limit = _PREVIEW_COLLECTION_LIMIT
        if (retained == limit + 1 and len(original) > limit
                and preview[-1] == f"... {len(original) - limit} more items"):
            retained -= 1
        for index in range(min(len(original), retained)):
            yield from _preview_changes(original[index], preview[index], (*path, index))
        if len(original) > retained:
            yield {"path": path, "omitted_item_range": [retained, len(original)]}
        return
    if type(original) is type(preview) and original == preview:
        return
    if isinstance(original, str) and isinstance(preview, str):
        prefix, marker, suffix = preview.rpartition("... [truncated ")
        cut = len(prefix)
        if marker and cut < len(original) and suffix == f"{len(original) - cut} chars]" and original.startswith(prefix):
            yield {"path": path, "omitted_char_range": [cut, len(original)]}
            return
    yield {"path": path, "value_replaced": True}


def install_tool_preview_observer() -> None:
    """在固定版本的实际预览生成边界记录差异并原样交回框架结果。"""
    if _SDK_VERSION != "4.1.4.11":
        return
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager
    from client.infra.execution_evidence import current_run

    original = ActionArtifactManager._build_execution_digest

    @wraps(original)
    def observed(
        manager: ActionArtifactManager, record: ActionResult, *,
        artifact_refs: list[ActionArtifact], redaction_report: list[str],
    ) -> dict[str, Any]:
        """比较本次框架预览与规范化结果的实际差异。"""
        digest = original(manager, record, artifact_refs=artifact_refs, redaction_report=redaction_report)
        run = current_run()
        call_id = digest.get("action_call_id")
        if run is not None and isinstance(call_id, str) and call_id:
            source = record.get("data", record.get("result"))
            preview = digest["result_preview"]
            meta = digest["result_preview_meta"]
            run.remember_tool_preview(call_id, ToolPreview(_preview_fingerprint(preview), {
                "source": "agently.ActionArtifactManager._build_execution_digest",
                "original_utf8_json_bytes": meta["original_size"], "preview_utf8_json_bytes": meta["preview_size"],
                "changes": list(_preview_changes(source, preview)),
            }))
        return digest

    ActionArtifactManager._build_execution_digest = observed  # type: ignore[method-assign,assignment]


def prompt_input_locations(entity: bytes, prompt: str) -> list[str] | None:
    """查找实际 HTTP 请求中完整的收尾输入。"""
    try:
        decoded = json.loads(entity)
    except (ValueError, RecursionError):
        return None
    messages = decoded.get("messages") if isinstance(decoded, dict) else None
    if not isinstance(messages, list):
        return None
    locations = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and (content == prompt or f"\n[INPUT]:\n{prompt}\n" in content):
            locations.append(f"messages[{index}].content")
    return locations


def conclusion_input_facts(entity: bytes, conclusion: ToolConclusion) -> dict[str, Any]:
    """用实际序列化位置关联收尾的逐条删减记录。"""
    locations = prompt_input_locations(entity, conclusion.prompt)
    return {
        "context_payload_id": conclusion.context_payload_id, "tool_budget_payload_id": conclusion.budget_payload_id,
        "locations": locations or [], "matched": bool(locations), "inspection_complete": locations is not None,
    }


def read_wire_actions(entity: bytes) -> WireActions:
    """检查原生工具消息和当前 Agently 请求的实际 INFO 轮次状态。"""
    try:
        decoded = json.loads(entity)
    except (ValueError, RecursionError):
        return WireActions((), False)
    messages = decoded.get("messages") if isinstance(decoded, dict) else None
    if not isinstance(messages, list):
        return WireActions((), False)
    records = []
    inspectable = True
    for position, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        location = f"messages[{position}]"
        if message.get("role") == "tool" and isinstance(call_id := message.get("tool_call_id"), str):
            value = content
            if isinstance(content, str):
                try:
                    value = json.loads(content)
                except (ValueError, RecursionError):
                    pass
            records.append(WireAction(call_id, value, f"{location}.content", "content" in message, None))
            continue
        if message.get("role") != "user" or not isinstance(content, str) or "\n[INFO]:" not in content:
            continue
        # INFO 段以外的用户问题、历史和自由文本不参与身份关联。
        info = content.partition("\n[INFO]:")[2].partition("\n[INSTRUCT]:")[0].partition("\n[INPUT]:")[0]
        for line in info.splitlines():
            if not line.startswith("- {'action_runtime': "):
                continue
            if len(line) > 2_097_152:
                inspectable = False
                continue
            try:
                value = ast.literal_eval(line[2:])
            except (ValueError, SyntaxError, RecursionError):
                inspectable = False
                continue
            runtime = value.get("action_runtime") if isinstance(value, dict) else None
            state = runtime.get("round_state") if isinstance(runtime, dict) else None
            if not isinstance(state, dict):
                inspectable = False
                continue
            for field in ("done_plans", "prior_action_results", "last_round_result"):
                batch = state.get(field)
                if not isinstance(batch, list):
                    continue
                for index, row in enumerate(batch):
                    if isinstance(row, dict) and isinstance(call_id := row.get("action_call_id"), str):
                        path = f"{location}.content[INFO].action_runtime.round_state.{field}[{index}]"
                        records.append(WireAction(call_id, row.get("result"), path, "result" in row,
                                                  row.get("success") is True))
    return WireActions(tuple(records), inspectable)


def action_budgets() -> dict[str, Any]:
    """记录框架生效的字节门槛及本项目字符预览下限。"""
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager

    cls = ActionArtifactManager
    byte_limits = {
        "action_carrier": cls._ACTION_CARRIER_MAX_BYTES,
        "model_record": cls._MODEL_VISIBLE_RECORD_MAX_BYTES,
        "model_preview": cls._MODEL_VISIBLE_RESULT_PREVIEW_MAX_BYTES,
        "model_instruction": cls._MODEL_VISIBLE_INSTRUCTION_MAX_BYTES,
        "model_recall": cls._MODEL_VISIBLE_RECALL_VALUE_MAX_BYTES,
    }
    limits: dict[str, Any] = {
        "source": "agently.ActionArtifactManager", "framework_version": _SDK_VERSION,
        "utf8_json_bytes": byte_limits,
    }
    if _SDK_VERSION == "4.1.4.11":
        byte_limits.update(inline_result=8000, runtime_record=12000, runtime_preview=2400)
        limits["preview_collection_limits"] = {
            "keys_per_object": _PREVIEW_COLLECTION_LIMIT, "items_per_list": _PREVIEW_COLLECTION_LIMIT,
            "source": "agently.ActionArtifactManager._compact_value",
        }
    if getattr(cls, "_qtrader_compact_depth_patched", False):
        from client.app.agent import COMPACT_TEXT_MIN_LIMIT

        limits["compact_text_floor"] = {
            "value": COMPACT_TEXT_MIN_LIMIT, "unit": "characters", "source": "client.app.agent._patch_compact_depth",
        }
    return limits


def action_result_facts(call_id: str, result: Any, has_result: bool) -> dict[str, Any]:
    """保存实际结果大小和该版本中可见的框架裁剪标记。"""
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager

    if not has_result:
        return {"result_present": False}
    measured = ActionArtifactManager._safe_json_size(result)
    facts: dict[str, Any] = {"result_present": True, "result_utf8_json_bytes": measured}
    if not isinstance(result, dict) or result.get("action_call_id") != call_id:
        return facts
    meta = result.get("result_preview_meta")
    if isinstance(meta, dict):
        facts["sdk_preview_meta"] = meta
    if result.get("result_preview") == {"omitted": True}:
        facts["preview_omitted"] = True
    if isinstance(refs := result.get("artifact_refs"), list):
        facts["artifacts_without_preview"] = [
            ref["artifact_id"] for ref in refs
            if isinstance(ref, dict) and ref.get("preview_omitted") is True and "artifact_id" in ref
        ]
    return facts


def wire_action_facts(wire: WireActions, deliveries: dict[str, FrameworkToolDelivery]) -> dict[str, Any]:
    """将每个实际请求位置绑定到其已提交的框架和原始结果。"""
    observed = []
    for row in wire.records:
        if delivery := deliveries.get(row.call_id):
            facts = action_result_facts(row.call_id, row.result, row.has_result)
            if (delivery.preview_fingerprint is not None and not facts.get("preview_omitted")
                    and isinstance(row.result, dict) and row.result.get("action_call_id") == row.call_id
                    and "result_preview" in row.result):
                facts["matches_initial_preview"] = (
                    _preview_fingerprint(row.result["result_preview"]) == delivery.preview_fingerprint
                )
            observed.append({**delivery.links, "location": row.location, "framework_success": row.successful, **facts})
    ids = {item["action_call_id"] for item in observed}
    return {
        "observed": observed, "inspection_complete": wire.inspectable,
        "unmatched": [{**value.links,
                       "reason": "not_observed_on_wire" if wire.inspectable else "uninspectable_model_input"}
                      for key, value in deliveries.items() if key not in ids],
    }
