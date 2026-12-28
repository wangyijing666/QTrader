"""评测的逐题结论与观测聚合；只消费真实 SSE 和已有模型明细。"""
from __future__ import annotations

import math
import re
from html import unescape
from itertools import permutations
from statistics import median
from time import sleep
from typing import Any

import requests

TASK_KINDS = frozenset({"quote", "market", "kline", "news", "disclosure", "web", "account", "plan", "plan_read",
                        "portfolio_review", "portfolio_guidance", "order_read", "deal_read", "analysis",
                        "sector_rotation", "morning_brief", "post_market_review", "report_index",
                        "role", "direct", "clarify", "trade_unsupported", "bar_math", "daily_bars",
                        "market_indicator", "operating_indicator", "stock_selection", "stock_move",
                        "company_event", "etf_holdings", "stock_unlock_reduction", "company_ir"})
TASK_STATUSES = frozenset({"completed", "partial", "no_data", "failed", "waiting_clarification",
                           "waiting_confirmation", "condition_unmet", "unsupported"})


def validate_cases(cases: list[dict[str, Any]]) -> None:
    """校验逐项用例；错标的与错参数不能悄悄变成无断言。"""
    ids: set[str] = set()
    consumed: set[str] = set()
    if not cases:
        raise ValueError("逐项评测没有用例")
    for case in cases:
        cid = case.get("id")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-z][a-z0-9-]*-\d{3}", cid) or cid in ids:
            raise ValueError("逐项用例 id 不合法或重复")
        if "session_from" in case:
            parent = case["session_from"]
            if not isinstance(parent, str) or parent not in ids or parent in consumed:
                raise ValueError(f"{cid} 的续问必须指向前面尚未续接的一轮")
            consumed.add(parent)
        ids.add(cid)
        if not isinstance(case.get("input"), str) or not case["input"].strip():
            raise ValueError(f"{cid} 缺少输入")
        tasks = case.get("tasks")
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 6:
            raise ValueError(f"{cid} 的子任务须为 1 至 6 项")
        groups = case.get("answer_groups", [])
        rows = case.get("answer_rows", [])
        summaries = case.get("summary_groups", [])
        forbidden = case.get("answer_forbidden", [])
        if (not all(isinstance(value, list) for value in (groups, rows, summaries, forbidden))
                or any(not isinstance(group, list) or not group for group in [*groups, *rows, *summaries])
                or any(not isinstance(term, str) or not term.strip()
                       for group in [*groups, *rows, *summaries, forbidden] for term in group)):
            raise ValueError(f"{cid} 的正文核对项需要非空文本")
        if type(case.get("unordered", False)) is not bool:
            raise ValueError(f"{cid} 的无序标记须为布尔值")
        if ("require_review" in case and (case["require_review"] is not True or len(tasks) != 1
                or not isinstance(tasks[0], dict) or tasks[0].get("kind") != "analysis")):
            raise ValueError(f"{cid} 的逐稿核验要求单独的分析任务")
        if "fault" in case or "expected_execution" in case:
            counts = case.get("expected_execution")
            fields = {"tool_executions", "tool_retries"}
            if case.get("fault") == "analysis-wrong-draft":
                fields.update({"injected_drafts", "draft_revisions"})
                if not case.get("require_review"):
                    raise ValueError(f"{cid} 的错误首稿必须核对逐稿审核顺序")
            if (not isinstance(case.get("fault"), str) or not re.fullmatch(r"[a-z][a-z0-9-]+", case["fault"])
                    or not isinstance(counts, dict) or set(counts) != fields
                    or any(type(n) is not int or n < 0 for n in counts.values())):
                raise ValueError(f"{cid} 的故障须同时声明物理执行数和重试数")
        for index, task in enumerate(tasks, 1):
            if (not isinstance(task, dict)
                    or not isinstance(task.get("kind"), str) or task["kind"] not in TASK_KINDS
                    or not isinstance(task.get("status"), str) or task["status"] not in TASK_STATUSES
                    or set(task) - {"kind", "status", "tool", "arguments", "reason_code", "call_count", "depends_on"}):
                raise ValueError(f"{cid} 的子任务断言不合法")
            tool = task.get("tool")
            if "depends_on" in task and (case.get("unordered") or type(task["depends_on"]) is not int or not 1 <= task["depends_on"] < index):
                raise ValueError(f"{cid} 的依赖须指向本轮较早的子任务")
            if "call_count" in task and (type(task["call_count"]) is not int or task["call_count"] < 0
                                         or bool(task["call_count"]) != bool(tool)):
                raise ValueError(f"{cid} 的工具次数与工具名不符")
            if ((tool is not None and (not isinstance(tool, str) or not tool.strip()))
                    or ("arguments" in task and (not tool or not isinstance(task["arguments"], dict)))
                    or ("reason_code" in task and ((tool and task["status"] != "failed")
                        or (not tool and task.get("call_count") != 0)
                        or not isinstance(task["reason_code"], str)
                        or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", task["reason_code"])))
                    or (task["status"] == "completed" and task["kind"] in
                        {"quote", "market", "kline", "news", "account"} and not tool)):
                raise ValueError(f"{cid} 的工具或参数断言不合法")


def failure_origin(code: str | None) -> str:
    """只用已知证据归因，未识别的工具错误保留未知。"""
    if code in {"tool_contract", "news_payload_invalid", "news_symbol_mismatch",
                "kline_payload_invalid", "kline_symbol_mismatch", "kline_period_mismatch",
                "quote_symbol_mismatch", "quote_price_invalid", "plan_expiry_missing", "plan_status_invalid",
                "disclosure_payload_invalid"}:
        return "tool_contract"
    if code in {"upstream_timeout", "source_timeout", "connection_error", "news_refresh_failed", "news_refresh_partial", "plan_db_read_failed",
                "kline_unavailable", "portfolio_asset_unavailable", "portfolio_positions_unavailable",
                "portfolio_summary_unavailable", "quote_unavailable", "quote_source_unavailable", "market_overview_unavailable",
                "disclosure_upstream_unavailable"}:
        return "upstream_data"
    if code in {"news_refresh_busy", "news_refresh_collecting", "tool_unavailable"}:
        return "environment"
    return "unknown"


def verify_execution_capture(
    *, base_url: str, trace_id: str | None, session_id: str | None,
    verify_payloads: bool = False, expected_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """通过 2 版只读接口核对终态与正文索引，只把摘要写进评测报告。"""
    audit: dict[str, Any] = {"record_version": 2, "status": "missing", "root_recorded": False}
    if not trace_id or not re.fullmatch(r"[0-9a-f]{32}", trace_id) or not session_id:
        return {**audit, "reason": "缺少可核对的执行或会话标识"}
    endpoint = f"{base_url.rstrip('/')}/api/local/observability/executions/{trace_id}"

    def checked(response: requests.Response) -> dict[str, Any]:
        """按接口契约使用真实数据，拒绝空响应或旧版摘要。"""
        response.raise_for_status()
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("code") != 200 or not isinstance(envelope.get("data"), dict):
            raise ValueError("执行证据响应无效")
        return envelope["data"]

    try:
        result = requests.get(endpoint, timeout=(3, 10))
        if result.status_code == 404:
            return {**audit, "reason": "执行根未归档"}
        root = checked(result)
        for pause in (0.1, 0.2, 0.4, 0.8):
            if ((root.get("record_version"), root.get("trace_id"), root.get("session_id")) != (2, trace_id, session_id)
                    or root.get("status") != "running" or root.get("evidence_state") != "recording"):
                break
            sleep(pause)
            root = checked(requests.get(endpoint, timeout=(3, 10)))
        if (root.get("record_version"), root.get("trace_id"), root.get("session_id")) != (2, trace_id, session_id):
            return {**audit, "status": "incomplete", "reason": "记录版本、执行标识或会话无法核对"}
        audit.update(root_recorded=True, evidence_state=root.get("evidence_state"), execution_status=root.get("status"))
        if (root.get("status") not in {"succeeded", "failed", "cancelled", "interrupted"}
                or root.get("evidence_state") != "complete" or root.get("missing") != []):
            return {**audit, "status": "incomplete", "reason": "执行尚未终结或存有归档缺口"}

        sequence = count = 0
        events: list[dict[str, Any]] = []
        review_steps: list[str] = []
        physical_reads = retries = routing_repairs = injected_drafts = 0
        terminal = None
        while True:
            page = checked(requests.get(f"{endpoint}/events", params={"limit": 500, "after_seq": sequence}, timeout=(3, 10)))
            entries = page["items"]
            if not isinstance(entries, list):
                raise ValueError("事件页无效")
            for entry in entries:
                if (not isinstance(entry, dict) or entry.get("trace_id") != trace_id
                        or type(entry.get("seq")) is not int or entry["seq"] <= sequence or terminal is not None):
                    raise ValueError("事件标识、顺序或终态不一致")
                event_type = entry["event_type"]
                label = entry.get("payload_label")
                if event_type == "span.started" and label == "actual_tool_arguments":
                    physical_reads += 1
                elif event_type == "tool.retry":
                    retries += 1
                elif event_type == "routing.repair_requested":
                    routing_repairs += 1
                elif event_type == "evaluation.fault_injected" and entry["data"].get("fault") == "analysis-wrong-draft":
                    injected_drafts += 1
                elif event_type == "analysis.revision_requested":
                    review_steps.append("revision")
                elif event_type == "span.finished" and label in {"analysis_response", "analysis_audit_result"} and entry.get("payload_id"):
                    review_steps.append("audit" if label == "analysis_audit_result" else "draft")
                if (count == 0) != (event_type == "trace.started"):
                    raise ValueError("执行起始记录缺失或重复")
                if entry.get("payload_id") and (entry.get("capture_complete") not in (True, 1) or entry.get("expired_at")):
                    return {**audit, "status": "incomplete", "reason": "正文索引不完整或已过期"}
                count += 1
                if verify_payloads:
                    events.append(entry)
                sequence = entry["seq"]
                if event_type == "trace.finished":
                    terminal = entry["data"]
                    if not isinstance(terminal, dict):
                        raise ValueError("执行终态无效")
            cursor = page["next_after_seq"]
            if cursor is None:
                break
            if not entries or cursor != sequence:
                raise ValueError("事件游标没有推进")
        if (terminal is None
                or any(terminal.get(key) != root.get(key) for key in ("status", "evidence_state", "outcome"))):
            return {**audit, "status": "incomplete", "reason": "事件终态与执行记录不一致"}
        details: dict[str, Any] = {}
        if verify_payloads:
            from tests.eval.execution_readback import verify_details

            def fetch(path: str, **params: Any) -> dict[str, Any]:
                return checked(requests.get(f"{endpoint}/{path}", params=params, timeout=(3, 10)))

            try:
                details = verify_details(root, events, fetch, expected_calls)
            except ValueError as error:
                return {**audit, "status": "incomplete", "reason": f"逐块回查失败（{error}）"}
        return {**audit, **details, "status": "verified", "event_count": count, "review_steps": review_steps,
                "tool_executions": physical_reads, "tool_retries": retries, "routing_repairs": routing_repairs,
                "injected_drafts": injected_drafts, "draft_revisions": review_steps.count("revision")}
    except requests.RequestException as error:
        return {**audit, "status": "unavailable", "reason": f"执行证据查询失败（{type(error).__name__}）"}
    except (ValueError, KeyError, TypeError):
        return {**audit, "status": "incomplete", "reason": "执行事件或正文索引无法核验"}


def review_verified(steps: list[str]) -> bool:
    """只接受逐稿审查，并且至多修订一次的归档事件顺序。"""
    return steps in (["draft", "audit"], ["draft", "audit", "revision", "draft", "audit"])


def answer_issues(case: dict[str, Any], text: str, clarification_labels: list[str] | None = None) -> list[str]:
    """核对可见正文里的事实锚点，数字必须整值匹配，近义表述按组任选。"""
    # 只读用户看到的第一段正文。数据行、后置解读和澄清按钮都不能冒充首段结论。
    lead = ""
    if case.get("summary_groups"):
        for paragraph in re.split(r"\n\s*\n", unescape(text).strip()):
            body = re.sub(r"(?m)^(?:#{1,6}\s+[^\n]+|\*\*[^\n]+\*\*)\s*$", "", paragraph).strip()
            if body:
                lead = re.split(r"(?m)^\s*(?:[-*]\s|\||\d+[.)]\s)", body, maxsplit=1)[0]
                break
    if clarification_labels and any(task["status"] == "waiting_clarification" for task in case.get("tasks", [])):
        text = "\n".join((text, *clarification_labels))
    visible = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", unescape(text))

    def present(term: str, scope: str = visible) -> bool:
        if re.fullmatch(r"-?\d+(?:\.\d+)?", term):
            return re.search(r"(?<![\d.+\-])" + re.escape(term) + r"(?![\d.])", scope) is not None
        return term.casefold() in scope.casefold()

    issues = ["正文缺少 " + " / ".join(group) for group in case.get("answer_groups", []) if not any(map(present, group))]
    issues.extend("首段缺少结论 " + " / ".join(group) for group in case.get("summary_groups", [])
                  if not any(present(term, lead) for term in group))
    lines = re.split(r"[\r\n。；]", visible)
    issues.extend("同一行未核对到 " + "、".join(row) for row in case.get("answer_rows", [])
                  if not any(all(present(term, line) for term in row) for line in lines))
    issues.extend("正文出现禁用断言 " + term for term in case.get("answer_forbidden", []) if present(term))
    return issues


def grade_tasks(case: dict[str, Any], trace: dict[str, Any]) -> list[dict[str, Any]]:
    """独立子项按一一配对核验，存在依赖时保留题设顺序。"""
    expected = case["tasks"]
    if not case.get("unordered") or len(expected) < 2:
        return _grade_order(expected, trace)
    return max((_grade_order(order, trace) for order in permutations(expected)),
               key=lambda grades: sum(item["passed"] for item in grades))


def _match_arguments(expected: Any, actual: Any, field: str = "") -> bool:
    """检查证券与分组顺序，允许同一调用返回更多已请求的指标。"""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(key in actual and _match_arguments(value, actual[key], key)
                                                for key, value in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        if field == "metrics":
            return all(metric in actual for metric in expected)
        return len(actual) == len(expected) and all(_match_arguments(left, right) for left, right in zip(expected, actual))
    return actual == expected


def _grade_order(tasks: list[dict[str, Any]] | tuple[dict[str, Any], ...], trace: dict[str, Any]) -> list[dict[str, Any]]:
    """核对真实任务编号、工具和状态；预期故障需要对应工具确实失败。"""
    outcomes = trace.get("outcomes")
    actual = outcomes if isinstance(outcomes, list) else []
    calls = trace["tool_calls"]
    grades: list[dict[str, Any]] = []
    for index, expected in enumerate(tasks, 1):
        outcome = actual[index - 1] if index <= len(actual) else {}
        if not isinstance(outcome, dict):
            outcome = {}
        status = outcome.get("status")
        kind = outcome.get("kind")
        task_calls = [call for call in calls if call.get("task_id") == index]
        tool = expected.get("tool")
        arguments = expected.get("arguments") or {}
        reason_code = expected.get("reason_code")
        expected_ok = expected["status"] != "failed"
        failed_call = next((call for call in task_calls if call.get("ok") is False), None)
        origin = "unknown"
        if type(outcome.get("task_id")) is not int or outcome["task_id"] != index or kind != expected["kind"]:
            reason = "缺少对应子任务或顺序错误"
            origin = "routing"
        elif status != expected["status"]:
            reason = "子任务状态不符"
            origin = failure_origin(failed_call.get("reason_code")) if failed_call else "unknown"
        elif "depends_on" in expected and (type(outcome.get("depends_on")) is not int
                                          or outcome["depends_on"] != expected["depends_on"]):
            reason = "条件依赖未关联到预期子任务"
            origin = "routing"
        elif "call_count" in expected and len(task_calls) != expected["call_count"]:
            reason = f"工具调用次数不符：预期 {expected['call_count']}，实际 {len(task_calls)}"
        elif not tool and reason_code and outcome.get("reason_code") != reason_code:
            reason = "未执行的原因与预期不符"
        elif any(call["name"] != tool for call in task_calls):
            reason = "该子任务执行了未预期的工具"
            origin = "routing"
        elif tool and not (all if "call_count" in expected else any)(
            call["name"] == tool and call["ok"] is expected_ok
            and (reason_code is None or call.get("reason_code") == reason_code)
            and _match_arguments(arguments, call["arguments"])
            for call in task_calls
        ):
            reason = ("没有同一子任务的成功工具证据，或参数不符" if expected_ok else
                      "没有同一子任务的工具失败证据，或参数、故障类型不符")
        else:
            reason = ""
        grades.append({"task_id": index, "kind": expected["kind"], "expected_status": expected["status"],
                       "actual_status": status if isinstance(status, str) and status in TASK_STATUSES else None,
                       "passed": not reason, "reason": reason, "failure_origin": origin if reason else None})
    return grades


def usage_summary(rows: list[dict[str, Any]], *, model_steps: int | None) -> dict[str, Any]:
    """汇总已采集的模型调用；单价、用量或阶段覆盖缺失时保留未知。"""
    no_model = model_steps == 0 and not rows
    priced = [row for row in rows if row.get("total_cost") is not None and row.get("currency")]
    currencies = {str(row["currency"]) for row in priced}
    with_usage = [row for row in rows if not row.get("usage_missing")
                  and row.get("input_tokens") is not None and row.get("output_tokens") is not None]
    covered = bool(rows) and model_steps is not None and len(rows) >= model_steps
    complete = covered and len(with_usage) == len(rows)
    all_priced = complete and len(priced) == len(rows) and len(currencies) == 1
    return {
        "model_steps": model_steps,
        "llm_calls": len(rows) if rows or no_model else None,
        "usage_calls": len(with_usage),
        "priced_calls": len(priced),
        "pricing_statuses": sorted({str(row["pricing_status"]) for row in rows if row.get("pricing_status")}),
        "pricing_periods": sorted({str(row["period"]) for row in rows if row.get("period")}),
        "models": sorted({str(row["model"]) for row in rows if row.get("model")}),
        "input_tokens": sum(int(row["input_tokens"]) for row in with_usage) if complete or no_model else None,
        "output_tokens": sum(int(row["output_tokens"]) for row in with_usage) if complete or no_model else None,
        "cached_tokens": (sum(int(row["cached_tokens"]) for row in with_usage)
                          if no_model or (complete and all(row.get("cached_tokens") is not None for row in with_usage))
                          else None),
        "cost": round(sum(float(row["total_cost"]) for row in priced), 10) if all_priced or no_model else None,
        "currency": next(iter(currencies)) if all_priced else None,
        "status": ("no_model" if no_model else "missing" if not rows else "partial" if not complete
                   else "unpriced" if not all_priced else "measured"),
    }


def _latencies(samples: list[dict[str, Any]], key: str) -> dict[str, Any]:
    """小样本报告中位数和最大值，至少二十个样本再展示 P95。"""
    values = sorted(float(row[key]) for row in samples if row.get(key) is not None)
    return {"count": len(values), "p50": round(median(values), 2) if values else None,
            "p95": values[math.ceil(len(values) * 0.95) - 1] if len(values) >= 20 else None,
            "max": values[-1] if values else None}


def summarize(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """按试次聚合三层指标；失败试次成本入分子，环境错误不算通过。"""
    passed = sum(row["status"] == "passed" for row in samples)
    failed = sum(row["status"] == "failed" for row in samples)
    not_run = sum(row["status"] == "not_run" for row in samples)
    execution_errors = len(samples) - passed - failed - not_run
    by_case: dict[str, list[bool]] = {}
    for row in samples:
        by_case.setdefault(row["case_id"], []).append(row["status"] == "passed")
    tasks = [task for row in samples for task in row["tasks"]]
    completed = [row for row in samples if row["status"] in {"passed", "failed"}]
    no_model = sum(row["usage"]["status"] == "no_model" for row in samples)
    priced = [row["usage"] for row in samples if row["usage"]["cost"] is not None and row["usage"]["currency"]]
    currencies = {row["currency"] for row in priced}
    comparable = bool(samples) and len(priced) + no_model == len(samples) and len(currencies) <= 1
    cost = round(sum(row["cost"] for row in priced), 10) if comparable else None
    return {
        "function": {
            "trial_count": len(samples), "passed": passed, "failed": failed,
            "execution_errors": execution_errors,
            "not_run": not_run,
            "trial_pass_rate": round(passed / len(samples), 4) if samples else None,
            "task_count": len(tasks),
            "task_pass_rate": round(sum(task["passed"] for task in tasks) / len(tasks), 4) if tasks else None,
            "all_trials_pass_rate": (round(sum(map(all, by_case.values())) / len(by_case), 4)
                                     if by_case else None),
        },
        "performance": {
            "duration_ms": _latencies(completed, "duration_ms"),
            "first_visible_ms": _latencies(completed, "first_visible_ms"),
        },
        "cost": {
            "priced_trials": len(priced), "no_model_trials": no_model, "total": cost,
            "per_passed": round(cost / passed, 10) if cost is not None and passed else None,
            "currency": next(iter(currencies)) if comparable and currencies else None,
        },
    }
