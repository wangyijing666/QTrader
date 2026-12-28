"""用当前 QTrader 路由模型测量蚂小财意图题集，在返回任务计划时停止。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from client.app.agent import get_agent
from client.infra import execution_evidence as evidence
from client.services import chat_subtasks, execution_evidence_storage as storage
from client.services.chat_limits import for_execution
from client.services.chat_prompts import chat_prompt_snapshot
from client.services.db_pool import execute_query

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = ROOT / "tests/eval/cases/mxc_intent_v2.json"
BEIJING = ZoneInfo("Asia/Shanghai")


def trace_receipts(trace_id: str) -> dict[str, Any]:
    """读回物理请求回执、原始候选引用和真实工具调用计数。"""
    principal = evidence.default_principal()
    trace = storage.read_trace(principal, trace_id)
    events = storage.event_page(principal, trace_id, limit=256, after_seq=0)
    spans = storage.span_page(principal, trace_id, limit=128)
    finished = {event["span_id"]: event for event in events if event["event_type"] == "span.finished"}
    attempts = []
    for span in spans:
        if span["kind"] != "model_attempt":
            continue
        event = finished.get(span["span_id"], {})
        data = event.get("data") or {}
        attempts.append({
            "span_id": span["span_id"], "response_id": span["response_id"], "status": span["status"],
            "presence": span["response_presence"], "error": span["error_code"],
            "http_status": data.get("http_status"), "model": data.get("response_model"),
            "usage": data.get("usage"), "response_payload_id": event.get("payload_id"),
        })
    return {
        "calls": trace["calls"], "attempts": attempts,
        "candidate_payload_ids": [event["payload_id"] for event in events
                                  if event["event_type"] == "routing.candidates"],
        "repair_events": [event["event_type"] for event in events
                          if event["event_type"] in {"routing.repair_requested", "routing.validation.rejected"}],
    }


async def measure(case: dict[str, Any], history: list[dict[str, str]]) -> dict[str, Any]:
    """复用普通请求的标的提取、模型配置与任务校验，不进入工具派发。"""
    message = case["input"]
    symbols = chat_subtasks._symbols([turn["content"] for turn in history[-6:] if turn["role"] == "user"])
    symbols.update(chat_subtasks._symbols([message]))
    trace_id, session_id = uuid4().hex, uuid4().hex
    started = monotonic()
    row: dict[str, Any] = {"id": case["id"], "trace_id": trace_id, "session_id": session_id, "symbols": symbols}
    try:
        with evidence.execution("eval.intent", trace_id=trace_id, session_id=session_id) as run:
            run.chat_limits = for_execution(run.principal, trace_id, "chat.web")
            plan = await chat_subtasks.plan_turn(message, history, symbols, [], session_id=session_id)
            row["tasks"] = [task.model_dump(mode="json", exclude_defaults=True) for task in plan.tasks]
            row["route_repairs"] = plan._route_repairs
            run.finish()
    except Exception as exc:
        row["routing_error"] = type(exc).__name__
    row["duration_ms"] = round((monotonic() - started) * 1000)
    row.update(trace_receipts(trace_id))
    if row["calls"]["tool_executions"] or row["calls"]["tool_executions_unconfirmed"]:
        raise RuntimeError(f"{case['id']} 的记录包含识别阶段以外的工具调用")
    return row


async def run_baseline(options: argparse.Namespace) -> int:
    """逐题写回独立记录，保持预期答案和模型输入相互隔离。"""
    if execute_query("SELECT DATABASE() AS db")[0]["db"].lower() != "qtrader_test":
        raise ValueError("评测证据应写入 QTrader_test")
    source = options.cases.read_bytes()
    dataset = json.loads(source)
    cases = dataset["cases"]
    ids = [case["id"] for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("题号重复")
    if options.only:
        if unknown := set(options.only) - set(ids):
            raise ValueError(f"未知题号 {sorted(unknown)}")
        cases = [case for case in cases if case["id"] in options.only]
    snap = chat_prompt_snapshot()
    if snap.task_plan_error:
        raise ValueError(snap.task_plan_error)
    agent = get_agent()
    if agent is None:
        raise RuntimeError("当前 QTrader 模型尚未就绪")
    profile = snap.stages["task_plan"]
    now = datetime.now(BEIJING)
    output = options.output or ROOT / "tests/eval/reports" / f"mxc_intent_{now:%Y%m%dT%H%M%S}"
    output.mkdir(parents=True, exist_ok=False)
    manifest = {
        "started": now.isoformat(), "cutoff": "client.services.chat_subtasks.plan_turn",
        "code_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "dataset_sha256": hashlib.sha256(source).hexdigest(),
        "prompt_sha256": hashlib.sha256(snap.task_plan.encode()).hexdigest(),
        "schema_sha256": hashlib.sha256(json.dumps(chat_subtasks.TurnPlanProposal.model_json_schema(),
                                                  sort_keys=True).encode()).hexdigest(),
        "configured_model": profile.model_name or agent.settings.get("plugins.ModelRequester.OpenAICompatible.model"),
        "stage": profile.model_dump(), "concurrency": options.concurrency, "case_ids": [case["id"] for case in cases],
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    semaphore = asyncio.Semaphore(options.concurrency)

    async def one(case: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            history = dataset["contexts"].get(case.get("context"), [])
            return await measure(case, history)

    failures = 0
    with (output / "routes.jsonl").open("x", encoding="utf-8") as records:
        def save(result: dict[str, Any]) -> None:
            records.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
            records.flush()
            print(f"已测 {result['id']} 模型请求 {len(result['attempts'])} 次，"
                  f"工具执行 {result['calls']['tool_executions']} 次，"
                  f"路由状态 {result.get('routing_error', '返回计划')}", flush=True)

        first = await one(cases[0])
        save(first)
        if not any(attempt["http_status"] == 200 for attempt in first["attempts"]):
            raise RuntimeError("首题没有成功的模型 HTTP 回执，请核对真实模型连接")
        failures += int("routing_error" in first)
        for completed in asyncio.as_completed([one(case) for case in cases[1:]]):
            result = await completed
            save(result)
            failures += int("routing_error" in result)
    print(f"完成 {len(cases)} 道，路由错误 {failures} 道，目录 {output}", flush=True)
    return int(bool(failures))


def main() -> int:
    """从命令行启动一次独立的真实模型基线。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES, help="题集路径，默认使用去掉开户的 43 道跨资产原题")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--only", nargs="+", help="仅运行指定题号，默认全量")
    parser.add_argument("--concurrency", type=int, default=3)
    options = parser.parse_args()
    if options.concurrency < 1:
        parser.error("并发数应为正数")
    if os.environ.get("QTRADER_SQL_DB", "").lower() != "qtrader_test":
        parser.error("请设置 QTRADER_SQL_DB=QTrader_test")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(run_baseline(options))


if __name__ == "__main__":
    raise SystemExit(main())
