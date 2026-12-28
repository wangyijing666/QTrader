"""在同一次 pytest 中运行注册入口样本与逐工具专项回归，保留实际执行结果。"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.eval.report import write_json

DATASET = Path(__file__).with_name("cases") / "tool_contracts.json"
DIRECT = "tests/eval/test_tool_contracts.py"
KINDS = {"value", "invalid", "dispatch", "empty", "unavailable", "unsupported", "partial"}
CASE_FIELDS = {"id", "tool", "kind", "basis", "fixture", "upstream", "args", "expect",
               "absent", "text_fields", "error_contains", "decimal_result"}


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝重复的 JSON 键，防止后一个定义遮住原用例。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的评测字段：{key}")
        result[key] = value
    return result


def load_dataset(path: Path = DATASET) -> dict[str, Any]:
    """核验题号和断言；每个内置工具均须有独立的注册入口样本。"""
    suite = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    regressions = suite["regressions"]
    if suite["version"] != 1 or not isinstance(regressions, dict) or not regressions:
        raise ValueError("工具评测集版本或工具清单无效")
    ids: set[str] = set()
    direct_tools: set[str] = set()
    for case in suite["cases"]:
        key, tool = case["id"], case["tool"]
        if not key or key in ids or tool not in regressions:
            raise ValueError(f"重复题号或未登记的工具：{key}、{tool}")
        if set(case) - CASE_FIELDS or case["kind"] not in KINDS:
            raise ValueError(f"{key} 有未知字段或评测类别")
        if not case["basis"] or not isinstance(case["args"], dict):
            raise ValueError(f"{key} 缺少判定依据或输入")
        for field in ("absent", "text_fields"):
            paths = case.get(field, [])
            if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
                raise ValueError(f"{key} 的 {field} 须为字段列表")
        if "error_contains" in case and not (isinstance(case["error_contains"], str) and case["error_contains"].strip()):
            raise ValueError(f"{key} 的预期错误原因不能为空")
        if not isinstance(case["expect"], dict) or not (
            case["expect"] or case.get("decimal_result") is not None or case.get("error_contains")
        ):
            raise ValueError(f"{key} 缺少回执断言")
        ids.add(key)
        direct_tools.add(tool)
    owners: dict[str, str] = {}
    for tool, nodes in regressions.items():
        if not isinstance(nodes, list) or tool not in direct_tools:
            raise ValueError(f"{tool} 缺少注册入口用例或专项清单")
        for node in nodes:
            if not node.startswith("tests/") or node in owners:
                raise ValueError(f"{tool} 的专项用例路径重复或无效：{node}")
            owners[node] = tool
    return suite


class ToolResults:
    """按实际收集的 pytest 节点归属工具，保留未跑、跳过以及清理阶段的失败。"""

    def __init__(self, suite: dict[str, Any]) -> None:
        self.suite = suite
        self.selectors = {node: tool for tool, nodes in suite["regressions"].items() for node in nodes}
        self.cases = {f"{DIRECT}::test_registered_tool[{case['id']}]": case for case in suite["cases"]}
        self.missing = set(self.selectors) | set(self.cases) | {f"{DIRECT}::test_catalog_matches_registered_tools"}
        self.records: dict[str, dict[str, str]] = {}
        self.checks: dict[str, dict[str, str]] = {}

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """将参数化展开后的每个实际节点绑定到题集的工具或专项。"""
        for item in session.items:
            node = item.nodeid
            self.missing.discard(node)
            if node in self.cases:
                case = self.cases[node]
                tool, kind = case["tool"], case["kind"]
            else:
                parts = node.split("[", 1)[0].split("::")
                parents = ("::".join(parts[:i]) for i in range(len(parts), 0, -1))
                selector = node if node in self.selectors else next((p for p in parents if p in self.selectors), None)
                if selector is None:
                    if node.startswith(DIRECT + "::"):
                        self.checks[node] = {"outcome": "not_run"}
                    continue
                self.missing.discard(selector)
                tool, kind = self.selectors[selector], "specialist"
            self.records[node] = {"tool": tool, "kind": kind, "outcome": "not_run"}

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        """显式过滤掉的用例也须留下缺跑记录。"""
        self.missing.update(item.nodeid for item in items)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """记录调用、准备和清理结果，预期失败也不计为通过。"""
        record = self.records.get(report.nodeid) or self.checks.get(report.nodeid)
        if record is None or record["outcome"] == "failed":
            return
        if report.failed:
            record.update(outcome="failed", phase=report.when, detail=report.longreprtext)
        elif report.skipped or hasattr(report, "wasxfail"):
            detail = report.longreprtext or str(getattr(report, "wasxfail", ""))
            record.update(outcome="skipped", phase=report.when, detail=detail)
        elif report.when == "call":
            record["outcome"] = "passed"

    def summary(self, exit_code: int) -> dict[str, Any]:
        """分别汇总每个工具和每种用例，不把未收集或跳过计作通过。"""
        by_tool: dict[str, Counter[str]] = {tool: Counter() for tool in self.suite["regressions"]}
        by_kind: dict[str, Counter[str]] = {}
        totals: Counter[str] = Counter()
        for record in self.records.values():
            outcome = record["outcome"]
            by_tool[record["tool"]][outcome] += 1
            by_kind.setdefault(record["kind"], Counter())[outcome] += 1
            totals[outcome] += 1
        check_outcomes = {record["outcome"] for record in self.checks.values()}
        passed = (exit_code == 0 and not self.missing and all(by_tool.values()) and
                  set(totals) == {"passed"} and check_outcomes == {"passed"})
        return {"version": self.suite["version"], "passed": passed, "pytest_exit_code": exit_code,
                "totals": totals, "by_tool": by_tool, "by_kind": by_kind,
                "uncollected": sorted(self.missing), "checks": self.checks, "cases": self.records}


def main(argv: list[str] | None = None) -> int:
    """运行工具评测集；可将逐节点回执与工具汇总写入指定 JSON。"""
    parser = argparse.ArgumentParser(description="运行全部内置工具的确定性输入输出评测")
    parser.add_argument("--report", type=Path, help="逐项 JSON 报告路径")
    args = parser.parse_args(argv)
    os.environ["QTRADER_DISABLE_MCP"] = "1"
    os.environ["QTRADER_SQL_DB"] = "QTrader_test"
    results = ToolResults(load_dataset())
    exit_code = int(pytest.main(["-q", "--tb=short", DIRECT, *results.selectors], plugins=[results]))
    report = results.summary(exit_code)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.report, report)
        print(f"逐项报告已写入 {args.report}")
    print(f"工具 {len(report['by_tool'])} 个，业务用例 {dict(report['totals'])}，未收集 {len(report['uncollected'])} 项")
    return exit_code or int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
