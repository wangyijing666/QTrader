"""Supervisor 调度 —— 对话执行的**唯一轨道**

Web 普通对话按 106-SPEC 识别独立子任务，由 RUN_TASKS 逐项执行。
显式指定角色的内部调用沿用 97-SPEC 的角色编排与汇总流程。

编排语义：

    start ──RUN_NEXT──▶ run_role ──RUN_NEXT──▶ run_role ──ALL_DONE──▶ summarize
                                        （至多 MAX_ROLE_STEPS 个角色）

围栏（spec 97 §2.4）：

- 子 agent 数量上限 `MAX_ROLE_STEPS`
- 单角色执行超时 `ROLE_TIMEOUT_SECONDS`
- 资金敏感请求标记 `requires_confirmation`，**不因此自动执行资金操作**
  （下单仍须走既有的人工确认门）

汇总策略：只调度到一个角色时直接采用其输出（省一次模型调用）；
调度到多个角色时才由 supervisor agent 做一次汇总。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Callable, Optional

from client.services.chat_attachment import bind_model_images
from client.app.chat_evidence import session_history_source
from client.infra import execution_evidence as observe
from client.infra.agently_tool_evidence import CollectedToolText, ToolConclusion
from client.prompts.loader import score_skills
from client.tools.turn_calls import TurnCalls, bind_similar_history_scope, current_turn_calls

from client.app.role_agents import (
    ROLE_SKILLS,
    build_role_agent,
    configure_agent_model,
    get_role_agent,
)

logger = logging.getLogger(__name__)

#: 单次请求最多调度的子 agent 数（spec 97 §2.4 围栏）
MAX_ROLE_STEPS = 3

#: 单个子 agent 执行超时（秒）
#:
#: 120s 实测不够：数据角色回答「大盘+个股走势」这类复合问题时，会连续调 8~10 个
#: 工具（行情/概览/K线/财务/研报/情绪…），每轮 LLM 约 10s，累加即触顶。
#: 超时后该角色产出 0 字，用户只看到其余角色的残缺视角（实测：charles 超时后
#: 只剩 ethan 的「我没有行情工具」）。宁可多等，也不要给出误导性的半成品。
ROLE_TIMEOUT_SECONDS = 180.0

#: 汇总调用超时（秒）
SUMMARY_TIMEOUT_SECONDS = 120.0

#: 主 agent「直答」超时（秒）：直答与业务读工具共同受限。
#: 与 SUMMARY_TIMEOUT_SECONDS 分开，是因为「汇总」宁慢勿残（见上方 role 的取舍）。
DIRECT_ANSWER_TIMEOUT_SECONDS = 60.0

#: 单次执行的工具调用硬上限（计数口径：**不同工具名**的完成数）。
#:
#: 模型在搜不到结果时会反复**换关键词**重试，去重挡不住；仅靠 `max_rounds`(20)
#: 与超时围栏，用户仍要白等数十秒。达上限即中止本次执行并进入收尾轮。
#: 与 prompt 层的止损约束（`system_prompt.yaml` 规则 6）互补：软约束让它少试，
#: 硬上限保证最坏情况有界。
#:
#: 口径按工具名去重而不是按事件数：一次执行里同一个工具重试多次只算一个，
#: 否则「5 个工具 + 几次重试」就会误伤正常执行（2026-10-20 实测 charles 因此
#: 只查了 5 个工具就被判超限，已拿到的数据全部丢弃）。
TOOL_CALL_HARD_LIMIT = 10

#: 同一个工具连续失败多少次后熔断（中止本角色并进入收尾轮）
TOOL_FAILURE_LIMIT = 3

#: supervisor 调度轮数上限：初次 1 轮 + 材料不充分时再分配 1 轮
MAX_SUPERVISOR_ROUNDS = 2

#: 置信度归一基准：约 3 个关键词命中即视为满分
_SCORE_FULL = 9

#: 资金敏感关键词 —— 命中即标记需人工确认（不改变执行路径，只打标）
CONFIRM_KEYWORDS: tuple[str, ...] = (
    "下单", "买入", "卖出", "撤单", "清仓", "加仓", "减仓", "委托",
)

#: 汇总/直答用系统提示词（同一 agent 覆盖两种模式）
SUPERVISOR_SYSTEM_PROMPT = """你是 QTrader 的量化助手，直接面向用户回答问题。

- 若内部提供了若干份分析结论，把它们整合成**一段自然的、面向用户的回答**：
  保留关键结论与数字，不编造任何新数据；结论若有冲突，直接陈述事实差异即可。
- **绝不暴露内部结构**。回答中不得出现"角色""分析师""策略师""数据官""风控官"
  "两方""多方""多个来源""汇总""调度""其中一个"这类字样。用户看到的是**一个助手**
  在回答，不需要知道内部如何分工。就像你自己独立完成了全部分析。
- 若没有提供任何分析结论（用户直接提问），需要数据时自行调用工具获取；
  若**已经提供了分析材料**，只整合这些材料，不要调用任何工具。
- 需要搜索公开网页时，提示在普通聊天单独输入「联网搜索：关键词」。不要宣称已经搜索。
"""


# ── 路由 ──


@dataclass(frozen=True)
class RouteDecision:
    """一次角色分派决策（spec 97 §2.2 调度契约）"""

    route: str                      # 角色名，或 "direct"（主 agent 直接回答）
    reason: str
    confidence: float               # 0.0–1.0
    requires_confirmation: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "reason": self.reason,
            "confidence": self.confidence,
            "requires_confirmation": self.requires_confirmation,
        }


def needs_confirmation(message: str) -> bool:
    """消息是否涉及资金敏感操作（命中即需人工确认）"""
    text = str(message or "").lower()
    return any(kw in text for kw in CONFIRM_KEYWORDS)


def classify_route(message: str, *, max_roles: int = MAX_ROLE_STEPS) -> list[RouteDecision]:
    """确定性路由：返回按得分降序的分派计划

    无角色关键词命中时返回单条 `direct` 决策（主 agent 直接回答，不派子 agent）。

    Args:
        max_roles: 最多返回的角色数（围栏，至少 1）
    """
    limit = max(1, int(max_roles))
    confirm = needs_confirmation(message)

    scored = score_skills(message, names=list(ROLE_SKILLS))
    if not scored:
        return [
            RouteDecision(
                route="direct",
                reason="无角色关键词命中，由主 agent 直接回答",
                confidence=0.0,
                requires_confirmation=confirm,
            )
        ]

    decisions: list[RouteDecision] = []
    for score, name in scored[:limit]:
        decisions.append(
            RouteDecision(
                route=name,
                reason=f"命中 {name} 的关键词（得分 {score}）",
                confidence=round(min(1.0, score / _SCORE_FULL), 2),
                requires_confirmation=confirm,
            )
        )
    return decisions


# ── 汇总 ──


def _load_supervisor_agent() -> Optional[Any]:
    """构造主调度 agent

    装载主 Agent 允许的工具：`direct` 路由下可查询业务数据，
    汇总场景则由 system prompt 引导只做文本整合。
    """
    try:
        from client.app.role_agents import _ensure_framework_patches, _load_model_config
        from client.tools import manager, model_can_call

        cfg = _load_model_config()
        if cfg is None:
            return None
        _ensure_framework_patches()

        import agently

        agent = agently.Agent()
        configure_agent_model(agent, cfg)
        agent.set_agent_prompt("system", SUPERVISOR_SYSTEM_PROMPT)

        entries: list[dict] = []
        registered: set[str] = set()
        for fn in manager.get_action_funcs():
            if not model_can_call(fn.__name__):
                continue
            try:
                agent.action_func(manager.get_turn_action_func(fn.__name__))
                registered.add(fn.__name__)
            except Exception as e:  # noqa: BLE001 — 单个工具注册失败不拖垮主 agent
                logger.warning("[supervisor] 注册工具 %s 失败: %s", getattr(fn, "__name__", fn), e)
        for info in manager.get_all_infos():
            if info["name"] not in registered:
                continue
            entries.append({"name": info["name"], "desc": info["desc"], "kwargs": info["args"]})
        if entries:
            agent.set_agent_prompt("tools", entries)

        agent.settings.set("action.protocol", "native_tool_calls")
        agent.set_action_loop(enabled=False)
        return agent
    except Exception as e:  # noqa: BLE001 — 汇总不可用时应降级为拼接，而非崩溃
        logger.warning("[supervisor] 构造汇总 agent 失败: %s", e)
        return None


async def _answer_directly(agent: Any, message: str,
                           *, history: Optional[list[dict[str, Any]]] = None,
                           context: str = "",
                           on_event: Optional[Callable[[dict[str, Any]], None]] = None) -> str:
    """`direct` 路由：主 agent 直接回答（spec 97 §2.2）

    复用 `_run_role_once` 的事件流消费：直答同样会调用业务读工具，
    其调用必须落 SSE 面板，并同受工具调用硬上限保护。区别仅在超时口径。
    """
    return await _run_role_once(
        agent, message, role="", on_event=on_event,
        history=history, context=context,
        timeout=DIRECT_ANSWER_TIMEOUT_SECONDS,
    )


async def _summarize_with_agent(agent: Any, message: str, results: list[dict],
                                *,
                                history: Optional[list[dict[str, Any]]] = None,
                                on_event: Optional[Callable[[dict[str, Any]], None]] = None,
                                instruction: str = "") -> str:
    """让主 agent 把多份角色产出整合成一段面向用户的回答

    刻意**不标注来源角色**：带角色名的标签（如「【数据官】的结论」）会让模型
    在回答里复述内部结构（实测出现过"行情（两方数据一致）"这种表述）。
    这里只把结论正文并列交给模型，让它当作自己的分析结果来整合。

    正文**流式**产出：消费 instant 流，遇 `model.delta` 即经 `on_event` 投出
    `summary_delta`，调用方据此逐块下发 SSE。若框架不逐 token 发 delta
    （见 chat_api 中关于 AgentlyStage 的说明），则退化为 `result` 帧整段返回，
    行为不劣于批式。
    """
    blocks: list[str] = []
    sources: list[dict[str, Any]] = []
    for item in results:
        text = (item.get("text") or "").strip()
        if not text:
            continue
        if source := item.get("delivery_source"):
            sources.append({"role": item["role"], "block_index": len(blocks), **source})
        blocks.append(text)
    payload = (
        f"用户的问题：{message}\n\n"
        f"以下是可用的分析材料（请整合为一段回答，不要逐条罗列）：\n\n"
        + "\n\n".join(blocks)
    )
    if instruction:
        # 复盘等场景的硬约束（如「不得改动任何数字」）：置于材料之前，重申一次
        payload = f"{instruction}\n\n{payload}"

    with observe.span("model_stage", "supervisor_summary", inputs={"input": payload, "history": history or []},
                      label="summary_context", data={
                          "blocks": len(blocks), "history_source": session_history_source(history),
                          "role_output_sources": sources,
                      }) as stage:
        execution = agent.create_execution()
        execution.request.settings.set("action.loop.enabled", False)
        if history:
            execution.set_execution_prompt("chat_history", history)
        execution.input(payload)
        bind_model_images(execution.request)

        final_text = ""

        async def _consume() -> None:
            nonlocal final_text
            async for item in execution.get_async_generator(type="instant"):
                data = item[1] if isinstance(item, tuple) and len(item) == 2 else item
                path = getattr(data, "path", "") or ""
                value = getattr(data, "value", None)
                if stage is not None:
                    stage.run.ensure_open()
                if path == "model.delta" and isinstance(value, str) and value:
                    final_text += value
                    _emit_progress(on_event, "summary_delta", text=value)
                elif path == "result" and isinstance(value, str) and not final_text:
                    final_text = value

        partial = False
        try:
            await asyncio.wait_for(_consume(), timeout=SUMMARY_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            if not final_text:
                raise
            # 已流出的部分不丢弃，前端应以同一文本收尾。
            partial = True
            logger.warning("[supervisor] 汇总流式超时，返回已产出部分（%d 字）", len(final_text))
        delivered = final_text.strip()
        if stage is not None:
            stage.finish({"framework_text": final_text, "delivered_text": delivered}, label="summary_output",
                         data={"timed_out_after_partial": partial})
        return delivered


def merge_results(message: str, results: list[dict]) -> str:
    """确定性兜底汇总（无模型时使用）：按角色分节拼接，不编造内容"""
    parts = []
    for item in results:
        text = (item.get("text") or "").strip()
        if text:
            parts.append(text)
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return "\n\n".join(parts)


def _roles_to_reassign(results: list[dict], round_no: int, *,
                       max_rounds: int) -> list[str]:
    """哪些角色需要重跑（材料不充分且预算未用尽）

    判定是确定性的，不额外调模型：角色报错/超时，或产出为空（典型是工具熔断
    后没来得及作答）。已经产出内容的角色不重跑，避免重复消耗模型调用。
    """
    if round_no >= max_rounds:
        return []
    return [
        str(item.get("role"))
        for item in results
        if item.get("role")
        and (item.get("error") or not (item.get("text") or "").strip())
    ]


def _merge_role_results(old: list[dict], new: list[dict]) -> list[dict]:
    """把再分配的结果合并回首轮：同角色以新一轮为准"""
    merged: dict[str, dict] = {str(r.get("role")): r for r in old if r.get("role")}
    for item in new:
        role = str(item.get("role") or "")
        if not role:
            continue
        prev = merged.get(role) or {}
        # 新一轮有产出才覆盖；仍失败则保留新一轮的错误信息（首轮可能只是超时）
        if (item.get("text") or "").strip() or not (prev.get("text") or "").strip():
            merged[role] = item
    return list(merged.values())


# ── 编排 ──


def _require_agents(role_agents: Optional[dict[str, Any]]) -> dict[str, Any]:
    """取角色实例表；缺角色时惰性构造（测试可注入替身）"""
    if role_agents is not None:
        return dict(role_agents)
    return {role: get_role_agent(role) for role in ROLE_SKILLS}


def _extract_text(value: Any) -> str:
    """把子 agent 的返回统一成文本"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("text", "data", "content"):
            if isinstance(value.get(key), str):
                return value[key].strip()
    return str(value or "").strip()


def _json_text(value: Any) -> str:
    """把工具返回值序列化成文本；不可序列化时退回 `str()`"""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _clip(text: str, limit: int = 120) -> str:
    """工具结果摘要截断（口径与前端既有 SSE 面板一致）"""
    return text[:limit] + "..." if len(text) > limit else text


def _is_tool_failure(ok: bool, result_text: str) -> bool:
    """工具是否失败：框架标记失败，或返回体里带非空 `error` 键

    第二类是**业务失败**（如 `fin_base_stock_indicator_query` 返回 `{"error": "未找到数据"}`），
    对 Agently 而言仍是 `success=True`。只按框架成败统计会把它当成成功，
    模型于是反复重试同一个坏工具，把轮次耗光。
    """
    if not ok:
        return True
    if not result_text:
        return False
    try:
        data = json.loads(result_text)
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and bool(data.get("error"))



def _tool_summary(record: dict, result_text: str) -> str:
    """从工具结果中提取可读摘要

    结果较大或失败时，Agently 会把 `result` 换成 **artifact digest**
    （含 `action_call_id` / `artifact_refs`），真正的数据与错误藏在
    `result_preview` 里。直接截断整个 JSON 会让前端口径只显示一串 ID
    （2026-10-20 实测：`read_stock_file` 的业务失败「未找到个股目录」被
    埋在 300 字符之后，用户只看到一个红叉）。

    优先顺序：`result_preview.error` → `result_preview.data` →
    `result_preview` 本身 → 原始结果文本。
    """
    result = record.get("result")
    if isinstance(result, dict) and result.get("action_call_id"):
        preview = result.get("result_preview")
        if isinstance(preview, dict):
            err = preview.get("error")
            if err:
                return _clip(f"失败：{err}")
            if preview.get("data") is not None:
                return _clip(_json_text(preview["data"]))
            # 超大结果会被二次包装成 {"preview": "<截断文本>"}，再展开一层
            if isinstance(preview.get("preview"), str):
                return _clip(preview["preview"])
            if preview:
                return _clip(_json_text(preview))
        elif isinstance(preview, str) and preview.strip():
            return _clip(preview)
        err = result.get("error")
        if err:
            return _clip(f"失败：{err}")
    return _clip(result_text)


#: 工具结束帧的 event kind（Agently `TriggerFlowActionFlow` 实测共四种）。
#: 只认 `action_completed` 会让失败 / 需审批 / 被阻止的工具在前端面板上
#: **永远停在「执行中」**——QMT 不可用时大量工具走的正是 `action_failed`。
_ACTION_END_KINDS: tuple[str, ...] = (
    "action_completed", "action_failed", "action_approval_required", "action_blocked",
)


def _parse_stream_item(item: Any) -> Optional[dict[str, Any]]:
    """把 Agently instant 流事件解析成 `{"kind": ...}`

    事件形状按 Agently 4.1.4.9 的 instant 流实测解析：

    - 工具开始：`runtime.progress.actions.<id>.started`
      或 `actions.<id>` + `source=agent_execution` + `value.event_type == action.started`
    - 工具结束：`...action_observation.<kind>`，kind 见 `_ACTION_END_KINDS`
      （record 含 action_name / success / result / kwargs，全部带出）
    - 最终文本：`path == "result"`
    """
    if isinstance(item, tuple) and len(item) == 2:
        _item_type, data = item
    else:
        data = item
    path = getattr(data, "path", "") or ""
    value = getattr(data, "value", None)
    source = getattr(data, "source", "") or ""

    if path.startswith("runtime.progress.actions.") and path.endswith(".started"):
        parts = path.split(".")
        return {"kind": "tool_start", "name": parts[3] if len(parts) > 3 else ""}

    if (
        path.startswith("actions.")
        and source == "agent_execution"
        and isinstance(value, dict)
        and value.get("event_type") == "action.started"
    ):
        return {"kind": "tool_start", "name": (value.get("meta") or {}).get("action_id", "")}

    if (isinstance(value, dict)
            and any(path.endswith(f"action_observation.{k}") for k in _ACTION_END_KINDS)):
        payload_obj = ((value.get("meta") or {}).get("action_observation") or {}).get("payload") or {}
        record = payload_obj.get("record") or {}
        name = record.get("action_name") or payload_obj.get("action_name") or ""
        if name:
            # 工具返回值必须带出：结果摘要与交易计划确认卡都由它派生。只报 tool 名
            # 与成败会让下游拿不到任何内容（确认卡因此不再出现）。
            result = record.get("result")
            detail = result.get("result_preview", result) if isinstance(result, dict) else {}
            if not isinstance(detail, dict):
                detail = {}
            result_text = _json_text(result)
            return {
                "kind": "tool_result",
                "name": name,
                "action_call_id": record.get("action_call_id"),
                "ok": bool(record.get("success", record.get("ok"))) and not bool(detail.get("error")),
                "summary": _tool_summary(record, result_text),
                "result_text": result_text,
                "kwargs": record.get("kwargs") or {},
                **{key: detail[key] for key in ("reason_code", "reused") if detail.get(key)},
            }

    if path == "result":
        return {"kind": "final", "value": value}

    return None


async def _force_conclude(
    agent: Any,
    message: str,
    collected: list[CollectedToolText],
    *,
    cutoff: str,
    role: str = "",
    timeout: float = DIRECT_ANSWER_TIMEOUT_SECONDS,
) -> str:
    """熔断后的收尾作答：禁用工具，要求模型**基于已拿到的数据**直接回答

    为什么需要它：工具撞硬上限或连续失败时中止执行，模型还没走到「生成最终
    回答」那一步，`result` 帧不会出现，产出是 0 字（2026-10-20 实测 charles
    查完 5 个工具后被判超限，指数/板块/日历数据全部丢弃，用户只看到另一个
    角色的「我没有行情接口」）。已采集的数据是有价值的，必须交给模型收尾，
    而不是连同执行一起丢掉。
    """
    research_ready = cutoff == "research_evidence_ready"
    included = [entry for entry in collected if entry.text.strip()]
    tool_text_cap = max((len(entry.text) for entry in included), default=0) if research_ready else 4000
    material = "\n\n".join(f"[{entry.name}] {entry.text[:tool_text_cap]}" for entry in included)
    if not material:
        return ""

    payload = (
        f"用户的问题：{message}\n\n"
        "以下是系统已经查到的数据。请**只基于这些数据**直接回答用户，"
        "不要再调用任何工具；数据覆盖不到的维度如实说明缺口，"
        "不要推断或编造未提供的数据。"
        + ("把支持结论的研报原始链接放在结论旁，并写明来源所载的报告标题、机构与发布日期。"
           "逐字引用须采用同一片段的连续原句。来源字段缺失时如实说明。" if research_ready else "")
        + f"\n\n{material}"
    )

    parent = observe.current_span()
    with observe.span("model_stage", "role_conclusion", inputs={"input": payload, "role": role},
                      label="conclusion_context", data={"tool_text_cap_chars": tool_text_cap, "trigger": cutoff}) as stage:
        if stage is not None and parent is not None:
            stage.run.rag.stage_conclusion(stage.span_id, parent.span_id, payload, included, tool_text_cap)
            budget_payload_id = stage.record("context.conclusion.tools", [
                {"tool": entry.name, "action_call_id": entry.action_call_id, "source_payload_id": entry.payload_id,
                 "input_chars": len(entry.text), "delivered_chars": min(len(entry.text), tool_text_cap),
                 "omitted_char_range": [tool_text_cap, len(entry.text)] if len(entry.text) > tool_text_cap else None}
                for entry in included
            ], label="收尾工具材料的字符预算", data={
                "limit": tool_text_cap, "unit": "characters", "source": "client.app.supervisor._force_conclude",
            })
            stage.tool_conclusion = ToolConclusion(payload, stage.input_payload_id, budget_payload_id)
        text = await _conclusion_text(agent, payload, role, timeout, without_tools=research_ready)
        delivered = _extract_text(text)
        if stage is not None:
            stage.finish({"framework_text": text, "delivered_text": delivered}, label="conclusion_output")
        return delivered


async def _conclusion_text(
    agent: Any, payload: str, role: str, timeout: float, *, without_tools: bool = False,
) -> str:
    """在既有超时边界内消费禁用工具的结论请求。"""
    text = ""
    try:
        async with asyncio.timeout(timeout):
            if without_tools:
                request = agent.create_request(
                    name="qtrader-research-conclusion", inherit_agent_prompt=False, inherit_extension_handlers=False,
                )
                request.set_settings("action.loop.enabled", False)
                request.instruct("用中文回答，结论和来源以给定的研报片段为准。").input(payload)
                bind_model_images(request)
                return await request.get_result().async_get_text()
            execution = agent.create_execution()
            execution.request.settings.set("action.loop.enabled", False)
            execution.input(payload)
            bind_model_images(execution.request)
            # 只走 `async_get_text`：收尾轮已禁用工具，不需要事件流；
            # 而同一个 execution 先遍历事件流再取文本会拿到空串
            # （2026-10-20 实测：熔断后的角色产出 0 字，正是这个双重消费导致）
            text = await execution.async_get_text()
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 通用收尾仍保留主流程的失败信息
        if without_tools:
            raise
        logger.warning("[supervisor] %s 收尾作答失败: %s", role or "主 agent", e)
    return text


async def _run_role_once(
    agent: Any,
    message: str,
    *,
    role: str = "",
    on_event: Optional[Callable[[dict[str, Any]], None]] = None,
    history: Optional[list[dict[str, Any]]] = None,
    context: str = "",
    timeout: Optional[float] = None,
    delivery_source: dict[str, str] | None = None,
    required_tool: str | None = None,
) -> str:
    """保存实际进入角色的上下文和框架最终交付。"""
    from client.app.chat_budget import ENV_ROUNDS, tool_rounds_budget

    max_rounds, source = tool_rounds_budget()
    if required_tool:
        # 正文核验已确定数据来源，检索后直接进入作答。
        max_rounds, source = min(max_rounds, 1), "required_tool"
    with bind_similar_history_scope(message), observe.span("model_stage", role or "supervisor_direct", inputs={
        "input": message, "history": history or [], "context": context,
    }, label="role_context", data={
        "history_source": session_history_source(history),
        **({"required_tool": required_tool} if required_tool else {}),
        "tool_rounds_budget": {
            "limit": max_rounds, "unit": "rounds", "source": source,
            "setting": (required_tool if source == "required_tool" else
                        ENV_ROUNDS if source == "env" else "client.app.chat_budget.DEFAULT_MAX_TOOL_ROUNDS"),
        },
    }) as stage:
        text = await _consume_role(agent, message, role=role, on_event=on_event,
                                   history=history, context=context, timeout=timeout, max_rounds=max_rounds,
                                   required_tool=required_tool)
        if stage is not None:
            declared = stage.run.rag.citations(text, stage.span_id)
            verified = not required_tool or (bool(declared) and all(
                item["status"] in {"matched_chunk", "multiple_chunks"} for item in declared or []
            ))
            answer = stage.finish(
                text, label="role_delivered_text" if verified else "role_rejected_text",
                status="succeeded" if verified else "failed",
                error_code=None if verified else "unverified_research_source",
            )
            if verified and delivery_source is not None and answer is not None:
                delivery_source.update(source_span_id=stage.span_id, source_payload_id=answer)
            if declared is not None:
                stage.record("rag.answer.role_citations", declared, label="role_declared_research_citations",
                             data={"answer_payload_id": answer, "role": role})
            if not verified:
                from client.services.chat_subtasks import ResearchEvidenceUnavailable

                stage.record("rag.answer.rejected", data={"reason": "unverified_research_source"})
                raise ResearchEvidenceUnavailable("本次研报检索未形成有可核对出处的结论。")
        return text


async def _consume_role(
    agent: Any,
    message: str,
    *,
    max_rounds: int,
    role: str = "",
    on_event: Optional[Callable[[dict[str, Any]], None]] = None,
    history: Optional[list[dict[str, Any]]] = None,
    context: str = "",
    timeout: Optional[float] = None,
    required_tool: str | None = None,
) -> str:
    """调用一次角色 agent 并取回文本（含超时围栏 + 工具调用透出）

    两条硬性要求：

    1. **只在本次请求启用 action loop**。角色被其他会话共用，工具轮次属于执行请求。
    2. **必须消费 instant 事件流**，不能只用 `async_get_text()`。否则子 agent 内部
       调了哪些工具、成功与否全部不可见，前端只看到一个角色卡片——违反
       Agent开发规范 §一.6「工具调用过程必须落 SSE 面板，可追溯」。
    """
    limit_seconds = ROLE_TIMEOUT_SECONDS if timeout is None else timeout
    execution = None
    final_text = ""
    started = time.monotonic()
    tool_log: list[str] = []
    hard_limited = False
    cut_off = ""
    collected: list[CollectedToolText] = []
    try:
        execution = agent.create_execution()
        execution.request.settings.set("action.loop.enabled", True)
        execution.request.settings.set("action.loop.max_rounds", max_rounds)
        if history:
            # 多轮上下文：只给 user/assistant 文本，工具消息由框架自管
            execution.set_execution_prompt("chat_history", history)
        if context:
            # 运行时上下文（操作者身份、账户持仓、提及股票行情等）
            execution.info(context)
        execution.input(message)
        bind_model_images(execution.request)

        seen_tools: set[str] = set()
        tool_started: dict[str, float] = {}
        completed_tools: set[str] = set()  # 按工具名去重：重试不再叠加额度
        tool_failures: dict[str, int] = {}
        async with asyncio.timeout(limit_seconds):
            async for item in execution.get_async_generator(type="instant"):
                parsed = _parse_stream_item(item)
                if not parsed:
                    continue
                kind = parsed["kind"]
                if kind == "tool_start":
                    name = parsed.get("name") or ""
                    if not name:
                        continue
                    # 硬上限：按**不同工具**计数，已调过的工具重试不占新额度
                    if name not in completed_tools and len(completed_tools) >= TOOL_CALL_HARD_LIMIT:
                        logger.warning(
                            "[supervisor] %s 工具调用达硬上限 %d 个（已产出 %d 字），中止并收尾",
                            role or "主 agent", TOOL_CALL_HARD_LIMIT, len(final_text))
                        hard_limited = True
                        cut_off = "hard_limit"
                        break
                    if name not in seen_tools:
                        seen_tools.add(name)
                        tool_log.append(name)
                        tool_started[name] = time.monotonic()
                        _emit_progress(on_event, "tool_start", role=role, tool=name)
                elif kind == "tool_result":
                    name = parsed.get("name") or ""
                    ok = bool(parsed.get("ok", True))
                    result_text = parsed.get("result_text") or ""
                    action_id = parsed.get("action_call_id")
                    stage = observe.current_span()
                    delivery = stage.run.framework_deliveries(stage.span_id).get(action_id) if stage and action_id else None
                    consumed = observe.record(
                        "tool.framework_consumed", result_text, label="角色实际消费的工具文本",
                        data={"tool": name, "action_call_id": action_id, "ok": ok,
                              "reused": parsed.get("reused") is True,
                              "framework_payload_id": delivery.links["framework_payload_id"] if delivery else None},
                    )
                    completed_tools.add(name)
                    if name != required_tool:
                        collected.append(CollectedToolText(name, result_text, action_id, consumed))
                    elif ok and stage is not None and delivery is not None and action_id:
                        material = stage.run.rag.conclusion_material(stage.span_id, action_id)
                        if material is not None:
                            collected.append(material)
                    started_at = tool_started.pop(name, None)
                    # 结果内容一并透出：下游据此生成 SSE 摘要与交易计划确认卡
                    _emit_progress(
                        on_event, "tool_result", role=role, tool=name,
                        ok=parsed.get("ok"),
                        summary=parsed.get("summary") or "",
                        result_text=result_text,
                        duration_ms=(int((time.monotonic() - started_at) * 1000)
                                     if started_at is not None else None),
                        **{key: parsed[key] for key in ("reason_code", "reused") if parsed.get(key)},
                    )
                    if name == required_tool:
                        cut_off = "research_evidence_ready"
                        break
                    if _is_tool_failure(ok, result_text):
                        tool_failures[name] = tool_failures.get(name, 0) + 1
                        if tool_failures[name] >= TOOL_FAILURE_LIMIT:
                            logger.warning(
                                "[supervisor] %s 工具 %s 失败 %d 次，熔断并收尾",
                                role or "主 agent", name, tool_failures[name])
                            cut_off = "tool_failure"
                            break
                elif kind == "final" and isinstance(parsed.get("value"), str):
                    final_text = parsed["value"]
                    observe.record("model.framework_final", final_text, label="model_final_text")
    except (TimeoutError, asyncio.CancelledError) as e:
        reason = "回合取消" if isinstance(e, asyncio.CancelledError) else "角色执行超时"
        logger.info("[supervisor] %s：%s，已调用工具: %s", role, reason, tool_log or "无")
        # 等待角色的 ActionFlow 结清，再向对话执行器报告终态。
        if execution is not None:
            try:
                await execution.async_cancel(reason=reason, timeout=10)
            except Exception as cleanup_error:
                logger.warning("[supervisor] %s 取消执行失败: %s", role, cleanup_error)
        raise
    finally:
        logger.info(
            "[supervisor] %s 结束（%.1fs，工具: %s，产出 %d 字）",
            role or "主 agent", time.monotonic() - started, tool_log or "无", len(final_text),
        )

    if hard_limited or cut_off:
        # 明确取消，让 ActionFlow 有机会收尾（否则框架记录 action.loop_failed）
        if execution is not None:
            try:
                await asyncio.shield(execution.async_cancel(
                    reason=f"tool cutoff: {cut_off or 'hard_limit'} ({role or 'direct'})",
                    timeout=10))
            except Exception as e:  # noqa: BLE001
                logger.warning("[supervisor] 熔断取消执行失败: %s", e)
    elif not final_text and execution is not None:
        # 事件流未给出 result 时兜底（如某些执行策略不发 result 帧）
        try:
            final_text = await asyncio.wait_for(
                execution.async_get_text(), timeout=limit_seconds,
            )
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[supervisor] 取角色文本失败: %s", e)

    if cut_off and not final_text:
        # 熔断发生在模型「生成最终回答」之前，result 帧永远不会来。
        # 已采集的工具结果交给模型收尾，而不是连同执行一起丢弃。
        remaining = max(0.0, limit_seconds - (time.monotonic() - started))
        timeout = remaining if cut_off == "research_evidence_ready" else DIRECT_ANSWER_TIMEOUT_SECONDS
        final_text = await _force_conclude(agent, message, collected, cutoff=cut_off, role=role, timeout=timeout)

    if not final_text:
        for entry in collected:
            try:
                failed = json.loads(entry.text)
            except (TypeError, ValueError):
                continue
            if isinstance(failed, dict):
                failed = failed.get("result_preview", failed)
            if isinstance(failed, dict) and failed.get("reason_code") in {
                "quote_source_unavailable", "sector_source_unavailable", "tool_budget_exhausted",
            } and isinstance(failed.get("error"), str):
                return failed["error"]

    if required_tool and required_tool not in completed_tools:
        raise ValueError("研报正文核验未完成所需的检索工具调用")
    if role == "charles-data" and completed_tools == {"fin_base_stock_indicator_query"}:
        from client.services.chat_stock_indicators import capital_evidence_reply

        verified = capital_evidence_reply([entry.text for entry in collected])
        if verified:
            return verified
    return _extract_text(final_text)


def _emit_progress(on_event: Optional[Callable[[dict[str, Any]], None]],
                   event_type: str, **data: Any) -> None:
    """向调用方投递进度事件；回调异常不得影响调度本身"""
    if on_event is None:
        return
    try:
        on_event({"type": event_type, "data": data})
    except Exception as e:  # noqa: BLE001 — 展示层故障不该拖垮调度
        logger.warning("[supervisor] 进度回调异常 (%s): %s", event_type, e)


def build_supervisor_flow(
    *,
    role_agents: Optional[dict[str, Any]] = None,
    supervisor_agent: Any = None,
    max_steps: int = MAX_ROLE_STEPS,
    invoke: Optional[Callable[[Any, str], Any]] = None,
    on_event: Optional[Callable[[dict[str, Any]], None]] = None,
    history: Optional[list[dict[str, Any]]] = None,
    force_roles: Optional[list[str]] = None,
    summary_instruction: str = "",
    context: str = "",
    intent_call: Optional[Callable[..., str]] = None,
    session_id: str = "",
    pending_tasks: list[dict[str, Any]] | None = None,
    can_confirm_plan: bool = True,
    clarification_id: str | None = None,
    before_plan_publish: Callable[[], None] | None = None,
    prepare_context: Callable[[str], Awaitable[str]] | None = None,
):
    """构建 supervisor 编排图

    Args:
        role_agents: 角色实例表；None 时用 `get_role_agent` 惰性构造
        supervisor_agent: 汇总用 agent；None 时惰性构造（失败则降级为拼接）
        max_steps: 子 agent 数量上限
        invoke: 覆盖「调用角色 agent」的实现，签名 `(agent, message) -> awaitable[str]`。
            测试注入替身时使用。
        on_event: 进度回调，收到 `{"type", "data"}`；用于把子 agent 执行过程
            透出为前端 SSE（子 agent 调用耗时可达数十秒，无进度则用户只见空转）
        history: 多轮对话历史（`[{"role","content"}]`），注入各角色与汇总的
            `chat_history`。为空则不带上下文。
        force_roles: 跳过关键词路由，强制派给指定角色（盘后复盘这类
            已知该由谁处理、且要求全角色视角的场景使用）。仍写入 decisions。
        summary_instruction: 追加到汇总材料之前的硬约束（如「不得改动任何数字」）
        context: 运行时上下文（操作者身份 / 账户持仓 / 提及股票行情），经
            `execution.info()` 注入各角色与直答；为空则不注入
        prepare_context: 对已授权的独立问题按需检索用户记忆

    Returns:
        TriggerFlow 实例（调用方 `create_execution(auto_close=False)` 后
        `async_start(message)`，并以 `async_close()` 收尾 —— 见 `run_supervisor`）
    """
    from agently import TriggerFlow

    agents = _require_agents(role_agents) if force_roles or not session_id else (role_agents or {})
    turn_calls = TurnCalls()

    async def _start(data) -> None:
        message = data.input if isinstance(data.input, str) else (data.input or {}).get("message", "")
        if session_id and not force_roles:
            await data.async_emit("RUN_TASKS", message)
            return
        if force_roles:
            # 场景已知该由谁处理（如盘后复盘要全角色视角），跳过关键词路由
            decisions = [
                RouteDecision(
                    route=role,
                    reason="按场景强制指定",
                    confidence=1.0,
                    requires_confirmation=needs_confirmation(message),
                )
                for role in force_roles
            ]
            intent = None
        else:
            decisions = classify_route(message, max_roles=max_steps)
            # 关键词能唯一定位时是快路径（不调模型）；模糊、多角色或无力命中
            # 才交给 LLM 复核，失败一律回落到上面的关键词结果
            from client.services.intent_recognizer import recognize_intent

            intent = recognize_intent(message, decisions, call=intent_call)
            if intent["ambiguous"]:
                clarify = {
                    "question": intent["question"],
                    "options": intent["options"],
                    "allow_free_input": True,
                }
                await data.async_set_state("message", message)
                await data.async_set_state("decisions", [])
                await data.async_set_state("clarify", clarify)
                _emit_progress(on_event, "clarify", **clarify)
                # 澄清不是回答：不派角色、不汇总，本轮到此为止
                await data.async_emit("ALL_DONE", None)
                return
            # 模型给的角色数同样受 max_steps 围栏约束（否则会绕过调度上限）
            decisions = [RouteDecision(**d) for d in intent["decisions"]][:max(1, int(max_steps))]

        await data.async_set_state("message", message)
        await data.async_set_state("decisions", [d.as_dict() for d in decisions])
        await data.async_set_state("role_results", [])
        await data.async_set_state("all_results", [])
        await data.async_set_state("round", 0)
        _emit_progress(on_event, "route",
                       decisions=[d.as_dict() for d in decisions])

        runnable = [d for d in decisions if d.route != "direct" and agents.get(d.route)]
        if not runnable:
            # 无可用子 agent（direct 路由，或角色实例构造失败）→ 主 agent 直接回答
            await data.async_set_state("plan", [])
            await data.async_emit("ALL_DONE", None)
            return
        await data.async_set_state("plan", [d.route for d in runnable])
        await data.async_emit("RUN_ROLES", None)

    async def _execute_plan(plan: list[str], message: str) -> list[dict[str, Any]]:
        """并行执行一批角色；返回 `[{role, text, error}]`

        角色之间不传数据（各自独立回答同一问题），因此没有依赖、可以并行。
        实测串行时两个角色叠加到 206s（zoe 84.8s + charles 120s 超时），
        并行后总时长收敛到最慢的那个角色。

        独立成普通函数（而不仅是 flow stage）是为了让「材料不充分 → 再分配」
        能直接复用同一套执行逻辑，不依赖 TriggerFlow 的循环语义。
        """

        async def _one(index: int, role: str) -> dict[str, Any]:
            agent = agents.get(role)
            _emit_progress(on_event, "role_start", role=role, index=index, total=len(plan))
            text = ""
            error = None
            delivery_source: dict[str, str] = {}
            try:
                if invoke is not None:
                    # 测试注入替身：保持 (agent, message) 签名
                    text = _extract_text(await invoke(agent, message))
                else:
                    text = await _run_role_once(agent, message, role=role,
                                                on_event=on_event, history=history,
                                                context=context, delivery_source=delivery_source)
            except observe.EvidenceError:
                raise
            except asyncio.TimeoutError:
                error = f"{role} 执行超时（>{ROLE_TIMEOUT_SECONDS:.0f}s）"
            except Exception as e:  # noqa: BLE001 — 子 agent 失败要如实上报，不静默吞
                error = f"{role} 执行失败: {type(e).__name__}: {e}"
            if error:
                logger.warning("[supervisor] %s", error)
            _emit_progress(on_event, "role_done", role=role, error=error,
                           text_preview=text[:120])
            return {"role": role, "text": text, "error": error, "delivery_source": delivery_source}

        # return_exceptions=False：_one 内部已吞掉异常并转成 error 字段，
        # 一个角色失败不应中断其它角色
        token = current_turn_calls.set(turn_calls)
        try:
            results = await asyncio.gather(*(_one(i, r) for i, r in enumerate(plan)))
        finally:
            current_turn_calls.reset(token)
        return [dict(r) for r in results]

    async def _run_roles(data) -> None:
        """首轮：按 plan 并行执行全部角色"""
        plan = list(data.get_state("plan") or [])
        message = data.get_state("message") or ""
        results = await _execute_plan(plan, message)
        await data.async_set_state("role_results", results)
        await data.async_set_state("all_results", results)
        await data.async_set_state("round", 1)
        await data.async_emit("ALL_DONE", None)

    async def _summarize(data) -> None:
        # 澄清分支：本轮只问不答，不汇总也不直答
        clarify = data.get_state("clarify")
        if clarify:
            await data.async_set_state("final_text", "")
            _emit_progress(on_event, "final", text="")
            return

        message = data.get_state("message") or ""
        results = list(data.get_state("all_results") or data.get_state("role_results") or [])
        decisions = list(data.get_state("decisions") or [])
        round_no = int(data.get_state("round") or 1)

        # 材料不充分（角色失败 / 空产出）→ 再分配一次。只重跑失败的，
        # 已经产出的角色不重复消耗模型调用。
        retry_roles = _roles_to_reassign(results, round_no, max_rounds=MAX_SUPERVISOR_ROUNDS)
        if retry_roles:
            _emit_progress(on_event, "reassign", roles=retry_roles, round=round_no + 1)
            more = await _execute_plan(retry_roles, message)
            results = _merge_role_results(results, more)
            await data.async_set_state("all_results", results)
            await data.async_set_state("round", round_no + 1)

        usable = [r for r in results if (r.get("text") or "").strip()]

        final = ""
        if len(usable) > 1:
            agent = supervisor_agent if supervisor_agent is not None else _load_supervisor_agent()
            if agent is not None:
                try:
                    final = await _summarize_with_agent(
                        agent, message, usable,
                        history=history, on_event=on_event,
                        instruction=summary_instruction,
                    )
                except observe.EvidenceError:
                    raise
                except Exception as e:  # noqa: BLE001 — 汇总失败降级为拼接
                    logger.warning("[supervisor] 汇总失败，降级拼接: %s", e)
            if not final:
                final = merge_results(message, usable)
        elif usable:
            final = usable[0]["text"].strip()

        if not final:
            # 分两种情况，**不可混为一谈**：
            #   a) decisions 全是 direct（无角色关键词命中）→ 主 agent 直接回答（§2.2）
            #   b) 派了角色但全部失败/超时 → 如实告知，**不要**再调一次模型
            #      （用户已经等了一轮，此时再直答等于让他等两倍；实测踩过）
            dispatched = [r for r in results if r.get("role")]
            if not dispatched:
                agent = supervisor_agent if supervisor_agent is not None else _load_supervisor_agent()
                if agent is not None:
                    _emit_progress(on_event, "direct_answer", role="supervisor")
                    try:
                        final = await _answer_directly(agent, message, history=history,
                                                       context=context, on_event=on_event)
                    except observe.EvidenceError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[supervisor] 主 agent 直答失败: %s", e)
            else:
                reasons = "；".join(
                    f"{r.get('error')}" for r in dispatched if r.get("error")
                )
                final = f"抱歉，本次查询未能完成：{reasons}" if reasons else ""
            if not final:
                final = merge_results(message, usable)

        await data.async_set_state("final_text", final)
        _emit_progress(on_event, "final", text=final)

    async def _run_tasks(data: Any) -> None:
        """对话入口以子任务调度，复用角色执行和现有 TriggerFlow。"""
        from client.app.role_agents import get_role_agent
        from client.services.chat_subtasks import run_chat_tasks
        from client.tools.knowledge_tools import report_search_scope, search_research_kb

        async def role_run(
            role: str, question: str, emit: Callable[[dict[str, Any]], None], *, report_stock: str | None = None,
            memory_context: str = "",
        ) -> str:
            role_context = "\n\n".join(filter(None, (context, memory_context)))
            if report_stock is not None:
                tool = search_research_kb.__name__
                try:
                    agent = get_role_agent(role, required_tool=tool)
                    if agent is None:
                        raise ValueError("研报检索角色无法初始化")
                except (KeyError, RuntimeError, ValueError):
                    observe.record("routing.capability", data={
                        "tool": tool, "evidence": "content", "role": role, "available": False,
                    })
                    raise
                observe.record("routing.capability", data={
                    "tool": tool, "evidence": "content", "role": role, "available": True, "stock_code": report_stock,
                })
                scope = f"证券范围为 {report_stock}。" if report_stock else "按问题给定的主题检索。"
                research_context = (
                    f"{role_context}\n只使用已收录的研报片段或摘要。{scope}"
                    "先按改写后的完整问题发起一次研报知识库检索，再根据得到的片段回答。"
                    "检索工具已融合多种检索方式，同一个交付项只发送一个工具调用。"
                    "引用支持结论的片段所附的完整来源链接，保留原有口径与局限。"
                )
                with report_search_scope(report_stock, question):
                    return await _run_role_once(
                        agent, question, role=role, on_event=emit, history=[] if clarification_id else history,
                        context=research_context, required_tool=tool,
                    )
            agent = agents.get(role) if role_agents is not None else get_role_agent(role)
            if agent is None:
                raise RuntimeError("该角色当前不可用")
            if invoke is not None:
                return _extract_text(await invoke(agent, question))
            return await _run_role_once(
                agent, question, role=role, on_event=emit,
                history=[] if clarification_id else history, context=role_context,
            )

        result = await run_chat_tasks(
            data.input, session_id=session_id, history=history or [],
            pending=pending_tasks or [], on_event=on_event or (lambda _event: None),
            role_run=role_run, can_confirm_plan=can_confirm_plan,
            clarification_id=clarification_id, before_plan_publish=before_plan_publish, max_role_tasks=max_steps,
            load_memory=prepare_context,
        )
        await data.async_set_state("task_result", result)

    flow: TriggerFlow = TriggerFlow(name="supervisor-flow")
    flow.to(_start)
    flow.when("RUN_TASKS").to(_run_tasks)
    flow.when("RUN_ROLES").to(_run_roles)
    flow.when("ALL_DONE").to(_summarize)
    return flow


async def run_supervisor(
    message: str,
    *,
    role_agents: Optional[dict[str, Any]] = None,
    supervisor_agent: Any = None,
    max_steps: int = MAX_ROLE_STEPS,
    invoke: Optional[Callable[[Any, str], Any]] = None,
    on_event: Optional[Callable[[dict[str, Any]], None]] = None,
    history: Optional[list[dict[str, Any]]] = None,
    force_roles: Optional[list[str]] = None,
    summary_instruction: str = "",
    context: str = "",
    intent_call: Optional[Callable[..., str]] = None,
    session_id: str = "",
    pending_tasks: list[dict[str, Any]] | None = None,
    can_confirm_plan: bool = True,
    clarification_id: str | None = None,
    before_plan_publish: Callable[[], None] | None = None,
    prepare_context: Callable[[str], Awaitable[str]] | None = None,
) -> dict[str, Any]:
    """执行一次 supervisor 调度

    Args:
        on_event: 进度回调，见 `build_supervisor_flow`
        history: 多轮对话历史，见 `build_supervisor_flow`
        force_roles: 强制指定角色，见 `build_supervisor_flow`
        summary_instruction: 汇总硬约束，见 `build_supervisor_flow`
        context: 运行时上下文，见 `build_supervisor_flow`

    Returns:
        {
          "message": str,
          "decisions": [RouteDecision.as_dict()],
          "results": [{"role","text","error"}],
          "final_text": str,
          "requires_confirmation": bool,
        }
    """
    flow = build_supervisor_flow(
        role_agents=role_agents,
        supervisor_agent=supervisor_agent,
        max_steps=max_steps,
        invoke=invoke,
        on_event=on_event,
        history=history,
        force_roles=force_roles,
        summary_instruction=summary_instruction,
        context=context,
        intent_call=intent_call,
        session_id=session_id,
        pending_tasks=pending_tasks,
        can_confirm_plan=can_confirm_plan,
        clarification_id=clarification_id,
        before_plan_publish=before_plan_publish,
        prepare_context=prepare_context,
    )

    # 生命周期：必须 auto_close=False + 显式 async_close()。
    # auto_close=True（默认）时 async_start 在本次调用中**不会收敛**——
    # 实测所有 chunk 执行完毕仍一直挂到超时（demo/_probe_flow_closure.py）。
    # async_close() 会 drain 掉执行管理的 nowait work 后才返回。
    execution = flow.create_execution(auto_close=False)
    overall_timeout = ROLE_TIMEOUT_SECONDS * max(1, int(max_steps)) + SUMMARY_TIMEOUT_SECONDS + 30
    started = time.monotonic()

    async def _drive() -> None:
        try:
            await execution.async_start(message)
        except asyncio.CancelledError:
            try:
                await execution.async_close(reason="cancelled", pending_interrupts="cancel", timeout=10)
            except Exception:
                logger.exception("对话工作流取消收尾失败")
            raise
        else:
            await execution.async_close()

    from client.infra.tracing import trace_span
    from client.services.resilience import CircuitBreakerOpenError, get_llm_breaker

    breaker = get_llm_breaker()
    if not breaker.allow_request():
        raise CircuitBreakerOpenError("AI 暂时不可用：LLM 熔断器处于 OPEN 状态")

    task_result = None
    try:
        with trace_span("agent.conversation", {
                "message_chars": len(message),
                "max_steps": max_steps}) as conversation_span:
            with trace_span("agent.llm_inference", {
                    "runner": "supervisor",
                    "max_steps": max_steps}) as inference_span:
                try:
                    await asyncio.wait_for(_drive(), timeout=overall_timeout)
                    running_trace = observe.current_run()
                    if running_trace is not None:
                        running_trace.ensure_open()
                    task_result = execution.get_state("task_result")
                    route_failure = (task_result or {}).get("route_failure")
                    success = not (task_result or {}).get("error")
                    if task_result:
                        success = success and not any(item["status"] == "failed" for item in task_result.get("outcomes", []))
                    for span in (inference_span, conversation_span):
                        if span is not None:
                            span.set_attribute("success", success)
                            if route_failure:
                                span.set_attribute("routing_status", route_failure)
                    analysis_timeout = any(item.get("reason_code") == "analysis_timeout"
                                           for item in (task_result or {}).get("outcomes", []))
                    if route_failure in ("timeout", "request_failed") or analysis_timeout:
                        breaker.record_failure()
                    else:
                        # 结构校验拒绝和取数失败有独立业务状态，模型连接仍然可用。
                        breaker.record_success()
                except asyncio.CancelledError:
                    for span in (inference_span, conversation_span):
                        if span is not None:
                            span.set_attribute("outcome", "cancelled")
                    raise
                except Exception:
                    for span in (inference_span, conversation_span):
                        if span is not None:
                            span.set_attribute("success", False)
                    raise
    except (CircuitBreakerOpenError, observe.EvidenceError):
        raise
    except Exception:
        breaker.record_failure()
        raise

    if session_id and not force_roles:
        if task_result is None:
            raise RuntimeError("对话执行未产生结果")
        return task_result

    decisions = execution.get_state("decisions") or []
    results = (execution.get_state("all_results")
               or execution.get_state("role_results") or [])
    final_text = execution.get_state("final_text") or ""
    clarify = execution.get_state("clarify") or None

    # 成本可观测（遗留问题 2-E）：角色数 / 是否发生汇总 / 总耗时。
    # token 成本由 spec 92 的看板从 LLM 层采集，此处只记调度侧事实，
    # 供「定时复盘从 1 次调用变 4+1 次」的实际开销评估。
    usable = [r for r in results if (r.get("text") or "").strip()]
    logger.info(
        "[supervisor] 完成（%.1fs，角色 %d，汇总 %s，产出 %d 字）",
        time.monotonic() - started, len(results),
        "是" if len(usable) > 1 else "否", len(final_text),
    )

    return {
        "message": message,
        "decisions": decisions,
        "results": [{key: value for key, value in result.items() if key != "delivery_source"} for result in results],
        "final_text": final_text,
        "clarify": clarify,
        "requires_confirmation": any(d.get("requires_confirmation") for d in decisions),
    }


def run_direct_fallback(message: str, *,
                        history: Optional[list[dict[str, Any]]] = None,
                        context: str = "") -> str:
    """supervisor 整体失败时的**降级路径**：主 agent 单次直答

    supervisor 崩溃时不让用户直接看到报错，退回最简路径作答。返回空串表示
    降级也不可用，调用方应如实报错。

    **调用方必须打日志**——否则低质量回答会被静默吞掉，掩盖真实故障。
    """
    try:
        agent = _load_supervisor_agent()
        if agent is None:
            logger.warning("[supervisor] 降级不可用：主 agent 构造失败")
            return ""
        return asyncio.run(_answer_directly(agent, message,
                                            history=history, context=context))
    except Exception as e:  # noqa: BLE001 — 降级失败由调用方决定如何报错
        logger.warning("[supervisor] 降级直答失败: %s", e)
        return ""
