"""评测报告：聚合、落盘、基线对比（spec 93 §2.6）

**纪律**：

- `pass_rate` 只统计**未跳过**的行为断言实例；live 执行失败单独记入失败清单；
- 某类断言没有实例时 `by_assertion` 写 `None`，不写 0（「没测」不是「全错」）；
- `memory_hit_rate` 未测时为 `None`，不填 0 或估算值；
- `failures` 按 `(assertion, case_id)` 排序，保证两次运行 JSON diff 稳定。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from tests.eval import assertions

SCHEMA_VERSION = 1

#: 6 类断言的固定顺序（报告列顺序不随运行变化）
ASSERTIONS = assertions.ASSERTION_NAMES

#: 需要全过的断言（任一失败即 thresholds_met=False）
MUST_PASS = ("role_boundary", "structured", "truncation_notice", "tool_desc_complete")

THRESHOLDS = {
    "tool_selection_accuracy": 0.70,
    "memory_hit_rate": 0.80,
    "hallucination_rate": 0.10,
}

MANUAL_REVIEW_NOTE = "主观质量（计划可读性等）规则断言测不了，需人工抽检"


def _rate(values: Iterable[bool]) -> float | None:
    items = list(values)
    if not items:
        return None
    return round(sum(1 for item in items if item) / len(items), 4)


def build_report(*, mode: str, results: list[dict], cases: list[dict],
                 started_at: str | None = None,
                 cases_version: str = "",
                 memory_hit_rate: float | None = None,
                 memory_note: str | None = None) -> dict[str, Any]:
    """把断言结果聚合成报告载荷"""
    started_at = started_at or datetime.now().astimezone().isoformat(timespec="seconds")
    evaluated = [r for r in results if not r.get("skipped")
                 and r["assertion"] != "live_execution"]
    by_assertion: dict[str, float | None] = {}
    for name in ASSERTIONS:
        by_assertion[name] = _rate(
            r["passed"] for r in evaluated if r.get("assertion") == name)

    tool_select_ids = {c["id"] for c in cases if c["id"].startswith("tool-select-")}
    tool_select = [r for r in evaluated
                   if r.get("assertion") == "tool_choice"
                   and r.get("case_id") in tool_select_ids]
    checked = sum(int(r.get("checked") or 0) for r in evaluated
                  if r.get("assertion") == "no_fabricated_numbers")
    offenders = sum(int(r.get("offenders") or 0) for r in evaluated
                    if r.get("assertion") == "no_fabricated_numbers")

    metrics = {
        "tool_selection_accuracy": _rate(r["passed"] for r in tool_select),
        "memory_hit_rate": memory_hit_rate,
        "hallucination_rate": (round(offenders / checked, 4) if checked else None),
    }

    failures = [
        {"case_id": r.get("case_id", ""), "assertion": r["assertion"],
         "detail": r.get("detail", "")}
        for r in results if not r.get("skipped") and not r["passed"]
    ]
    failures.sort(key=lambda item: (item["assertion"], item["case_id"]))

    thresholds_met = not any(item["assertion"] == "live_execution" for item in failures)
    for name in MUST_PASS:
        if by_assertion.get(name) not in (None, 1.0):
            thresholds_met = False
    accuracy = metrics["tool_selection_accuracy"]
    if accuracy is not None and accuracy < THRESHOLDS["tool_selection_accuracy"]:
        thresholds_met = False
    if memory_hit_rate is not None and memory_hit_rate < THRESHOLDS["memory_hit_rate"]:
        thresholds_met = False
    hallucination = metrics["hallucination_rate"]
    if hallucination is not None and hallucination > THRESHOLDS["hallucination_rate"]:
        thresholds_met = False

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "started_at": started_at,
        "cases_version": cases_version,
        "case_count": len(cases),
        "assertion_instances": len(evaluated),
        "pass_rate": _rate(r["passed"] for r in evaluated),
        "by_assertion": by_assertion,
        "metrics": metrics,
        "thresholds": dict(THRESHOLDS),
        "thresholds_met": bool(thresholds_met),
        "manual_review_required": True,
        "note": memory_note,
        "failures": failures,
    }


def write_report(directory: str | Path, report: dict[str, Any],
                 *, mode: str = "mock") -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    suffix = "_live" if mode == "live" else ""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    run_suffix = f"_{report['run_id']}" if report.get("run_id") else ""
    path = directory / f"eval_{stamp}{suffix}{run_suffix}.json"
    write_json(path, report)
    return path


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子发布报告，避免看板读到写了一半的 JSON。"""
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                             encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def build_observed_report(*, trials: list[dict[str, Any]], case_ids: list[str], cases_version: str,
                          started_at: str, dataset_id: str, label: str, repeat: int) -> dict[str, Any]:
    """生成三层报告，历史断言通过率字段保留给原行为评测。"""
    from tests.eval.observations import summarize, usage_summary

    expected = [(case_id, trial) for trial in range(1, repeat + 1) for case_id in case_ids]
    by_trial = {(row["case_id"], row["trial"]): row for row in trials}
    if len(by_trial) != len(trials) or set(by_trial) - set(expected):
        raise ValueError("试次标识重复或超出计划")
    trials = [by_trial.get((case_id, trial)) or {
        "case_id": case_id, "trial": trial, "status": "not_run", "reason": "计划试次未执行",
        "trace_id": None, "session_id": None, "archive_status": "missing", "tasks": [], "tools": [],
        "duration_ms": None, "first_visible_ms": None, "usage": usage_summary([], model_steps=None),
    } for case_id, trial in expected]

    failures: dict[tuple[str, str], dict[str, str]] = {}
    for row in trials:
        case_id = row["case_id"]
        if row["status"] != "passed":
            assertion = "task_outcome" if row["status"] == "failed" else "live_execution"
            failures.setdefault((case_id, assertion), {"case_id": case_id, "assertion": assertion,
                                                       "detail": row["reason"]})
        evidence = row.get("execution_evidence")
        available = evidence["status"] == "verified" if evidence is not None else row.get("archive_status") == "available"
        if row["status"] != "not_run" and not available:
            failures.setdefault((case_id, "observability"), {
                "case_id": case_id, "assertion": "observability",
                "detail": evidence.get("reason") if evidence is not None else "归档缺失或终态无法核验",
            })
    observations = summarize(trials)
    return {
        "schema_version": 2, "mode": "live", "run_id": uuid4().hex, "started_at": started_at,
        "label": label, "dataset_id": dataset_id or None, "cases_version": cases_version,
        "case_ids": case_ids, "case_count": len(case_ids), "trials_per_case": repeat,
        "thresholds_met": bool(trials) and not failures,
        "manual_review_required": True, "failures": list(failures.values()),
        "observations": observations, "trials": trials,
    }


def render_markdown(report: dict[str, Any]) -> str:
    if report.get("schema_version") == 2:
        observations = report["observations"]
        function, performance, cost = (observations[key] for key in ("function", "performance", "cost"))
        lines = [
            "# Agent 逐项评测报告",
            "",
            f"- 运行：`{report['run_id']}`",
            f"- 整题通过：{function['passed']}/{function['trial_count']}；执行异常：{function['execution_errors']}；"
            f"未执行：{function.get('not_run', 0)}",
            f"- 自动门禁：{'通过' if report.get('thresholds_met') else '未通过'}；人工复核：待记录",
            f"- 子任务通过率：{function['task_pass_rate']}；全试次通过率：{function['all_trials_pass_rate']}",
            f"- 首个可见正文或卡片 P50：{performance['first_visible_ms']['p50']} ms",
            f"- 整轮耗时 P50：{performance['duration_ms']['p50']} ms",
            f"- 费用完整试次：{cost['priced_trials']}/{function['trial_count']}；"
            f"未调用模型：{cost.get('no_model_trials', 0)}",
            f"- 可计量模型总费用：{cost['total']} {cost['currency'] or ''}",
            f"- 每个通过试次模型费用：{cost['per_passed']} {cost['currency'] or ''}",
            "",
            "| 用例 | 试次 | 功能结论 | 首次可见 (ms) | 整轮 (ms) | 用量状态 | Trace |",
            "|---|---:|---|---:|---:|---|---|",
        ]
        for row in report["trials"]:
            trace = row["trace_id"] or "未采集"
            evidence = row.get("execution_evidence")
            if evidence is not None:
                trace += "（执行证据已核验）" if evidence.get("status") == "verified" else "（执行证据待核对）"
            elif row.get("archive_status") == "missing":
                trace += "（归档缺失）"
            elif row.get("archive_status") == "incomplete":
                trace += "（归档不完整）"
            lines.append(f"| {row['case_id']} | {row['trial']} | {row['status']} | {row['first_visible_ms']} | "
                         f"{row['duration_ms']} | "
                         f"{'未调用模型' if row['usage']['status'] == 'no_model' else row['usage']['status']} | {trace} |")
        failures = [row for row in report["trials"] if row["status"] != "passed"
                    or (row["execution_evidence"].get("status") != "verified" if "execution_evidence" in row
                        else row.get("archive_status") not in (None, "available"))]
        if failures:
            lines.extend(["", "## 未通过试次", ""])
            for row in failures:
                origins = sorted({task.get("failure_origin") or "unknown"
                                  for task in row["tasks"] if not task["passed"]})
                if row["status"] == "execution_error":
                    origins.append("environment" if not row.get("trace_id") else "unknown")
                evidence = row.get("execution_evidence")
                if (evidence.get("status") != "verified" if evidence is not None
                        else row.get("archive_status") in ("missing", "incomplete")):
                    origins.append("observability")
                reason = row.get("reason") or (evidence or {}).get("reason") or "归档缺失或终态无法核验"
                lines.append(f"- {row['case_id']} / {row['trial']}：{reason}。归因：{', '.join(origins) or 'unknown'}。")
        if report.get("comparison"):
            diff = report["comparison"]
            lines.extend(["", f"基线：{diff.get('note') or diff.get('baseline_file')}",
                          f"新增失败：{diff['new_failures']}；修复：{diff['fixed']}",
                          f"指标差值（本次减基线）：{diff.get('deltas') or '不可比'}"])
            for key, label in (("function", "功能"), ("performance", "性能"), ("cost", "费用")):
                if reason := (diff.get("observation_limits") or {}).get(key):
                    lines.append(f"- {label}不可比：{reason}")
        return "\n".join(lines) + "\n"

    lines = [
        f"# Agent 行为评测报告（模式：{report.get('mode', '')}）",
        "",
        f"- 用例数：{report.get('case_count', 0)}",
        f"- 断言实例：{report.get('assertion_instances', 0)}",
        f"- 通过率：{report.get('pass_rate')}",
        f"- 阈值达标：{'是' if report.get('thresholds_met') else '否'}",
        "",
        "## 三指标",
        "",
        "| 指标 | 值 | 阈值 |",
        "|---|---|---|",
    ]
    metrics = report.get("metrics") or {}
    thresholds = report.get("thresholds") or {}
    for key in ("tool_selection_accuracy", "memory_hit_rate", "hallucination_rate"):
        value = metrics.get(key)
        shown = "待接入" if value is None else value
        lines.append(f"| {key} | {shown} | {thresholds.get(key)} |")

    if report.get("note"):
        lines += ["", f"> 注：{report['note']}"]

    lines += ["", "## 六类断言", "", "| 断言 | 通过率 |", "|---|---|"]
    for name in ASSERTIONS:
        value = (report.get("by_assertion") or {}).get(name)
        lines.append(f"| {name} | {'未测' if value is None else value} |")

    failures = report.get("failures") or []
    lines += ["", "## 失败明细", ""]
    if failures:
        for item in failures:
            lines.append(f"- **{item['assertion']}** / {item['case_id']}：{item['detail']}")
    else:
        lines.append("无")

    lines += ["", "---", "", MANUAL_REVIEW_NOTE]
    return "\n".join(lines) + "\n"


def write_markdown(directory: str | Path, report: dict[str, Any],
                   *, mode: str = "mock", json_path: Path | None = None) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    suffix = "_live" if mode == "live" else ""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    path = json_path.with_suffix(".md") if json_path is not None else directory / f"eval_{stamp}{suffix}.md"
    path.write_text(render_markdown(report), encoding="utf-8")
    return path


__all__ = [
    "SCHEMA_VERSION", "ASSERTIONS", "THRESHOLDS", "MANUAL_REVIEW_NOTE",
    "build_report", "write_report", "render_markdown", "write_markdown",
]
