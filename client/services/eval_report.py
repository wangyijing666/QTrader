"""评测报告读取（spec 93 §2.6 的前端数据源）

评测在命令行跑，产物落在 `tests/eval/reports/`。本模块只做**只读聚合**：

- 取最新一份 `eval_*.json`（排除基线）；
- 与 `eval_baseline.json` 求失败集差集，标出新增失败 / 已修复；
- 没有报告时返回 `available: false`，**不编造 0 分**。

**安全**：报告目录写死为仓库内路径，不接受外部传入。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REPORTS_DIR = Path(__file__).resolve().parents[2] / "tests" / "eval" / "reports"
BASELINE_NAME = "eval_baseline.json"
_REPORT_NAME = re.compile(r"eval_[A-Za-z0-9_-]+\.json")
_ARCHIVE_ID = re.compile(r"[a-f0-9]{32}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning("[EVAL_REPORT] 读取报告失败(%s): %s", path.name, e)
        return None
    return data if isinstance(data, dict) else None


def _within(directory: Path, path: Path) -> bool:
    """报告及关联归档只能读取配置目录下的文件。"""
    return path.resolve().is_relative_to(directory.resolve())


def _in_dashboard_scope(report: dict[str, Any], since: datetime | None) -> bool:
    """清除后只列出从统计起点开始的评测；无有效开始时间的旧档仍保留。"""
    if since is None:
        return True
    started_at = report.get("started_at")
    if not isinstance(started_at, str):
        return False
    try:
        return datetime.fromisoformat(started_at).timestamp() >= since.timestamp()
    except ValueError:
        return False


def _report_files(directory: Path, since: datetime | None = None) -> Iterator[tuple[Path, dict[str, Any]]]:
    for path in sorted(directory.glob("eval_*.json"), reverse=True):
        report = _select_report(directory, path.name)
        if report is not None and _in_dashboard_scope(report[1], since):
            yield report


def _select_report(directory: Path, name: str) -> tuple[Path, dict[str, Any]] | None:
    if name == BASELINE_NAME or not _REPORT_NAME.fullmatch(name):
        return None
    path = directory / name
    if not _within(directory, path) or not path.is_file():
        return None
    data = _read_json(path)
    return (path, data) if data is not None and not data.get("is_baseline") else None


def latest_report(directory: Path | None = None, *, since: datetime | None = None) -> tuple[Path, dict[str, Any]] | None:
    """最新一份评测报告（不含基线）。"""
    return next(_report_files(directory or REPORTS_DIR, since), None)


def report_history(*, offset: int, limit: int, directory: Path | None = None,
                   since: datetime | None = None) -> dict[str, Any]:
    """按报告倒序分页，只返回历史列表所需的摘要。"""
    from itertools import islice

    selected = list(islice(_report_files(directory or REPORTS_DIR, since), offset, offset + limit + 1))
    return {"offset": offset, "limit": limit, "has_more": len(selected) > limit,
            "reports": [{"report_file": path.name, "mode": report.get("mode"),
                         "started_at": report.get("started_at"), "label": report.get("label"),
                         "case_count": report.get("case_count", 0)}
                        for path, report in selected[:limit]]}


def _legacy_file(directory: Path, value: Any) -> Path | None:
    """旧报告路径固定为项目内评测目录，不接受绝对路径或上级目录。"""
    if not isinstance(value, str):
        return None
    parts = Path(value).parts
    if len(parts) != 4 or parts[:3] != ("tests", "eval", "reports") or parts[3] == "..":
        return None
    path = directory / parts[3]
    return path if _within(directory, path) and path.is_file() else None


def archived_trial(report_file: str, trace_id: str, *, directory: Path | None = None) -> dict[str, Any] | None:
    """按报告与试次读取独立归档；不从生产追踪或聊天目录补数据。"""
    from client.infra.trace_tree import build_tree

    root = directory or REPORTS_DIR
    found = _select_report(root, report_file)
    if found is None or not _SESSION_ID.fullmatch(trace_id):
        return None
    _, report = found
    trial = next((row for row in report.get("trials", []) if row.get("trace_id") == trace_id), None)
    if trial is None:
        return None

    messages: list[dict[str, str]] = []
    calls: list[dict[str, Any]] = []
    trace_files: list[Path] = []
    run_id = report.get("run_id") or ""
    if report.get("archive_version") == 1 and _ARCHIVE_ID.fullmatch(run_id):
        archive = root / "archives" / run_id
        trace_files = sorted((archive / "trace").glob("events_*.jsonl"))
        call_path = archive / "calls.json"
        if _within(root, call_path) and call_path.is_file():
            calls = (_read_json(call_path) or {}).get(trace_id, [])
        session_id = trial.get("session_id") or ""
        if _SESSION_ID.fullmatch(session_id):
            session_path = archive / "sessions" / f"{session_id}.jsonl"
            if _within(root, session_path) and session_path.is_file():
                with session_path.open(encoding="utf-8") as stream:
                    next(stream, None)
                    for line in stream:
                        row = json.loads(line)
                        if row.get("role") in ("user", "assistant") and isinstance(row.get("content"), str) and row["content"].strip():
                            messages.append({"role": row["role"], "content": row["content"]})
    else:
        metadata = report.get("run_metadata") or report.get("baseline_metadata") or {}
        trace_file = _legacy_file(root, metadata.get("trace_path"))
        audit_file = _legacy_file(root, metadata.get("audit_path"))
        if trace_file is not None:
            trace_files = [trace_file]
        if audit_file is not None:
            ledger = _read_json(audit_file) or {}
            if ledger.get("run_id") == run_id:
                calls = [row["call"] for row in ledger.get("trials", [])
                         if row.get("trace_id") == trace_id and isinstance(row.get("call"), dict)]

    events = []
    for path in trace_files:
        if _within(root, path):
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    row = json.loads(line)
                    if row.get("trace_id") == trace_id:
                        events.append(row)
    events.sort(key=lambda row: row.get("ts") or 0)
    summary = next((row for row in events if row.get("type") == "conversation_summary"), None)
    trace = {"trace_id": trace_id, "event_count": len(events), "summary": summary, "events": events}
    return {"trace": trace, "tree": build_tree(trace_id, events=events, llm_calls=calls),
            "messages": messages}


def _failure_keys(report: dict[str, Any]) -> set[tuple[str, str]]:
    return {(str(item.get("assertion") or ""), str(item.get("case_id") or ""))
            for item in report.get("failures") or [] if isinstance(item, dict)}


def compare_reports(report: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """只在同一评测契约、同一批用例及数据集下比较失败。"""
    mismatch = {
        "mode": "评测模式",
        "schema_version": "报告版本",
        "cases_version": "用例集版本",
        "case_ids": "所选用例",
        "case_count": "用例数量",
        "trials_per_case": "重复次数",
        "dataset_id": "数据快照",
        "execution_evidence_version": "执行证据版本",
    }
    fields = [label for field, label in mismatch.items() if report.get(field) != baseline.get(field)]
    if not report.get("cases_version") and not fields:
        fields.append("用例集版本未记录")
    if report.get("mode") == "live" and not report.get("dataset_id"):
        fields.append("未声明相同数据快照")
    if fields:
        return {"comparable": False, "note": "基线不可比：" + "、".join(fields),
                "new_failures": [], "fixed": []}

    current = _failure_keys(report)
    previous = _failure_keys(baseline)
    # 未执行、环境异常或缺少归档都无法证明原失败已修复。
    blocked = {case_id for assertion, case_id in current if assertion in {"live_execution", "observability"}}
    fixed = [key for key in sorted(previous - current) if key[1] not in blocked]
    result = {"comparable": True, "note": None,
              "new_failures": sorted(current - previous), "fixed": fixed}
    observed, previous_observed = report.get("observations"), baseline.get("observations")
    if isinstance(observed, dict) and isinstance(previous_observed, dict):
        result["deltas"], result["observation_limits"] = _compare_observations(
            report, baseline, observed, previous_observed)
    return result


def _observed_dimension(report: dict[str, Any], key: str) -> frozenset[str]:
    """任何试次缺少该维度时，不能用其他试次推断整轮口径。"""
    trials = report.get("trials") or []
    dimensions = [row.get("usage", {}).get(key) or [] for row in trials]
    if not dimensions or not all(dimensions):
        return frozenset()
    return frozenset(value for values in dimensions for value in values)


def _rate_signature(pricing: dict[str, Any]) -> tuple[Any, ...] | None:
    """归一化报告中的实际费率口径，数字与数字字符串等价。"""
    rates = pricing.get("prices_per_million_tokens")
    if not isinstance(rates, dict):
        return None
    try:
        return (pricing["model"], pricing["period"], pricing["currency"], pricing["timezone"],
                *(Decimal(str(rates[key])) for key in ("cache_hit", "cache_miss", "output")))
    except (KeyError, InvalidOperation):
        return None


def _compare_observations(report: dict[str, Any], baseline: dict[str, Any],
                          current: dict[str, Any], previous: dict[str, Any]
                          ) -> tuple[dict[str, float | None], dict[str, str]]:
    """功能可定性比较；模型和费率证据不足时不输出相应数值差。"""
    deltas = _observation_deltas(current, previous)
    limits: dict[str, str] = {}
    if any((row["execution_evidence"].get("status") != "verified" if "execution_evidence" in row
            else row.get("archive_status") in {"missing", "incomplete"})
           for candidate in (report, baseline) for row in candidate.get("trials") or []):
        note = "存在未执行试次或归档不完整，无法核验对比口径"
        return dict.fromkeys(deltas), dict.fromkeys(("function", "performance", "cost"), note)
    models = _observed_dimension(report, "models")
    periods = _observed_dimension(report, "pricing_periods")
    if not models or models != _observed_dimension(baseline, "models"):
        limits["performance"] = "模型证据缺失或不一致"
        limits["cost"] = limits["performance"]
        deltas["first_visible_ms_p50"] = deltas["duration_ms_p50"] = None
    elif len(periods) != 1 or periods != _observed_dimension(baseline, "pricing_periods"):
        limits["cost"] = "费率时段缺失、不一致或跨时段"
    elif reference := (baseline.get("baseline_metadata") or {}).get("pricing"):
        measured = (report.get("run_metadata") or {}).get("pricing") or {}
        if _rate_signature(reference) is None or _rate_signature(reference) != _rate_signature(measured):
            limits["cost"] = "调用费率证据缺失或单价与正式基线不同"
    elif deltas["cost_per_passed"] is None:
        limits["cost"] = "费用证据缺失或币种不一致"
    if "cost" in limits:
        deltas["cost_per_passed"] = None
    return deltas, limits


def _observation_deltas(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float | None]:
    """数据缺失时不给差值；性能只比较功能都通过且样本齐全的运行。"""
    def delta(current_value: Any, baseline_value: Any) -> float | None:
        if current_value is None or baseline_value is None:
            return None
        return round(float(current_value) - float(baseline_value), 10)

    current_rate = current["function"]["trial_pass_rate"]
    baseline_rate = baseline["function"]["trial_pass_rate"]
    result = {"trial_pass_rate": delta(current_rate, baseline_rate)}
    for name in ("first_visible_ms", "duration_ms"):
        a, b = current["performance"][name], baseline["performance"][name]
        complete = current_rate == baseline_rate == 1.0 and a["count"] == b["count"] == current["function"]["trial_count"]
        result[f"{name}_p50"] = delta(a["p50"], b["p50"]) if complete else None
    a, b = current["cost"], baseline["cost"]
    result["cost_per_passed"] = delta(a["per_passed"], b["per_passed"]) if a["currency"] == b["currency"] else None
    return result


def build_payload(directory: Path | None = None, *, report_file: str | None = None,
                  since: datetime | None = None) -> dict[str, Any]:
    """评测面板载荷；无报告时 `available: false`"""
    directory = directory or REPORTS_DIR
    found = latest_report(directory, since=since) if report_file is None else _select_report(directory, report_file)
    if found is None or (report_file is not None and not _in_dashboard_scope(found[1], since)):
        return {
            "available": False,
            "note": "清除后暂无新的评测记录。" if since is not None else (
                "尚未运行评测。命令行执行 `python -m tests.eval.runner --report tests/eval/reports/`"
            ),
        }

    path, report = found
    baseline_path = directory / BASELINE_NAME
    baseline = _read_json(baseline_path) if baseline_path.exists() else None

    comparison = report.get("comparison")
    if not isinstance(comparison, dict):
        comparison = compare_reports(report, baseline) if baseline is not None and report.get("schema_version") != 2 else {}
        if comparison.get("comparable") and baseline is not None:
            comparison.update(baseline_file=BASELINE_NAME, baseline_started_at=baseline.get("started_at"))

    return {
        "available": True,
        "report_file": path.name,
        "mode": report.get("mode"),
        "started_at": report.get("started_at"),
        "case_count": report.get("case_count", 0),
        "assertion_instances": report.get("assertion_instances", 0),
        "pass_rate": report.get("pass_rate"),
        "by_assertion": report.get("by_assertion") or {},
        "metrics": report.get("metrics") or {},
        "thresholds": report.get("thresholds") or {},
        "thresholds_met": bool(report.get("thresholds_met")),
        "manual_review_required": bool(report.get("manual_review_required")),
        "failures": report.get("failures") or [],
        "new_failures": [list(item) for item in comparison.get("new_failures") or []],
        "fixed": [list(item) for item in comparison.get("fixed") or []],
        "baseline_file": comparison.get("baseline_file"),
        "baseline_started_at": comparison.get("baseline_started_at"),
        "deltas": comparison.get("deltas"),
        "observation_limits": comparison.get("observation_limits") or {},
        "note": comparison.get("note") or report.get("note"),
        "run_id": report.get("run_id"),
        "label": report.get("label"),
        "dataset_id": report.get("dataset_id"),
        "observations": report.get("observations"),
        "trials": report.get("trials") or [],
    }


__all__ = ["REPORTS_DIR", "BASELINE_NAME", "latest_report", "compare_reports", "build_payload"]
