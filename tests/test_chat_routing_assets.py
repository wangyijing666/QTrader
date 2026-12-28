"""Spec 106：普通路由只提示实际开放的本地公共能力，追问细节按上下文发送。"""
import asyncio
import json
from typing import Any

import pytest

from client import tools
from client.app import role_agents
from client.services import chat_subtasks as tasks

pytestmark = pytest.mark.unit


def test_public_hint_intersects_role_registration_and_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    """角色未声明、宿主专用、未注册、私有、联网和间接访问持仓的能力均不得提示。"""
    declared = ["get_calendar_events", "scan_market_patterns", "get_catalyst_events", "get_news_sentiment", "get_portfolio",
                "search_memory", "read_stock_file", "place_order", "web_search", "get_intraday_tactics",
                "get_sector_list", "get_intraday_data", "mcp_stockdata_stock_zt_pool", "unknown_action"]
    monkeypatch.setattr(role_agents, "role_tool_names", lambda role: declared if role == "charles-data" else [])
    monkeypatch.setattr(tools.manager, "has", lambda name: True)
    monkeypatch.setattr(tools, "model_can_call", lambda name, *, role: True)

    hint = tasks._public_role_hint()
    assert hint == {"charles-data": ["财经日历", "已采集新闻情绪"]}

    monkeypatch.setattr(tools.manager, "has", lambda name: name != "get_news_sentiment")
    assert tasks._public_role_hint() == {"charles-data": ["财经日历"]}
    monkeypatch.setattr(tools, "model_can_call", lambda name, *, role: name != "get_calendar_events")
    assert not tasks._public_role_hint()
    declared.clear()
    assert not tasks._public_role_hint()


def test_route_hints_do_not_dispatch_or_replace_a_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一条查询首轮只规划一次，沿用报价入口，带会话上下文时保留各类专属追问提示。"""
    message = "浦发银行最新股价是多少？"
    requests: list[tuple[dict[str, Any], str]] = []

    async def capture(payload: dict[str, Any], instructions: str, schema: Any, *, session_id: str) -> Any:
        requests.append((payload, instructions))
        return schema.model_validate({"tasks": [{"kind": "quote", "question": message, "stock": "600000.SH"}]})

    monkeypatch.setattr(tasks, "_request", capture)
    monkeypatch.setattr(tools.manager, "call_for_agent", lambda *args, **kwargs: pytest.fail("规划时不应查询工具"))
    history = [{"role": "user", "content": "说明上一项的单位"}]
    plans = [asyncio.run(tasks.plan_turn(message, previous, {"浦发银行": "600000.SH"}, [], session_id="public"))
             for previous in ([], history)]

    assert len(requests) == 2 and all(plan.tasks[0].kind == "quote" for plan in plans)
    first, base = requests[0]
    assert first["补充角色能力"] == {"charles-data": ["财经日历", "已采集新闻情绪"]}
    assert len(base) + len(json.dumps({"补充角色能力": first["补充角色能力"]}, ensure_ascii=False)) < 3500
    assert "date_from" not in base
    assert "补充角色能力" not in requests[1][0]
    for phrase in ("各买一万呢", "晚七点半呢", "广发这次还有多少股限售", "那实际上花了多少钱", "查过一期财报后"):
        assert phrase not in base and phrase in requests[1][1]
    for kind in ("etf_holdings", "company_ir", "stock_unlock_reduction", "company_event", "operating_indicator"):
        assert kind in base


def test_date_contract_is_added_to_an_explicit_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """解析到实际日期窗口时才加载选日依赖契约，并沿用同一次结构化请求。"""
    message = "浦发银行 2026年11月16日到11月20日，哪天成交量最大？那天收盘价多少？"
    requests: list[tuple[dict[str, Any], str]] = []

    async def capture(payload: dict[str, Any], instructions: str, schema: Any, *, session_id: str) -> Any:
        requests.append((payload, instructions))
        return schema.model_validate({"tasks": [{
            "kind": "analysis", "question": message, "source_clause": message,
            "analysis": {"stocks": ["600000.SH"], "start_date": "2026-11-16", "date": "2026-11-20",
                         "reads": [{"kind": "kline"}]},
        }]})

    monkeypatch.setattr(tasks, "_request", capture)
    plan = asyncio.run(tasks.plan_turn(message, [], {"浦发银行": "600000.SH"}, [], session_id="public"))

    assert len(requests) == 1 and plan.tasks[0].kind == "analysis"
    payload, instructions = requests[0]
    assert payload["原话对应的行情日期"]
    assert "date_from" in instructions and len(instructions) < 4200


def test_clarification_keeps_history_scope_without_querying_role_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有一般聊天历史的指定续接仍需识别公司与时间，避免重新选择角色。"""
    message = "浦发银行"
    target = {"原请求": "那实际上花了多少钱？", "已确认对象": message}
    prepared: list[tuple[dict[str, Any], str]] = []

    async def capture(payload: dict[str, Any], instructions: str, schema: Any, *, session_id: str) -> Any:
        prepared.append((payload, instructions))
        return schema.model_validate({"tasks": [{"kind": "company_event", "question": target["原请求"]}]})

    monkeypatch.setattr(tasks, "_request", capture)
    monkeypatch.setattr(tasks, "_public_role_hint", lambda: pytest.fail("指定续接不应重复扫描角色能力"))

    plan = asyncio.run(tasks.plan_turn(message, [], {message: "600000.SH"}, [], session_id="follow", target=target))

    assert len(prepared) == 1 and plan.tasks[0].kind == "company_event"
    assert "那实际上花了多少钱" in prepared[0][1]
    assert prepared[0][0]["指定续接"] == target and "补充角色能力" not in prepared[0][0]
