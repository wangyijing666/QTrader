"""按生产模型检查业务意图、主体、参数和依赖，记录派发前的真实路由。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import pytest

from client.infra import execution_evidence
from client.services import chat_subtasks, stock_mention

_DIR = Path(__file__).parent
_CASES = json.loads((_DIR / "cases/domain_routes.json").read_text(encoding="utf-8"))["cases"]


def test_domain_route_contracts() -> None:
    """每题至少指定一种业务交付，字段路径须存在于生产路由模型。"""
    from typing import get_args
    from tests.eval.observations import TASK_KINDS

    assert len({case["id"] for case in _CASES}) == len(_CASES) and _CASES
    assert TASK_KINDS == set(get_args(chat_subtasks.Task.model_fields["kind"].annotation))
    for case in _CASES:
        assert case["input"] and case["dimension"] and 1 <= len(case["expected"]) <= 6
        for expected in case["expected"]:
            assert expected["kind"] in TASK_KINDS
            for field in expected:
                assert field.split(".")[0] in chat_subtasks.Task.model_fields


@pytest.mark.skipif(os.getenv("QTRADER_EVAL_LIVE_ROUTES") != "1", reason="业务路由真实供应商试次单独运行")
@pytest.mark.parametrize("case", _CASES, ids=[case["id"] for case in _CASES])
def test_configured_domain_route(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                 record_property: Callable[[str, Any], None]) -> None:
    """只发出路由模型请求，在派发账户、计划和外部工具之前核对结果。"""
    assert os.environ["QTRADER_SQL_DB"] == "QTrader_test"
    names = json.loads((_DIR / "snapshots/outcomes_20261112.json").read_text(encoding="utf-8"))["stock_names"]
    monkeypatch.setattr(stock_mention, "_name_index", names)
    symbols = chat_subtasks._symbols([case["input"]])
    session = uuid4().hex
    trace = uuid4().hex
    record_property("trace_id", trace)
    record_property("dimension", case["dimension"])
    with execution_evidence.execution("chat.web", trace_id=trace, session_id=session):
        plan = asyncio.run(chat_subtasks.plan_turn(case["input"], [], symbols, [], session_id=session))
    record_property("repairs", plan._route_repairs)
    record_property("actual_kinds", ",".join(task.kind for task in plan.tasks))
    expected = case["expected"]
    assert [task.kind for task in plan.tasks] == [row["kind"] for row in expected]
    for task, row in zip(plan.tasks, expected, strict=True):
        for field, wanted in row.items():
            value: Any = task.model_dump(mode="json")
            for key in field.split("."):
                value = value[int(key)] if isinstance(value, list) else value[key]
            if field == "stock" and isinstance(value, str):
                value = symbols.get(value.upper(), value)
            assert value == wanted, f"{case['id']} 的 {field} 应为 {wanted}，实际为 {value}"
