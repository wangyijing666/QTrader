"""交易计划与其他子任务通过同一条对话 SSE 交付。"""
import json
from collections.abc import Callable
from typing import Any

import pytest
from flask import Flask

from client.app import chat_api
from client.infra import agent_observability
from client.services import chat_subtasks
from client.tools import manager


@pytest.mark.unit
def test_compound_turn_returns_plan_card_and_market(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """真实对话编排与 SSE 的计划确认和大盘结果均到达客户端。"""
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_init_chat_session",
                        lambda *_args: ("session-web", {}, "测试", True))
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _msg: "")
    monkeypatch.setattr(agent_observability, "_load_config", lambda: {"enabled": True})
    trace_rows: list[dict[str, Any]] = []
    monkeypatch.setattr(agent_observability, "_write_jsonl", lambda row: trace_rows.append(row))
    monkeypatch.setattr(chat_subtasks, "parse_stock_mentions", lambda _msg: [
        {"matched": "600519", "code": "600519.SH"},
    ])

    async def plan(*_args: Any, session_id: str, **_kwargs: Any) -> chat_subtasks.TurnPlan:
        assert session_id == "session-web"
        return chat_subtasks.TurnPlan.model_validate({"tasks": [
            {"kind": "plan", "question": "生成 600519 交易计划", "stock": "600519"},
            {"kind": "market", "question": "看大盘"},
        ]})

    monkeypatch.setattr(chat_subtasks, "plan_turn", plan)
    def preview(code: str | None, session_id: str, *, task_id: int,
                before_publish: Callable[[], None] | None = None) -> dict[str, Any]:
        for source in ("collect_strategy_signals", "collect_plan_fundamentals", "query_plan_disclosures"):
            agent_observability.record_host_tool(source, task_id=task_id, started_at=1,
                duration_ms=1, success=True, source="trade_plan_preview")
        assert before_publish is not None
        before_publish()
        return {"session_id": session_id, "execution_id": "p1", "interrupt_id": "v1",
                "stock_code": code, "preview": {"action": "hold"}}

    monkeypatch.setattr(chat_subtasks, "prepare_plan_confirmation", preview)
    monkeypatch.setattr(manager._actions["get_market_overview"], "func", lambda: {
        "data": {"overview": {"indices": [{"name": "上证指数", "last_price": 3200}]}},
    })

    response = app.test_client().post("/api/agent/chat-stream", json={
        "message": "生成 600519 交易计划，同时看看大盘",
    })
    payloads = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines()
                if line.startswith("data: ")]
    card = next(p for p in payloads if p.get("plan_confirmation"))
    done = next(p for p in payloads if p.get("outcomes"))

    assert card["task_id"] == 1
    assert card["plan_confirmation"]["session_id"] == "session-web"
    assert [item["status"] for item in done["outcomes"]] == ["waiting_confirmation", "partial"]
    assert "数据时点未核实" in "".join(p.get("content", "") for p in payloads)
    [summary] = [row for row in trace_rows if row["type"] == "conversation_summary"]
    assert done["stats"]["tool_calls"] == 2
    assert done["stats"]["observed_tool_calls"] == summary["tool_calls"] == 4
    assert "上证指数" in "".join(p.get("content", "") for p in payloads)
    _, messages = chat_api._load_session_messages("session-web")
    assert any("上证指数" in m.get("content", "") for m in messages)
    assert messages[-1]["stats"] == done["stats"]
