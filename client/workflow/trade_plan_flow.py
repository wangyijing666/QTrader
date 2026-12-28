"""
交易计划生成 TriggerFlow 工作流（23-交易计划Workflow重构SPEC）

以 MySQL `trade_plan` 为主线 + 信号驱动 TriggerFlow 确定性编排 + 人工确认门
（确认/修改/取消三态），在 AI 对话中执行。

数据采集前置约定
================
QMT HTTP 桥接的采集与 LLM 调用遵循「请求线程内完成」的约定：持仓/快照/信号/
行情/K线 与 LLM 预览都由调用方（plan_flow_api 的请求线程）采集完成后，作为
initial_input 传入。工作流产生人工中断；确认和写入由 MySQL 审批事务负责。

信号图：
    start ──PREVIEW_READY──▶ request_confirm ──(pause)──▶ 持久化审批
    start ──ABORT──▶ terminate

initial_input 结构：
    {
        "positions": [持仓dict,...],   # 请求线程已采集
        "code": "600519.SH",
        "snapshot": {...},            # 因子快照（请求线程）
        "signals": [...],             # 策略信号（请求线程）
        "bundle": {"env": {...}},     # 大盘环境等（请求线程）
        "preview": {...},             # LLM 预览（action/.../plan）
        "plan_date": "YYYY-MM-DD",
    }

预览发布后关闭工作流实例；人工确认无需依赖常驻线程。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import sys
import time
from datetime import date
from typing import Any

from agently import TriggerFlow

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

# Windows 兼容补丁（23-SPEC §7.1）：agently 记录存储对目录 os.open+fsync 为
# Linux-only 特性，Windows 上必然 PermissionError；目录 fsync 仅防元数据丢失，
# NTFS 由系统持久化保证，跳过无害。模块导入即生效。
if sys.platform == "win32":
    import agently.core.storage.Identity.Catalog as _catalog_module

    def _fsync_directory_win_safe(path) -> None:
        return None

    _catalog_module._fsync_directory = _fsync_directory_win_safe


WORKFLOW_MERMAID = """flowchart LR
  START --> PREVIEW_READY
  PREVIEW_READY --> HUMAN_INTERRUPT
  HUMAN_INTERRUPT --> MYSQL_PENDING
  MYSQL_PENDING -->|用户确认| VERSION_TRANSACTION
  MYSQL_PENDING -->|取消或到期| CLOSED
  START -->|ABORT| TERMINATE
"""


# ── chunks ──


async def start(data) -> None:
    """入口：读取请求线程采集好的持仓与预览数据；空持仓走终止分支"""
    init = data.input if isinstance(data.input, dict) else {}
    positions = init.get("positions") or []
    if not positions:
        data.emit_nowait("ABORT", {"reason": "当前无持仓，无法生成计划"})
        return
    code = init["code"]
    await data.async_set_state("code", code)
    await data.async_set_state("snapshot", init.get("snapshot") or {})
    await data.async_set_state("preview", init["preview"])
    data.emit_nowait("PREVIEW_READY", code)


def _today() -> str:
    return date.today().isoformat()


async def terminate(data) -> None:
    """终止分支：空持仓 / 数据缺失"""
    print(f"[terminate] {data.input.get('reason')}")
    await data.async_set_state("aborted", True)


async def request_confirm(data) -> None:
    """人工确认门：停住执行，等用户在对话中确认/修改/取消"""
    preview = data.get_state("preview")
    await data.async_pause_for(
        type="approval",
        channel_id="trade-plan-confirm",
        payload={
            "stock_code": data.get_state("code"),
            "preview": preview,
            "evidence": (data.get_state("snapshot") or {}).get("plan_evidence"),
        },
        resume_to="next",
        max_resumes=1,
    )


def build_plan_row(initial: dict[str, Any]) -> dict[str, Any]:
    """固化持仓基准与生成证据，用户编辑不接触这些字段。"""
    pos = initial["positions"][0]
    env = initial.get("bundle", {}).get("env", {})
    signals = initial.get("signals", [])
    snapshot = initial.get("snapshot", {})
    return {
        "plan_date": initial["plan_date"],
        "stock_code": initial["code"],
        "stock_name": pos.get("stock_name", ""),
        "volume": pos.get("volume"),
        "avg_price": pos.get("avg_price"),
        "last_price": pos.get("last_price"),
        "market_value": pos.get("market_value"),
        "profit_ratio": pos.get("profit_ratio"),
        "position_ratio": pos.get("weight_pct"),
        "market_env_label": env.get("label", ""),
        "strategy_signals_json": json.dumps(signals, ensure_ascii=False),
        "snapshot_json": json.dumps(snapshot, ensure_ascii=False),
        "trace_id": initial.get("trace_id"),
        "price_tick": initial.get("price_tick"),
    }


# ── flow 构建 ──


def build_flow() -> TriggerFlow:
    """构建交易计划信号图（每次新建干净蓝图，供一次生成使用）"""
    flow = TriggerFlow(name="trade-plan-flow")
    flow.to(start)
    flow.when("ABORT").to(terminate)
    flow.when("PREVIEW_READY").to(request_confirm)
    return flow


# ── 数据采集（请求线程执行，HTTP 桥接线程安全） ──


class PlanStockRequired(ValueError):
    """存在多只持仓，需由用户明确交易计划标的。"""


def collect_preview_data(stock_code: str | None, *, task_id: int = 1) -> dict:
    """在请求线程采集生成预览所需全部数据并跑 LLM，返回工作流 initial_input

    Args:
        stock_code: 指定股票；仅有一只持仓时可省略
        task_id: 对话中的子任务编号，用于关联采集轨迹

    Returns:
        {"positions": [...], "code": ..., "snapshot": {...}, "signals": [...],
         "bundle": {"env": {...}}, "preview": {...}, "plan_date": ...}
        若空持仓返回 {"positions": []}
    """
    from client.services import trade_plan
    from client.infra.agent_observability import current_trace, record_host_tool, record_plan_model
    from client.services.data_source import DataSourceManager
    from client.services.plan_disclosures import lookup_disclosure_index

    # 持仓从活跃数据源取（共享内存通道，与前端 account_api 一致，线程安全）；
    # trade_plan._load_positions 内部同样走活跃数据源，此处直接复用同一口径。
    with observe.span("tool", "plan_portfolio_source", inputs={"requested_stock_code": stock_code},
                      task_id=task_id) as holdings:
        src = DataSourceManager().get_active()
        summary = src.get_portfolio_summary()
        if holdings is not None:
            holdings.finish(summary, label="raw_portfolio_summary")
    positions = trade_plan.plan_positions(summary)
    if not positions:
        return {"positions": []}

    from client.tools.deps import normalize_code

    if not stock_code and len(positions) != 1:
        raise PlanStockRequired("有多只持仓，请明确要生成交易计划的股票")
    code = normalize_code(stock_code) if stock_code else positions[0]["stock_code"]
    pos = next((p for p in positions if p.get("stock_code") == code), None)
    if pos is None:
        raise ValueError(f"指定标的 {code} 不在当前持仓中")

    tick_reader = getattr(src, "get_price_tick", None)
    price_tick = tick_reader(code) if callable(tick_reader) else None
    as_of = date.fromisoformat(_today())
    snapshot = trade_plan.build_snapshot(code, None)
    observe.record("plan.preview.holding", {"position": pos, "technical_snapshot": snapshot},
                   label="preview_holding_snapshot", data={"price_tick": price_tick, "task_id": task_id})
    kline_date = date.fromisoformat(snapshot["date"])
    close = snapshot.get("close")
    if kline_date > as_of or not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0:
        raise ValueError("日线快照日期或收盘价无效，无法生成交易计划")
    env = snapshot.get("market_env") or {}
    statuses = {"市场环境": "available" if env.get("label") else "unavailable"}
    started_at, started = time.time(), time.monotonic()
    strategy_error = ""
    strategy = None
    try:
        strategy_positions = {code: {"qty": pos.get("volume"), "cost": pos.get("avg_price")}}
        with observe.span("tool", "collect_strategy_signals", inputs=strategy_positions, task_id=task_id) as strategy:
            signals = trade_plan._collect_strategy_signals(code, strategy_positions)
            if strategy is not None:
                strategy.finish(signals, label="raw_strategy_evaluations")
        evaluated = {row["status"] for row in signals}
        if evaluated & {"failed", "unknown_strategy"}:
            strategy_error = "部分审核策略评估失败或未登记"
        statuses["策略信号"] = (
            "available" if "triggered" in evaluated else
            "unavailable" if "failed" in evaluated else
            "insufficient_data" if "insufficient_data" in evaluated else
            "not_triggered" if "not_triggered" in evaluated else "not_approved"
        )
    except observe.EvidenceError:
        raise
    except Exception as e:
        logger.exception("交易计划策略信号采集失败：%s", code)
        signals = []
        statuses["策略信号"] = "unavailable"
        strategy_error = f"策略信号采集失败：{type(e).__name__}"
    record_host_tool("collect_strategy_signals", task_id=task_id, started_at=started_at,
                     duration_ms=(time.monotonic() - started) * 1000, success=not strategy_error,
                     result={"status": statuses["策略信号"], "stock_code": code,
                             "signal_count": sum(row["status"] == "triggered" for row in signals),
                             "evaluations": [{key: value for key, value in row.items() if key != "reason"}
                                             for row in signals]},
                     failure_reason=strategy_error, source="trade_plan_preview",
                     evidence_span_id=strategy.span_id if strategy is not None else None)

    started_at, started = time.time(), time.monotonic()
    with observe.span("tool", "collect_plan_fundamentals", inputs={"code": code}, task_id=task_id) as local:
        fundamentals = trade_plan._collect_fundamentals(code)
        if local is not None:
            local.finish(fundamentals, label="raw_plan_fundamentals")
    media = trade_plan._media_index(fundamentals.get("news", []), as_of)
    if "news" in fundamentals:
        fundamentals["news"] = media
    for label, key in (("财务", "financials"), ("研报", "reports"), ("本地新闻", "news")):
        statuses[label] = ("available" if fundamentals[key] else "empty") if key in fundamentals else "unavailable"
    fundamentals["fund_line"] = trade_plan._build_fund_feature_line(code)
    statuses["分时资金估算"] = "available" if fundamentals["fund_line"] else "unavailable"
    local_statuses = {"financial_status": statuses["财务"], "research_status": statuses["研报"],
                      "media_status": statuses["本地新闻"], "fund_status": statuses["分时资金估算"],
                      "items_count": len(media)}
    local_failed = "unavailable" in (statuses["财务"], statuses["研报"], statuses["本地新闻"])
    record_host_tool("collect_plan_fundamentals", task_id=task_id, started_at=started_at,
                     duration_ms=(time.monotonic() - started) * 1000, success=not local_failed,
                     source="trade_plan_preview", arguments={"code": code},
                     evidence=local_statuses, result=local_statuses,
                     failure_reason="部分本地数据源读取失败，预览仅使用已取得的证据" if local_failed else "",
                     error_kind="source_unavailable" if local_failed else None,
                     evidence_span_id=local.span_id if local is not None else None)

    started_at, started = time.time(), time.monotonic()
    with observe.span("tool", "query_plan_disclosures", inputs={"code": code, "as_of": as_of},
                      task_id=task_id) as disclosure:
        disclosure_result = lookup_disclosure_index(code, as_of)
        if disclosure is not None:
            disclosure.finish(disclosure_result, label="raw_disclosure_lookup",
                              status="failed" if disclosure_result.get("error") else "succeeded")
    disclosure_data = disclosure_result["data"]
    disclosures = disclosure_data["items"]
    statuses["联网公告"] = disclosure_data["disclosure_status"]
    failure_reason = disclosure_result.get("error", "")
    record_host_tool("query_plan_disclosures", task_id=task_id, started_at=started_at,
                     duration_ms=(time.monotonic() - started) * 1000, success=not failure_reason,
                     result={"status": statuses["联网公告"], "stock_code": code, "items": disclosures},
                     failure_reason=failure_reason, source="trade_plan_preview", arguments={"code": code},
                     evidence={"items_count": len(disclosures), **{key: disclosure_data[key] for key in
                               ("disclosure_status", "verification_status", "data_source")}},
                     error_kind=disclosure_result.get("reason_code"),
                     evidence_span_id=disclosure.span_id if disclosure is not None else None)
    evidence = {"kline_date": snapshot["date"], "collected_on": as_of.isoformat(),
                "statuses": statuses, "disclosures": disclosures, "media_news": media,
                "strategy_evaluations": [{key: row[key] for key in
                                          ("strategy_key", "status", "family", "review_ref", "revision",
                                           "approved_revision", "observed_at") if key in row} for row in signals]}
    snapshot["plan_evidence"] = evidence
    observe.record("plan.preview.context", {
        "holding": pos, "snapshot": snapshot, "strategy_results": signals,
        "fundamentals": fundamentals, "evidence": evidence,
    }, label="plan_preview_context", data={"task_id": task_id})
    bundle = {"env": env}
    user_prompt = trade_plan._build_plan_prompt(pos, snapshot, signals, env,
                                               fundamentals=fundamentals, evidence=evidence)
    user_prompt += (f"\n该证券最小报价单位：{price_tick} 元。" if price_tick
                    else "\n无法核对该证券报价单位，本次只能生成 manual_check 条件。")
    # LLM 调用：PLAN_PREVIEW_PROMPT 输出含 plan 明细，max_tokens 必须 ≥4096
    # （signal_reviewer._default_llm_call 用 1024 会截断 → _parse_json 失败）
    from client.app.agent import get_agent
    agent = get_agent()
    if agent is None:
        raise RuntimeError("Agent 未初始化，无法调用 LLM 生成预览")
    cfg = {
        "api_key": agent.settings.get("plugins.ModelRequester.OpenAICompatible.api_key", ""),
        "base_url": agent.settings.get("plugins.ModelRequester.OpenAICompatible.base_url", ""),
        "model_name": agent.settings.get("plugins.ModelRequester.OpenAICompatible.model", ""),
    }
    import httpx
    from pydantic import ValidationError

    from client.infra.model_evidence import direct_chat_json, take_chat_message
    from client.services.llm_client import llm_headers
    from client.services.plan_conditions import InvalidPlanConditions, PreviewInput, normalize_plan

    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    body = {
        "model": cfg["model_name"],
        "messages": [{"role": "system", "content": trade_plan.PLAN_PREVIEW_PROMPT},
                     {"role": "user", "content": user_prompt}],
        "max_tokens": 8192,
        "temperature": 0.1,
        "stream": False,
    }
    started_at, started = time.time(), time.monotonic()
    usage = None
    success = False
    attempt_id: str | None = None

    def remember_attempt(span_id: str) -> None:
        """记录已经通过归档门禁的实际供应商请求标识。"""
        nonlocal attempt_id
        attempt_id = span_id

    try:
        with httpx.Client(http2=False, trust_env=False, timeout=120) as http_cl, direct_chat_json(
            http_cl, url, body=body, headers=llm_headers(cfg["api_key"]), name="plan.preview.model",
            on_attempt=remember_attempt,
        ) as (response, model_node, payload_id):
            usage = response.get("usage") if isinstance(response, dict) else None
            message, message_id = take_chat_message(response, model_node, payload_id)
            try:
                parsed = trade_plan._parse_json(message.get("content", ""))
            except (ValueError, TypeError) as error:
                model_node.record("plan.preview.parse_failed", data={"source_payload_id": message_id,
                                                                      "error_kind": type(error).__name__})
                raise
            parsed_id = model_node.record("plan.preview.parsed", parsed, label="parsed_preview_candidate",
                                          data={"source_payload_id": message_id})
            try:
                validated = PreviewInput.model_validate(parsed)
                normalized = normalize_plan(validated, price_tick)
            except (ValidationError, InvalidPlanConditions) as error:
                model_node.record("plan.preview.validation_failed", data={
                    "source_payload_id": parsed_id, "schema": "PreviewInput", "error_kind": type(error).__name__,
                    "fields": [entry["loc"] for entry in error.errors()] if isinstance(error, ValidationError) else [],
                })
                raise
            validated_id = model_node.record("plan.preview.validated", normalized, label="validated_plan_preview",
                                             data={"source_payload_id": parsed_id, "schema": "PreviewInput"})
            preview = validated.model_dump(exclude_none=True)
            model_node.finish(preview, label="preview_initial_input", data={"source_payload_id": validated_id})
            success = True
    finally:
        if attempt_id is not None:
            record_plan_model(cfg["model_name"], started_at=started_at,
                              duration_ms=(time.monotonic() - started) * 1000,
                              usage=usage, success=success, attempt_id=attempt_id)

    return {
        "positions": [pos],
        "code": code,
        "snapshot": snapshot,
        "signals": signals,
        "bundle": bundle,
        "preview": preview,
        "plan_date": as_of.isoformat(),
        "price_tick": price_tick,
        "trace_id": (current_trace() or {}).get("trace_id"),
    }


class NoPlanPositions(ValueError):
    """确认当前没有可生成计划的持仓。"""


async def create_plan_interrupt(initial: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """捕获 TriggerFlow 人工中断，关闭实例后由调用方发布持久化审批。"""
    execution = build_flow().create_execution(auto_close=False)
    try:
        async with asyncio.timeout(10):
            await execution.async_start(initial)
            while True:
                pending = execution.get_pending_interrupts()
                if pending:
                    interrupt = next(iter(pending.values() if isinstance(pending, dict) else pending))
                    if isinstance(interrupt, dict):
                        return execution.id, interrupt["id"], interrupt["payload"]
                    return execution.id, interrupt.id, interrupt.payload
                if execution.get_state("aborted"):
                    raise NoPlanPositions("当前无持仓，无法生成交易计划")
                await asyncio.sleep(0.02)
    finally:
        await execution.async_close(pending_interrupts="cancel")
