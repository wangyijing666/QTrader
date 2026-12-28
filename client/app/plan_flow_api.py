"""交易计划预览与人工确认（23-SPEC、106-SPEC）。

独立计划页通过 flow 流式生成预览，普通对话使用同一个预览入口。
确认卡发出前持久化 TriggerFlow 中断；MySQL 裁决确认与查询结果。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Generator, Iterator
from contextlib import nullcontext
from contextvars import copy_context
from typing import Any, TypeGuard
from uuid import uuid4

from flask import Blueprint, Response, jsonify, request, stream_with_context
from pydantic import ValidationError

from client.app.chat_evidence import SseDelivery
from client.app.chat_access import approval_session
from client.infra import execution_evidence as observe
from client.services.plan_approval import (
    ApprovalCommitUnknown, ApprovalConflict, ApprovalNotFound, PlanConfirmationPending,
    decide_approval, publish_approval, read_approval,
)
from client.services.plan_conditions import InvalidPlanConditions, PreviewInput, normalize_plan
from client.services.trade_plan import PlanAccountBusy, plan_now, read_plan_volumes, using_plan_account
from client.workflow.trade_plan_flow import NoPlanPositions, build_plan_row, collect_preview_data, create_plan_interrupt

plan_flow_bp = Blueprint("plan_flow", __name__, url_prefix="/api/agent/trade-plan")
logger = logging.getLogger(__name__)

_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

STAGE_LABELS = {
    "collect": "采集持仓与行情",
    "preview": "生成交易计划预览",
    "confirm": "等待确认",
    "saved": "已落库",
    "aborted": "无持仓，流程结束",
}


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@using_plan_account()
def prepare_plan_confirmation(
    stock_code: str | None, session_id: str, *, task_id: int = 1,
    before_publish: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """只发布已持久化的确认门，生成失败无可确认版本。"""
    if not _SESSION_ID.fullmatch(session_id):
        raise ValueError("需要有效的 session_id")
    existing_run = observe.current_run()
    scope = nullcontext(existing_run) if existing_run else observe.execution("plan.preview", session_id=session_id)
    with scope as run:
        with observe.span("plan_stage", "prepare_plan_confirmation", inputs={
            "stock_code": stock_code, "session_id": session_id,
        }, task_id=task_id, label="actual_plan_preview_request"):
            has_pending = read_approval(approval_session(session_id))["pending"]
            observe.record("plan.preview.pending_gate_checked", data={"pending": has_pending})
            if has_pending:
                raise PlanConfirmationPending("本会话已有未过期的交易计划确认门")
            created_at = plan_now()
            collected = collect_preview_data(stock_code, task_id=task_id)
            with observe.span("workflow", "trade_plan_interrupt", inputs=collected,
                              task_id=task_id, label="triggerflow_initial_input") as flow:
                execution_id, interrupt_id, interrupt = asyncio.run(create_plan_interrupt(collected))
                if flow is not None:
                    flow.finish(interrupt, label="triggerflow_interrupt", data={
                        "execution_id": execution_id, "interrupt_id": interrupt_id,
                    })
            preview = normalize_plan(PreviewInput.model_validate(interrupt["preview"]), collected.get("price_tick"))
            plan = build_plan_row(collected)
            if before_publish is not None:
                before_publish()
            result = publish_approval(approval_session(session_id), execution_id, interrupt_id, preview, plan, created_at)
            if "session_id" in result:
                result["session_id"] = session_id
        if existing_run is None:
            run.finish(outcome="needs_confirmation")
        return result


def _json_trace(payload: dict[str, Any], status: int, trace_id: str | None = None) -> tuple[Response, int]:
    """返回本次执行标识，供计划页面和诊断入口关联。"""
    response = jsonify(payload)
    if trace_id:
        response.headers["X-QTrader-Trace-Id"] = trace_id
    return response, status


def _unknown_result(trace_id: str | None = None) -> tuple[Response, int]:
    """存储不可读或提交结局未知时，不猜测是否成功。"""
    return _json_trace({"code": 503, "msg": "保存结果待核对，请稍后用原凭据查询",
                        "data": {"status": "unknown", "error_kind": "database_unavailable"}}, 503, trace_id)


def _evidence_failure(error: observe.EvidenceError) -> tuple[Response, int]:
    """归档故障后仍使用原审批接口核对实际业务效果。"""
    return _json_trace({"code": 503, "msg": "执行证据保存失败，请核对审批状态",
                        "data": {"status": "unknown", "error_kind": observe.PERSIST_FAILURE,
                                 "business_effects": error.effects}}, 503, error.trace_id)


# ── SSE 启动工作流 ──


@plan_flow_bp.route("/flow/eligibility", methods=["GET"])
def flow_eligibility() -> Response | tuple[Response, int]:
    """发起前预校验（spec 57）：持仓 / 是否已有未过期确认门 / 数据新鲜度

    不合格时前端应直接提示而不是发起（发起后走到一半才 ABORT 体验更差）。
    """
    from client.services.approval_gate import check_eligibility

    positions = None
    try:
        from client.services.data_source import DataSourceManager

        with using_plan_account():
            volumes = read_plan_volumes(DataSourceManager().get_active())
            if volumes is not None:
                positions = sum(quantity > 0 for quantity in volumes.values())
    except Exception as error:
        logger.warning("预校验读取持仓失败: %s", type(error).__name__)

    stale = None
    try:
        from client.services.data_inventory import NON_COLLECTOR_TASKS, TASK_DATA_META
        from client.services.data_inventory import build_inventory

        inv = build_inventory()
        stale = [t["task_key"] for t in inv.get("tasks", []) if t.get("fresh") == "stale"]
        del NON_COLLECTOR_TASKS, TASK_DATA_META
    except Exception:  # noqa: BLE001 — 数据看板不可用不影响预校验
        stale = None

    session_id = request.args.get("session_id", "")
    try:
        holder = _SESSION_ID.fullmatch(session_id) and read_approval(approval_session(session_id))["pending"]
    except Exception:
        logger.exception("查询交易计划确认状态失败")
        return _unknown_result()

    return jsonify({"code": 200, "data": check_eligibility(
        positions_count=positions, has_pending_gate=bool(holder), data_stale=stale)})


@plan_flow_bp.route("/flow/mermaid", methods=["GET"])
def plan_flow_mermaid() -> Response:
    """返回 TriggerFlow 可视化定义（供 DevTools/文档对照）。"""
    from client.workflow.trade_plan_flow import WORKFLOW_MERMAID
    return jsonify({"code": 200, "data": {"mermaid": WORKFLOW_MERMAID}})


def _plan_flow_stream(stock_code: str | None, session_id: str, trace_id: str) -> Generator[str, None, None]:
    """先生成持久化审批，随后在同一执行内记录每个 SSE 交付边界。"""
    with observe.execution("plan.preview", trace_id=trace_id, session_id=session_id) as run:
        status, outcome, error_code = "succeeded", "needs_confirmation", None
        try:
            payload = prepare_plan_confirmation(stock_code, session_id)
        except PlanConfirmationPending:
            raise
        except ValueError as error:
            if isinstance(error, NoPlanPositions):
                outcome = "no_data"
            else:
                status, outcome, error_code = "failed", "failed", type(error).__name__
            events = [("aborted", {"reason": str(error)}), ("done", {"status": "completed"})]
        else:
            events = [
                ("meta", {"execution_id": payload["execution_id"], "stock_code": payload["stock_code"]}),
                ("stage", {"label": STAGE_LABELS["preview"]}),
                ("confirm", payload), ("done", {"status": "pending"}),
            ]
        delivery = SseDelivery(run)
        try:
            yield trace_id  # 供响应头使用，执行结局在后续 WSGI 迭代中确认。
            for event, data in events:
                yield from delivery.send(_sse(event, data))
        except GeneratorExit:
            delivery.record_disconnect()
            run.finish(status="cancelled", outcome=outcome, error_code="delivery_interrupted")
            raise
        run.finish(status=status, outcome=outcome, error_code=error_code)


@plan_flow_bp.route("/flow", methods=["POST"])
def plan_flow() -> Response | tuple[Response, int]:
    """显式页面入口，与对话复用同一份服务端确认门。"""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "请求体必须是对象"}), 400
    session_id = body.get("session_id")
    stock_code = body.get("stock_code")
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        return jsonify({"code": 400, "msg": "需要有效的 session_id"}), 400
    if stock_code is not None and not isinstance(stock_code, str):
        return jsonify({"code": 400, "msg": "stock_code 必须是字符串"}), 400
    context = copy_context()
    trace_id = uuid4().hex
    stream = _plan_flow_stream(stock_code, session_id, trace_id)
    try:
        context.run(next, stream)
    except PlanConfirmationPending as e:
        return _json_trace({"code": 409, "msg": str(e), "data": {"reasons": [str(e)]}}, 409, trace_id)
    except observe.EvidenceError as error:
        return _evidence_failure(error)
    except ApprovalCommitUnknown:
        return _unknown_result(trace_id)
    except Exception:
        logger.exception("生成交易计划预览失败")
        return _json_trace({"code": 502, "msg": "生成交易计划预览失败"}, 502, trace_id)

    def generate() -> Iterator[str]:
        try:
            while True:
                yield context.run(next, stream)
        except StopIteration:
            return
        except observe.EvidenceError:
            yield _sse("error", {"message": "执行证据保存失败，请核对审批状态", "code": observe.PERSIST_FAILURE})
            yield _sse("done", {"status": "unknown"})
        finally:
            context.run(stream.close)

    response = Response(stream_with_context(generate()), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-QTrader-Trace-Id": trace_id,
    })
    response.call_on_close(lambda: context.run(stream.close))
    return response


@plan_flow_bp.route("/confirm", methods=["POST"])
def confirm() -> Response | tuple[Response, int]:
    """校验人工确认凭据；仅数据库提交后返回已保存。"""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "请求体必须是对象"}), 400
    execution_id = body.get("execution_id")
    session_id = body.get("session_id")
    interrupt_id = body.get("interrupt_id")
    status = body.get("status")
    if (not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id)
            or not _valid_id(execution_id, 64) or not _valid_id(interrupt_id, 96)
            or status not in ("confirmed", "cancelled")):
        return jsonify({"code": 400, "msg": "必须提供会话、执行、预览版本和确认状态"}), 400

    trace_id = uuid4().hex
    try:
        with observe.execution("plan.confirm", trace_id=trace_id, session_id=session_id) as run:
            edited = body.get("preview_edited")
            with observe.span("plan_approval", "validate_confirmation_request", inputs={
                "session_id": session_id, "execution_id": execution_id, "interrupt_id": interrupt_id,
                "status": status, "preview_edited": edited,
            }, label="actual_confirmation_request") as validation:
                validated = None
                if edited is not None:
                    if status != "confirmed":
                        raise InvalidPlanConditions("取消时不能提交修改")
                    try:
                        validated = PreviewInput.model_validate(edited).model_dump(exclude_none=True)
                    except ValidationError as error:
                        if validation is not None:
                            validation.finish(status="failed", error_code="invalid_preview_schema", data={
                                "issues": error.errors(include_url=False, include_context=False, include_input=False),
                            })
                        raise InvalidPlanConditions("交易计划的修改字段或格式无效") from error
                if validation is not None:
                    validation.finish(validated, label="validated_confirmation_edit")
            result = decide_approval(approval_session(session_id), execution_id, interrupt_id, status, validated)
            if "session_id" in result:
                result["session_id"] = session_id
            response = {"code": 200, "data": {**result, "edited": edited is not None}}
            observe.record("plan.confirm.response_prepared", response, label="plan_confirmation_response")
            if result["status"] == "failed":
                run.finish(status="failed", outcome="failed", error_code=result["error_kind"])
            elif result["status"] == "cancelled":
                run.finish(status="cancelled", outcome="completed")
            return _json_trace(response, 200, trace_id)
    except observe.EvidenceError as error:
        return _evidence_failure(error)
    except ApprovalNotFound as exc:
        return _json_trace({"code": 404, "msg": str(exc)}, 404, trace_id)
    except PlanAccountBusy as exc:
        return _json_trace({"code": 409, "msg": str(exc), "data": {"reason_code": "plan_account_in_use"}},
                           409, trace_id)
    except ApprovalConflict as exc:
        return _json_trace({"code": 409, "msg": str(exc), "data": {"status": exc.state}}, 409, trace_id)
    except InvalidPlanConditions as exc:
        return _json_trace({"code": 400, "msg": str(exc)}, 400, trace_id)
    except Exception:
        logger.exception("确认交易计划请求未能返回确定结果，审批标识=%s", execution_id)
        return _unknown_result(trace_id)


def _valid_id(value: Any, max_len: int) -> TypeGuard[str]:
    """拒绝空值、过长标识与不可见字符。"""
    return isinstance(value, str) and 0 < len(value) <= max_len and all(33 <= ord(c) <= 126 for c in value)


@plan_flow_bp.route("/pending", methods=["GET"])
def pending() -> Response | tuple[Response, int]:
    """按会话恢复未决卡，或按原凭据核对提交结果。"""
    execution_id = request.args.get("execution_id", "")
    interrupt_id = request.args.get("interrupt_id")
    session_id = request.args.get("session_id", "")
    if (not _SESSION_ID.fullmatch(session_id)
            or (execution_id and not _valid_id(execution_id, 64))
            or (interrupt_id is not None and (not execution_id or not _valid_id(interrupt_id, 96)))):
        return jsonify({"code": 400, "msg": "确认门查询凭据无效"}), 400
    try:
        result = read_approval(approval_session(session_id), execution_id, interrupt_id)
        if "session_id" in result:
            result["session_id"] = session_id
    except ApprovalNotFound as exc:
        return jsonify({"code": 404, "msg": str(exc)}), 404
    except Exception:
        logger.exception("查询交易计划确认结果失败，审批标识=%s", execution_id)
        return _unknown_result()
    return jsonify({"code": 200, "data": result})
