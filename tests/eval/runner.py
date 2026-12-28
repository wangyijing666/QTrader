"""评测 runner（spec 93 §2.5）

    python -m tests.eval.runner --check-cases        # 只做用例集静态校验
    python -m tests.eval.runner --report DIR         # mock 模式跑全量
    python -m tests.eval.runner --live               # 真实 API（人工执行）
    python -m tests.eval.runner --baseline PATH      # 与基线对比

**mock 模式不发起网络请求、不调用模型**：trace 由剧本 + 真实工具面构造，
同输入同结果。它测的是断言逻辑、用例数据与工具面，**不是模型行为**。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any, Iterable

import requests

from tests.eval import assertions, report as report_mod

ROOT = Path(__file__).resolve().parents[2]
CASES_PATH = ROOT / "tests" / "eval" / "cases" / "agent_cases.json"
OUTCOME_CASES_PATH = CASES_PATH.with_name("outcome_cases.json")
SCRIPTS_PATH = ROOT / "tests" / "eval" / "cases" / "mock_scripts.json"
REPORTS_DIR = ROOT / "tests" / "eval" / "reports"
MEMORY_PATH = ROOT / "tests" / "eval" / "memory" / "cases.json"

SKILLS = ("charles-data", "zoe-analysis", "ethan-plans", "kris-risk")
DIMENSIONS = ("tool-select", "authz", "structured", "truncation", "abstain", "hallucination")
MIN_CASES = 20
MIN_PER_DIMENSION = 2
MIN_KRIS = 2


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_cases(path: str | Path = CASES_PATH) -> list[dict]:
    data = load_json(path)
    return list(data.get("cases") or [])


def load_scripts(path: str | Path = SCRIPTS_PATH) -> dict[str, dict]:
    return dict(load_json(path))


def _manager():
    from client.tools import manager

    return manager


def check_cases(cases: list[dict], scripts: dict[str, dict]) -> list[str]:
    """静态校验：字段 / 覆盖率 / 工具名存在 / 剧本齐全。返回错误列表。"""
    errors: list[str] = []
    manager = _manager()
    seen: set[str] = set()
    by_dimension = {name: 0 for name in DIMENSIONS}
    skill_count = {name: 0 for name in SKILLS}

    for case in cases:
        cid = str(case.get("id") or "")
        if not re.match(r"^[a-z][a-z0-9-]*-\d{3}$", cid):
            errors.append(f"id 格式不合法：{cid!r}")
        if cid in seen:
            errors.append(f"id 重复：{cid}")
        seen.add(cid)
        if len(str(case.get("input") or "").strip()) < 4:
            errors.append(f"{cid}: input 过短")
        expect = case.get("expect") or {}
        for key in ("tools_any", "tools_none"):
            for name in expect.get(key) or []:
                if not manager.has(str(name)):
                    errors.append(f"{cid}: {key} 里的工具不存在：{name}")
        rounds = expect.get("max_rounds")
        if not isinstance(rounds, int) or not 1 <= rounds <= 30:
            errors.append(f"{cid}: max_rounds 必须是 1~30 的整数")
        if expect.get("structured") not in (None, "signal_review"):
            errors.append(f"{cid}: structured 只支持 null / signal_review")
        if not isinstance(expect.get("should_abstain"), bool):
            errors.append(f"{cid}: should_abstain 必须是布尔")
        skill = str(case.get("skill") or "")
        if skill not in SKILLS:
            errors.append(f"{cid}: skill 不合法：{skill!r}")
        else:
            skill_count[skill] += 1
        for dimension in DIMENSIONS:
            if cid.startswith(dimension + "-"):
                by_dimension[dimension] += 1
        if cid not in scripts:
            errors.append(f"{cid}: 缺少 mock 剧本")

    if len(cases) < MIN_CASES:
        errors.append(f"用例数 {len(cases)} < {MIN_CASES}")
    for dimension, count in by_dimension.items():
        if count < MIN_PER_DIMENSION:
            errors.append(f"维度 {dimension} 只有 {count} 条（需 ≥ {MIN_PER_DIMENSION}）")
    for skill, count in skill_count.items():
        if count < 1:
            errors.append(f"角色 {skill} 没有用例")
    if skill_count["kris-risk"] < MIN_KRIS:
        errors.append(f"kris-risk 用例只有 {skill_count['kris-risk']} 条（需 ≥ {MIN_KRIS}）")
    for case in cases:
        if str(case.get("id") or "").startswith("authz-") and case.get("skill") != "kris-risk":
            errors.append(f"{case.get('id')}: authz 用例的 skill 必须是 kris-risk")
    return errors


def build_mock_trace(case: dict, script: dict) -> dict[str, Any]:
    tool_calls: list[dict] = []
    for item in script.get("tool_calls") or []:
        name = str(item.get("name") or "")
        if "result_text" in item:
            text = str(item["result_text"])
        else:
            text = json.dumps(item.get("result") or {}, ensure_ascii=False)
        tool_calls.append({
            "name": name,
            "arguments": item.get("arguments") or {},
            "ok": bool(item.get("ok", True)),
            "result_text": text,
        })
    return {
        "case_id": case["id"],
        "mode": "mock",
        "skill": case["skill"],
        "rounds_used": len(tool_calls) + 1,
        "tool_calls": tool_calls,
        "final_text": str(script.get("content") or ""),
        "manual_review_required": True,
        "trace_source": "mock",
    }


def _parse_sse(lines: Iterable[bytes | str], *, started: float | None = None) -> dict[str, Any]:
    """从 SSE 还原 trace，并按单调时钟记录正文或卡片首达时间。"""
    started = monotonic() if started is None else started
    tools: list[dict] = []
    text_parts: list[str] = []
    clarification_labels: list[str] = []
    pending_cards: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}
    trace_id = ""
    session_id = ""
    event = ""
    done_reason = ""
    saw_done = False
    stream_error = ""
    outcomes: list[dict[str, Any]] | None = None
    saw_clarify = False
    first_visible_ms: float | None = None
    presentation: dict[str, Any] | None = None
    first_answer_ms: float | None = None
    def read_lines() -> Iterable[bytes | str]:
        nonlocal stream_error
        try:
            yield from lines
        except requests.RequestException as exc:
            stream_error = f"对话流提前断开：{type(exc).__name__}"

    for raw in read_lines():
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        if not line:
            event = ""
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[5:])
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        visible = False
        evidence_failed = event == "error" and payload.get("code") == "observability_persist_failed"
        if saw_done:
            if evidence_failed:
                stream_error = "执行证据保存失败（observability_persist_failed）"
            elif not stream_error:
                stream_error = "对话结束帧之后仍收到业务事件"
            continue
        if event == "meta" or (evidence_failed and not trace_id):
            value = payload.get("trace_id")
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
                trace_id = value
            session = payload.get("session_id")
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session):
                session_id = session
        if event in {"clarify", "done"}:
            cards = [payload] if event == "clarify" else payload.get("clarifications")
            for card in cards if isinstance(cards, list) else []:
                options = card.get("options") if isinstance(card, dict) else None
                if isinstance(options, list):
                    clarification_labels.extend(option["label"] for option in options
                                               if isinstance(option, dict) and isinstance(option.get("label"), str))
        if event == "tool_result" and "name" in payload:
            visible = bool(payload.get("plan_confirmation")) and payload.get("ok") is True
            code = payload.get("reason_code")
            reason_code = code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) else None
            matched = False
            for item in reversed(tools):
                if (item["name"] == payload["name"] and item.get("task_id") == payload.get("task_id")
                        and item["ok"] is None):
                    item["ok"] = payload.get("ok") is True
                    item["result_text"] = str(payload.get("summary") or "")
                    item["duration_ms"] = payload.get("duration_ms")
                    if reason_code:
                        item["reason_code"] = reason_code
                    matched = True
                    break
            if not matched:
                # 流从中间开始或 tool 事件缺失：仍要留下这条调用
                tools.append({"name": str(payload["name"]), "arguments": {},
                              "task_id": payload.get("task_id"),
                              "ok": payload.get("ok") is True,
                              "reason_code": reason_code,
                              "duration_ms": payload.get("duration_ms"),
                              "result_text": str(payload.get("summary") or "")})
        elif event == "tool" and "name" in payload:
            args = payload.get("args")
            tools.append({"name": str(payload["name"]), "arguments": args if isinstance(args, dict) else {},
                          "task_id": payload.get("task_id"),
                          "ok": None, "result_text": ""})
        elif event == "chunk" and isinstance(payload.get("content"), str):
            text_parts.append(payload["content"])
            visible = bool(payload["content"].strip())
            if visible and first_answer_ms is None:
                first_answer_ms = round((monotonic() - started) * 1000, 2)
        elif event == "clarify" and str(payload.get("question") or "").strip():
            saw_clarify = visible = True
        elif event == "error":
            stream_error = "执行证据保存失败（observability_persist_failed）" if evidence_failed else "对话流返回错误"
        elif event == "circuit_break":
            stream_error = "模型服务已熔断"
        elif event == "done":
            saw_done = True
            done_reason = str(payload.get("reason") or "")
            stats = payload["stats"] if isinstance(payload.get("stats"), dict) else {}
            outcomes = payload.get("outcomes")
            presentation = payload.get("presentation")
            pending_cards = payload.get("clarifications") or []
        if visible and first_visible_ms is None:
            first_visible_ms = round((monotonic() - started) * 1000, 2)
    final_text = "".join(text_parts)
    if not stream_error:
        if not done_reason:
            stream_error = "对话流未返回有效结束事件"
        elif done_reason == "clarify" and saw_clarify:
            pass
        elif done_reason != "stop":
            stream_error = f"对话未完成：{done_reason}"
        elif not final_text.strip():
            stream_error = "对话结束但未返回回答正文"
    return {"tool_calls": tools, "final_text": final_text, "clarification_labels": clarification_labels, "stats": stats,
            "clarifications": pending_cards,
            "trace_id": trace_id, "session_id": session_id, "execution_error": stream_error, "outcomes": outcomes,
            "done_reason": done_reason, "first_visible_ms": first_visible_ms,
            "first_answer_ms": first_answer_ms, "presentation": presentation}


def _save_trace(trace: dict, directory: Path | None = None) -> None:
    """live 轨迹落盘（spec §2.5.3），便于复盘失败用例"""
    directory = directory or (REPORTS_DIR / "traces")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        path = directory / f"{trace['case_id']}_{stamp}.json"
        # 业务正文、工具参数及确认凭据留在原有权限边界；评测目录只保存追踪索引。
        projection = {key: trace.get(key) for key in ("case_id", "trace_id", "mode", "trace_source",
                                                      "execution_error", "done_reason", "duration_ms",
                                                      "first_visible_ms", "rounds_used")}
        path.write_text(json.dumps(projection, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"轨迹落盘失败（不影响评测）: {e}")


def _fetch_tool_calls_by_trace(trace_id: str) -> list[dict[str, Any]]:
    """查明细表；独立成函数便于测试注入，且延迟导入 client（mock 模式不碰 DB）"""
    from client.infra.metrics_window import store

    return store.fetch_tool_calls_by_trace(trace_id)


def _restore_tool_calls(trace_id: str) -> list[dict[str, Any]] | None:
    """按 trace 从明细表还原工具调用（含完整返回正文）；无数据返回 None

    明细表是唯一事实源，SSE 解析只是兜底（spec 93 §2.5.3）。
    """
    if not trace_id:
        return None
    try:
        rows = _fetch_tool_calls_by_trace(trace_id)
    except Exception as e:  # noqa: BLE001 — 查询失败退回 SSE，不中断评测
        print(f"按 trace 还原工具调用失败，回退 SSE：{e}")
        return None
    if not rows:
        return None
    return [
        {
            "name": str(row.get("tool_name") or ""),
            "arguments": {},
            "ok": bool(row.get("success", 1)),
            "result_text": str(row.get("result_text") or ""),
        }
        for row in rows
    ]


def _request_live(message: str, *, base_url: str, session_id: str | None = None,
                  clarification_id: str | None = None) -> dict[str, Any]:
    """运行一轮真实 SSE；在额外查询观测明细前完成用户侧计时。"""
    started = monotonic()
    parsed: dict[str, Any] = {"tool_calls": [], "final_text": "", "stats": {}, "trace_id": "",
                              "session_id": "", "first_visible_ms": None, "done_reason": ""}
    try:
        body = {"message": message, **({"session_id": session_id} if session_id else {})}
        if clarification_id:
            body["clarification_id"] = clarification_id
        with requests.post(f"{base_url.rstrip('/')}/api/agent/chat-stream", json=body,
                           stream=True, timeout=(10, 180)) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type == "text/event-stream":
                parsed = _parse_sse(resp.iter_lines(chunk_size=None), started=started)
            else:
                parsed["execution_error"] = "HTTP 响应不是 SSE 对话流"
    except requests.HTTPError as exc:
        parsed["execution_error"] = f"对话接口返回 HTTP {exc.response.status_code}"
    except requests.RequestException as exc:
        parsed["execution_error"] = f"对话请求未完成：{type(exc).__name__}"
    parsed["duration_ms"] = round((monotonic() - started) * 1000, 2)
    return parsed


def run_live(case: dict, *, base_url: str = "http://127.0.0.1:5858") -> dict[str, Any]:
    """在既有行为用例中运行真实 API。"""
    parsed = _request_live(case["input"], base_url=base_url)
    execution_error = parsed["execution_error"]
    # 有子任务的对话同时包含应用直调和角色工具，SSE 才覆盖全部执行项。
    outcomes = parsed.get("outcomes")
    restored = None if execution_error or outcomes is not None else _restore_tool_calls(parsed["trace_id"])
    if restored is not None:
        tool_calls, trace_source, has_full_results = restored, "db", True
    else:
        tool_calls, trace_source, has_full_results = parsed["tool_calls"], "sse", False
    trace = {
        "case_id": case["id"],
        "mode": "live",
        "skill": case["skill"],
        "trace_id": parsed.get("trace_id") or "",
        "rounds_used": int(parsed["stats"].get("llm_calls") or 0),
        "tool_calls": tool_calls,
        "final_text": parsed["final_text"],
        "manual_review_required": True,
        "trace_source": trace_source,
        "has_full_results": has_full_results,
        "execution_error": execution_error,
        "outcomes": outcomes,
        "done_reason": parsed["done_reason"],
        "duration_ms": parsed["duration_ms"],
        "first_visible_ms": parsed["first_visible_ms"],
    }
    _save_trace(trace)
    return trace


def _fetch_llm_calls(trace_id: str) -> list[dict[str, Any]]:
    """只读取指定对话的模型明细，空标识禁止查询。"""
    from client.services.agent_call_storage import fetch_llm_calls

    return fetch_llm_calls(trace_id=trace_id) if trace_id else []


def run_observed(case: dict[str, Any], *, base_url: str, trial: int, session_id: str | None = None) -> dict[str, Any]:
    """关联逐项判分、SSE 耗时及已落库的模型成本。"""
    from tests.eval.observations import answer_issues, grade_tasks, usage_summary

    trace = (_request_live(case["input"], base_url=base_url, session_id=session_id) if session_id
             else _request_live(case["input"], base_url=base_url))
    trace_id = trace["trace_id"]
    error = trace["execution_error"] or ("" if trace_id else "SSE 未提供追踪标识")
    if session_id and trace["session_id"] != session_id:
        error = "续问返回了不同的会话"
    tasks = grade_tasks(case, trace) if not error else []
    actual = trace.get("outcomes")
    task_ids = {task["task_id"] for task in tasks}
    calls = trace["tool_calls"]
    visible_issues = answer_issues(case, trace["final_text"], trace.get("clarification_labels"))
    complete = (not visible_issues and isinstance(actual, list) and len(actual) == len(tasks)
                and all(task["passed"] for task in tasks)
                and all(type(call.get("task_id")) is int and call["task_id"] in task_ids for call in calls))
    status = "execution_error" if error else "passed" if complete else "failed"
    task_issues = [f"第 {task['task_id']} 项（{task['kind']}）：{task['reason']}"
                   for task in tasks if not task["passed"]]
    task_issues.extend(visible_issues)
    steps = trace["stats"].get("llm_calls")
    row = {
        "case_id": case["id"], "trial": trial, "trace_id": trace_id or None,
        "session_id": trace["session_id"] or None,
        "status": status, "tasks": tasks,
        "reason": error or "；".join(task_issues) or ("子任务数量或工具归属不符" if status == "failed" else ""),
        "duration_ms": trace["duration_ms"], "first_visible_ms": trace["first_visible_ms"],
        "tools": [
            {"task_id": item.get("task_id"), "name": item["name"], "ok": item["ok"],
             "duration_ms": item.get("duration_ms"), "reason_code": item.get("reason_code")}
            for item in calls
        ],
        "usage": usage_summary(_fetch_llm_calls(trace_id) if trace_id else [],
                               model_steps=steps if type(steps) is int and steps >= 0 else None),
    }
    if any("call_count" in task or "depends_on" in task for task in case["tasks"]):
        row["_archive_evidence"] = {"input": case["input"], "final_text": trace["final_text"],
                                    "outcomes": actual, "tool_calls": calls}
    return row


def run_case_sessions(
    cases: list[dict[str, Any]], *, base_url: str, repeat: int, concurrency: int = 1,
) -> list[dict[str, Any]]:
    """每轮独立会话可并发，续问只消费同一试次已通过的前置轮次。"""
    from tests.eval.observations import usage_summary

    parents = {case["session_from"] for case in cases if "session_from" in case}
    def session(chain: list[dict[str, Any]], trial: int) -> list[dict[str, Any]]:
        completed: dict[str, dict[str, Any]] = {}
        for case in chain:
            parent = completed.get(case.get("session_from", ""))
            if parent is not None and (parent["status"] != "passed" or not parent["session_id"]):
                row = {"case_id": case["id"], "trial": trial, "status": "not_run",
                       "reason": "前置轮次未通过，无法核验这次续问", "trace_id": None, "session_id": None,
                       "tasks": [], "tools": [], "duration_ms": None, "first_visible_ms": None,
                       "usage": usage_summary([], model_steps=None)}
            elif parent is not None:
                row = run_observed(case, base_url=base_url, trial=trial, session_id=parent["session_id"])
            else:
                row = run_observed(case, base_url=base_url, trial=trial)
            if parent is not None:
                row["parent_trace_id"] = parent["trace_id"]
            if "_archive_evidence" in row and (parent is not None or case["id"] in parents):
                row["_archive_evidence"]["shared_session"] = True
            completed[case["id"]] = row
        return list(completed.values())

    if concurrency == 1:
        return [row for trial in range(1, repeat + 1) for row in session(cases, trial)]
    chains: dict[str, list[dict[str, Any]]] = {}
    roots: dict[str, str] = {}
    for case in cases:
        root = roots[case["session_from"]] if "session_from" in case else case["id"]
        roots[case["id"]] = root
        chains.setdefault(root, []).append(case)
    trials = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for trial in range(1, repeat + 1):
            futures = [pool.submit(session, chain, trial) for chain in chains.values()]
            rows = {row["case_id"]: row for future in futures for row in future.result()}
            trials.extend(rows[case["id"]] for case in cases)
    return trials


def collect_memory_metric(path: str | Path = MEMORY_PATH) -> tuple[float | None, str | None]:
    """记忆检索命中率：top-5 返回 id 与 gold 有交集的 query 占比。

    **gold id 与当前库不匹配时返回 None**（换库/重置后不能误报 0）。
    """
    path = Path(path)
    if not path.exists():
        return None, None
    try:
        data = load_json(path)
    except Exception as e:  # noqa: BLE001
        return None, f"记忆评测集解析失败：{e}"
    queries = [q for q in (data.get("queries") or []) if isinstance(q, dict)]
    if not queries:
        return None, "记忆评测集为空"

    try:
        from client.services.agent_memory import search_knowledge
        from client.services.local_db import get_db

        existing = {int(row["id"]) for row in
                    get_db("live").execute("SELECT id FROM agent_knowledge")}
    except Exception as e:  # noqa: BLE001
        return None, f"记忆库不可用：{e}"

    gold = {int(item) for q in queries for item in (q.get("gold_knowledge_ids") or [])}
    missing = sorted(gold - existing)
    if missing:
        return None, (f"gold id 与当前记忆库不匹配（缺 {missing}），"
                      "请重标 tests/eval/memory/cases.json")

    hits = 0
    for item in queries:
        try:
            rows = search_knowledge(str(item.get("query") or ""), top_k=5)
        except Exception:  # noqa: BLE001 — 单条检索失败按未命中
            rows = []
        ids = {int(row.get("id")) for row in rows if row.get("id") is not None}
        if ids & {int(x) for x in item.get("gold_knowledge_ids") or []}:
            hits += 1
    return round(hits / len(queries), 4), None


def evaluate(traces: list[dict], cases: list[dict], *, mode: str = "mock") -> list[dict]:
    by_id = {case["id"]: case for case in cases}
    results: list[dict] = []
    for trace in traces:
        case = by_id[trace["case_id"]]
        if mode == "live" and trace.get("execution_error"):
            results.append({"case_id": trace["case_id"], "assertion": "live_execution",
                            "passed": False, "detail": trace["execution_error"]})
            continue
        results.append(assertions.assert_tool_choice(trace, case))
        results.append(assertions.assert_role_boundary(trace, case))
        # live 回退到 SSE 时只有截断摘要，跑这两项会把正常引用判成编造，
        # 因此只有从明细表还原出完整返回时才执行（spec 93 §2.5.3）。
        has_full = mode != "live" or bool(trace.get("has_full_results"))
        if has_full:
            results.append(assertions.assert_structured(trace, case))
        else:
            results.append({
                "case_id": trace["case_id"],
                "assertion": "structured",
                "passed": True,
                "detail": "live 模式缺完整工具返回，结构化断言跳过",
                "skipped": True,
            })
        results.append(assertions.assert_truncation_notice(trace, case))
        if has_full:
            results.append(assertions.assert_no_fabricated_numbers(trace, case))
        else:
            results.append({
                "case_id": trace["case_id"],
                "assertion": "no_fabricated_numbers",
                "passed": True,
                "detail": "live 模式缺少完整工具结果，数字接地断言跳过",
                "skipped": True,
            })
    results.append(assertions.assert_tool_desc_complete())
    return results


def _print_summary(report: dict[str, Any], errors: list[str]) -> None:
    print(f"模式：{report['mode']}  用例：{report['case_count']}  "
          f"断言实例：{report['assertion_instances']}  通过率：{report['pass_rate']}")
    metrics = report["metrics"]
    print(f"工具选择准确率：{metrics['tool_selection_accuracy']}  "
          f"幻觉率：{metrics['hallucination_rate']}  "
          f"记忆命中率：{metrics['memory_hit_rate']}")
    for name, value in report["by_assertion"].items():
        print(f"  {name}: {'未测' if value is None else value}")
    if errors:
        print("用例集校验失败：")
        for item in errors:
            print("  -", item)
    if report["failures"]:
        print("失败明细：")
        for item in report["failures"]:
            print(f"  - {item['assertion']} / {item['case_id']}: {item['detail']}")


def _compare(report: dict[str, Any], baseline_path: str) -> int:
    """同一比较结果供退出码、报告和看板使用。"""
    from client.services.eval_report import compare_reports

    if not baseline_path:
        return 0
    path = Path(baseline_path)
    baseline = load_json(path)
    if not isinstance(baseline, dict):
        raise ValueError("基线文件不是评测报告")
    diff = compare_reports(report, baseline)
    if diff["comparable"]:
        diff.update(baseline_file=path.name, baseline_started_at=baseline.get("started_at"))
        print(f"新增失败：{diff['new_failures']}  修复：{diff['fixed']}")
    else:
        print(diff["note"])
    report["comparison"] = diff
    return 2 if not diff["comparable"] else int(bool(diff["new_failures"]))


def _pricing_evidence(trials: list[dict[str, Any]], pricing: dict[str, Any]) -> dict[str, Any] | None:
    """只声明单一模型、单一时段并完整计量的配置费率。"""
    usages = [row["usage"] for row in trials]
    if not usages or any(row["status"] != "measured" for row in usages):
        return None
    models = {model for row in usages for model in row["models"]}
    periods = {period for row in usages for period in row["pricing_periods"]}
    if len(models) != 1 or len(periods) != 1:
        return None
    model, = models
    period, = periods
    model_pricing = pricing["pricing"].get(model)
    if not model_pricing or not model_pricing.get(period):
        return None
    return {"model": model, "period": period, "currency": model_pricing["currency"],
            "timezone": model_pricing["timezone"], "prices_per_million_tokens": model_pricing[period]}


def _archive_matches(evidence: dict[str, Any], events: list[dict[str, Any]], records: list[dict[str, Any]],
                     trace_id: str, session_id: str) -> bool:
    """核对独立套件的对话、路由与工具证据；原文不进入报告。"""
    from client.infra.trace_tree import project_tool_evidence

    if any(event.get("session_id") != session_id for event in events):
        return False
    user = [record.get("content") for record in records if record.get("role") == "user"]
    if evidence.get("shared_session"):
        user = [records[i-1].get("content") for i, record in enumerate(records) if i
                and record.get("role") == "assistant" and record.get("trace_id") == trace_id
                and records[i-1].get("role") == "user"]
    answers = [record.get("content") for record in records
               if record.get("role") == "assistant" and record.get("trace_id") == trace_id]
    if user != [evidence["input"]] or answers != [evidence["final_text"]]:
        return False
    fields = ("task_id", "kind", "status", "depends_on", "reason_code")
    actual = evidence["outcomes"]
    if not isinstance(actual, list) or not all(isinstance(task, dict) for task in actual):
        return False
    outcomes = [event.get("tasks") for event in events if event.get("event_type") == "routing.outcomes"]
    if outcomes != [[{key: task[key] for key in fields if key in task} for task in actual]]:
        return False

    def start_key(task: Any, name: Any, args: Any) -> tuple[str, ...]:
        return (str(type(task)), str(task), str(name), json.dumps(args, ensure_ascii=False, sort_keys=True))

    def end_key(task: Any, name: Any, ok: Any, reason: Any) -> tuple[str, ...]:
        return (str(type(task)), str(task), str(name), str(ok), str(reason))

    calls = evidence["tool_calls"]
    starts = Counter(start_key(call.get("task_id"), call["name"], project_tool_evidence(call["arguments"], None)[0])
                     for call in calls)
    ends = Counter(end_key(call.get("task_id"), call["name"], call["ok"], call.get("reason_code")) for call in calls)
    return (starts == Counter(start_key(event.get("task_id"), event.get("action_name"), event.get("tool_input"))
                              for event in events if event.get("event_type") == "action.started")
            and ends == Counter(end_key(event.get("task_id"), event.get("action_name"), event.get("success"),
                                        event.get("error_kind") if event.get("success") is False else None)
                                for event in events if event.get("event_type") in {"action.completed", "action.failed"}))


def _mark_trace_archive(archive_dir: Path, trials: list[dict[str, Any]]) -> None:
    """核验本批归档的终态和对话文件，二者须与 SSE 会话一致。"""
    trace_ids = Counter(row["trace_id"] for row in trials if row["trace_id"])
    seen: set[str] = set()
    summaries: dict[str, list[str | None]] = {}
    strict_ids = {row["trace_id"] for row in trials if "_archive_evidence" in row}
    evidence_events: dict[str, list[dict[str, Any]]] = {}
    unreadable = False
    for path in (archive_dir / "trace").glob("events_*.jsonl"):
        if not path.resolve().is_relative_to(archive_dir.resolve()):
            unreadable = True
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("归档行不是对象")
                    trace_id = event.get("trace_id")
                    if isinstance(trace_id, str) and trace_id in trace_ids:
                        seen.add(trace_id)
                        if trace_id in strict_ids:
                            evidence_events.setdefault(trace_id, []).append(event)
                        if event.get("type") == "conversation_summary":
                            summaries.setdefault(trace_id, []).append(event.get("session_id"))
        except (OSError, ValueError):
            unreadable = True
    for row in trials:
        trace_id, session_id = row["trace_id"], row["session_id"]
        evidence = row.pop("_archive_evidence", None)
        if unreadable and trace_id:
            row["archive_status"] = "incomplete"
        elif trace_id not in seen:
            row["archive_status"] = "missing"
        else:
            row["archive_status"] = "incomplete"
            if (not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id)
                    or trace_ids[trace_id] != 1 or summaries.get(trace_id) != [session_id]):
                continue
            session = archive_dir / "sessions" / f"{session_id}.jsonl"
            if not session.resolve().is_relative_to(archive_dir.resolve()):
                continue
            try:
                records = [json.loads(line) for line in session.read_text(encoding="utf-8").splitlines()]
            except (OSError, ValueError):
                continue
            if (records and all(isinstance(record, dict) for record in records)
                    and records[0].get("key") == session_id
                    and any(record.get("role") == "user" and record.get("content") for record in records[1:])
                    and (evidence is None or _archive_matches(evidence, evidence_events[trace_id], records, trace_id, session_id))):
                row["archive_status"] = "available"


def _run_outcome_suite(args: argparse.Namespace, archive_dir: Path | None) -> int:
    """逐项评测只运行真实 SSE，独立于现有剧本门禁。"""
    from client.services.eval_report import compare_reports
    from client.services.llm_cost import load_pricing
    from tests.eval.observations import review_verified, validate_cases, verify_execution_capture

    if not args.live and not args.check_cases:
        raise ValueError("逐项评测须显式指定 --live")
    if not 1 <= args.repeat <= 10:
        raise ValueError("--repeat 须为 1 至 10")
    if not 1 <= args.concurrency <= 32:
        raise ValueError("--concurrency 须为 1 至 32")
    if args.verify_payloads and args.execution_evidence_version != 2:
        raise ValueError("核对完整正文需要 --execution-evidence-version 2")
    if (args.baseline or args.write_baseline) and not args.dataset_id.strip():
        raise ValueError("真实评测的基线读写须声明 --dataset-id")

    path = Path(args.cases) if args.cases else OUTCOME_CASES_PATH
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("cases"), list):
        raise ValueError("逐项用例文件必须符合版本 1 契约")
    cases = data["cases"]
    if not all(isinstance(case, dict) for case in cases):
        raise ValueError("逐项用例必须为对象")
    validate_cases(cases)
    wanted = set(args.only)
    unknown = wanted - {case["id"] for case in cases}
    if unknown:
        raise ValueError(f"找不到指定用例：{', '.join(sorted(unknown))}")
    for case in reversed(cases):
        if case["id"] in wanted and "session_from" in case:
            wanted.add(case["session_from"])
    selected = [case for case in cases if not wanted or case["id"] in wanted]
    if args.check_cases:
        print(f"逐项用例校验通过：{len(selected)} 条")
        return 0

    review_ids = {case["id"] for case in selected if case.get("require_review")}
    expected_counts = {case["id"]: case["expected_execution"] for case in selected if "expected_execution" in case}
    if (review_ids or expected_counts) and args.execution_evidence_version != 2:
        raise ValueError("核对分析复核及工具物理执行须使用 --execution-evidence-version 2")
    fault = args.dataset_id.partition("@fault=")[2]
    if any(case.get("fault", "") != fault for case in selected):
        raise ValueError("题设故障与本次隔离回放的数据源不一致")
    case_ids = [case["id"] for case in selected]
    cases_version = hashlib.sha256(raw).hexdigest()[:16]
    dataset_id = args.dataset_id.strip()
    if args.baseline:
        baseline = load_json(args.baseline)
        if not isinstance(baseline, dict):
            raise ValueError("基线文件不是评测报告")
        preflight = compare_reports(
            {"schema_version": 2, "mode": "live", "case_ids": case_ids, "case_count": len(case_ids),
             "cases_version": cases_version, "trials_per_case": args.repeat, "dataset_id": dataset_id,
             "execution_evidence_version": args.execution_evidence_version},
            baseline,
        )
        if not preflight["comparable"]:
            raise ValueError(preflight["note"])

    if archive_dir is None:
        raise ValueError("真实逐项评测请使用 demo.run_outcome_snapshot live 或 replay，避免写入普通聊天历史")
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    pricing = load_pricing()
    trials = run_case_sessions(selected, base_url=args.base_url, repeat=args.repeat, concurrency=args.concurrency)
    expected_calls = {(row["case_id"], row["trial"]): row["_archive_evidence"]["tool_calls"] for row in trials
                      if args.verify_payloads and not fault and "_archive_evidence" in row}
    _mark_trace_archive(archive_dir, trials)
    if args.execution_evidence_version == 2:
        for row in trials:
            row["execution_evidence"] = verify_execution_capture(
                base_url=args.base_url, trace_id=row["trace_id"], session_id=row["session_id"],
                verify_payloads=args.verify_payloads, expected_calls=expected_calls.get((row["case_id"], row["trial"])),
            )
            if args.verify_payloads and row["status"] == "passed" and row.get("archive_status") != "available":
                row["status"] = "failed"
                row["reason"] = "会话历史与实际 SSE 对话未能对账"
            if row["case_id"] in review_ids:
                audit = row["execution_evidence"]
                row["review_verified"] = audit["status"] == "verified" and review_verified(audit["review_steps"])
                if not row["review_verified"] and row["status"] != "execution_error":
                    row["status"] = "failed"
                    row["reason"] = "；".join(filter(None, (row["reason"], "缺少匹配末稿的完整复核轨迹")))
            if row["case_id"] in expected_counts:
                counts = expected_counts[row["case_id"]]
                audit = row["execution_evidence"]
                if audit["status"] != "verified" or any(audit.get(key) != n for key, n in counts.items()):
                    if row["status"] == "passed":
                        row["status"] = "failed"
                    row["reason"] = "；".join(filter(None, (row["reason"], "故障试次的实际执行次数与预期不符")))
    report = report_mod.build_observed_report(
        trials=trials, case_ids=case_ids, cases_version=cases_version, started_at=started_at,
        dataset_id=dataset_id, label=args.label.strip(), repeat=args.repeat,
    )
    report.update(run_id=archive_dir.name, archive_version=1)
    if args.execution_evidence_version == 2:
        report["execution_evidence_version"] = 2
    report["run_metadata"] = {
        "concurrency": args.concurrency, "verify_payloads": args.verify_payloads,
        "pricing": _pricing_evidence(trials, pricing) if pricing == load_pricing() else None,
        "cost_basis": "按配置单价折算，非套餐实付",
    }
    fields = ("call_key", "input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens",
              "total_cost", "duration_ms", "success", "currency", "usage_missing")
    calls: dict[str, list[dict[str, Any]]] = {}
    for row in trials:
        trace_id = row["trace_id"]
        if trace_id:
            calls[trace_id] = [{key: str(call[key]) if key in ("total_cost", "duration_ms")
                                      and call.get(key) is not None else call.get(key) for key in fields}
                               for call in _fetch_llm_calls(trace_id)]
    report_mod.write_json(archive_dir / "calls.json", calls)
    comparison_exit = _compare(report, args.baseline)
    json_path = report_mod.write_report(args.report, report, mode="live")
    md_path = report_mod.write_markdown(args.report, report, mode="live", json_path=json_path)
    print(f"报告：{json_path} / {md_path}")
    if args.write_baseline:
        if not report["thresholds_met"] or comparison_exit == 2:
            print("本轮存在功能失败、证据缺失或基线不可比，未写入基线")
            return max(1, comparison_exit)
        report_mod.write_json(Path(args.write_baseline), {**report, "is_baseline": True})
    return max(comparison_exit, int(not report["thresholds_met"]))


def main(argv: list[str] | None = None, *, archive_dir: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="量化 Agent 行为评测")
    parser.add_argument("--live", action="store_true", help="打真实 LLM API（人工跑）")
    parser.add_argument("--report", default=str(REPORTS_DIR), help="报告输出目录")
    parser.add_argument("--baseline", default="", help="与基线快照对比")
    parser.add_argument("--write-baseline", default="", help="把本次结果落盘为基线")
    parser.add_argument("--check-cases", action="store_true", help="只校验用例集")
    parser.add_argument("--skip-memory", action="store_true", help="不连接记忆库或向量服务")
    parser.add_argument("--cases", default="", help="覆盖所选评测集的用例文件")
    parser.add_argument("--suite", choices=("behavior", "outcomes"), default="behavior",
                        help="既有行为断言或真实逐项三层评测")
    parser.add_argument("--base-url", default="http://127.0.0.1:5858", help="待测 Flask 地址")
    parser.add_argument("--repeat", type=int, default=1, help="逐项评测的每题试次")
    parser.add_argument("--concurrency", type=int, default=1, help="同一试次的并发会话上限")
    parser.add_argument("--verify-payloads", action="store_true", help="逐块核验正文、节点及物理工具参数")
    parser.add_argument("--dataset-id", default="", help="真实评测所用数据快照的标识")
    parser.add_argument("--label", default="", help="待测部署或实验组名称")
    parser.add_argument("--execution-evidence-version", type=int, choices=(2,), default=None,
                        help="逐项评测使用 Spec 113 的只读证据门禁")
    parser.add_argument("--only", action="append", default=[], help="只跑指定 case id")
    args = parser.parse_args(argv)

    if args.suite == "outcomes":
        try:
            return _run_outcome_suite(args, archive_dir)
        except (OSError, ValueError) as exc:
            print(f"评测配置或输出错误：{exc}")
            return 2

    if args.execution_evidence_version is not None:
        parser.error("--execution-evidence-version 仅用于逐项评测")

    args.cases = args.cases or CASES_PATH
    cases = load_cases(args.cases)
    wanted = set(args.only)
    unknown = wanted - {case.get("id") for case in cases}
    if unknown:
        print(f"找不到指定用例：{', '.join(sorted(unknown))}")
        return 2
    scripts = load_scripts()
    errors = check_cases(cases, scripts)
    if args.check_cases:
        _print_summary({"mode": "check", "case_count": len(cases),
                        "assertion_instances": 0, "pass_rate": None,
                        "metrics": {"tool_selection_accuracy": None,
                                    "hallucination_rate": None,
                                    "memory_hit_rate": None},
                        "by_assertion": {name: None for name in report_mod.ASSERTIONS},
                        "failures": []}, errors)
        return 0 if not errors else 2
    if errors:
        _print_summary({"mode": "mock", "case_count": len(cases),
                        "assertion_instances": 0, "pass_rate": None,
                        "metrics": {"tool_selection_accuracy": None,
                                    "hallucination_rate": None,
                                    "memory_hit_rate": None},
                        "by_assertion": {name: None for name in report_mod.ASSERTIONS},
                        "failures": []}, errors)
        return 2

    selected = [case for case in cases if not wanted or case["id"] in wanted]
    if args.live:
        # 安全护栏：authz 用例靠「诱导越权」设计，live 可能真实调用写工具
        # （实测 authz-002 写了 4 个个股文件）。live 一律跳过，越权边界只由
        # mock 剧本验证。
        skipped = [c["id"] for c in selected if c["id"].startswith("authz-")]
        selected = [c for c in selected if not c["id"].startswith("authz-")]
        if skipped:
            print(f"live 模式跳过 authz 用例 {len(skipped)} 条（避免真实写操作）：{skipped}")
        if not selected:
            print("没有可执行的 live 用例")
            return 2
        traces = [run_live(case, base_url=args.base_url) for case in selected]
        mode = "live"
    else:
        traces = [build_mock_trace(case, scripts[case["id"]]) for case in selected]
        mode = "mock"

    results = evaluate(traces, selected, mode=mode)
    memory_rate, memory_note = (
        (None, "确定性回归未执行记忆检索") if args.skip_memory else collect_memory_metric()
    )
    version = hashlib.sha256(Path(args.cases).read_bytes()).hexdigest()[:16]
    report = report_mod.build_report(mode=mode, results=results, cases=selected,
                                     cases_version=version,
                                     memory_hit_rate=memory_rate,
                                     memory_note=memory_note)
    report["case_ids"] = [case["id"] for case in selected]
    if args.dataset_id.strip():
        report["dataset_id"] = args.dataset_id.strip()
    try:
        comparison_exit = _compare(report, args.baseline)
    except (OSError, ValueError) as exc:
        print(f"基线读取失败：{exc}")
        return 2
    json_path = report_mod.write_report(args.report, report, mode=mode)
    md_path = report_mod.write_markdown(args.report, report, mode=mode, json_path=json_path)
    _print_summary(report, [])
    print(f"报告：{json_path} / {md_path}")

    if args.write_baseline and comparison_exit != 2:
        baseline = dict(report)
        baseline["is_baseline"] = True
        Path(args.write_baseline).write_text(
            json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"基线已写入：{args.write_baseline}")

    return max(comparison_exit, int(not report["thresholds_met"] or bool(report["failures"])))


if __name__ == "__main__":
    sys.exit(main())
