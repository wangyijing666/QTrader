"""角色 Agent 工厂测试（spec 97 Phase 1）

锁定「角色 agent 化」的契约：

- 每个角色的工具集来自其 SKILL frontmatter 的 `tools:` 声明（**不硬编码**，
  避免代码与技能文件漂移）；
- 每个已注册工具都有归属角色（**无孤儿**）——隔离成立的前提，
  否则严格按声明装载会让部分工具彻底失去调用方，构成能力回归；
- 角色实例互相独立（工具集 / 提示词不串写）。

动态注册的 MCP 工具不参与静态归属校验：它取决于 MCP server 是否可达，
纳入声明会让隔离变得不确定（spec 97 Phase 1 暂不纳入，记于该 spec 待办）。
"""
from typing import Any

import pytest

pytestmark = pytest.mark.unit

from client.prompts.loader import list_skills
from client.tools import manager, model_can_call

from client.app.role_agents import (
    ROLE_SKILLS,
    role_system_prompt,
    role_tool_names,
)


def _skill_tools(name: str) -> list[str]:
    for skill in list_skills():
        if skill["name"] == name:
            return list(skill["tools"])
    return []


class TestRoleToolMapping:
    def test_four_roles_defined(self):
        assert set(ROLE_SKILLS) == {
            "charles-data",
            "zoe-analysis",
            "ethan-plans",
            "kris-risk",
        }

    def test_every_role_declares_tools(self):
        for role in ROLE_SKILLS:
            assert role_tool_names(role), f"{role} 未声明任何工具"

    def test_role_tool_names_match_skill_declaration(self):
        """工厂返回的工具名必须与 SKILL 声明完全一致（防止两处各写一份）"""
        for role in ROLE_SKILLS:
            assert role_tool_names(role) == _skill_tools(role), (
                f"{role} 的工具集与 SKILL 声明不一致"
            )

    def test_declared_tools_are_registered(self):
        """SKILL 不能声明不存在的静态工具（拼写错误应在此暴露）

        MCP 工具的注册取决于 `mcp.enabled` 与 server 可达性，属于运行时能力，
        不在静态注册校验范围内（与 `test_no_orphan_static_tool` 同一口径）。
        角色声明了未启用的 MCP 工具时，`_register_role_tools` 会 warning 后跳过。
        """
        registered = set(manager.names())
        for role in ROLE_SKILLS:
            missing = [t for t in role_tool_names(role)
                       if t not in registered and not t.startswith("mcp_")]
            assert not missing, f"{role} 声明了未注册的工具: {missing}"

    def test_no_orphan_static_tool(self):
        """工具必须由角色声明或由普通聊天的专用任务派发。"""
        from client.services.chat_subtasks import _TOOLS

        registered = set(manager.names())
        mcp_tools = {info["name"] for info in manager.get_by_tags(["mcp"])}
        owned: set[str] = set()
        for role in ROLE_SKILLS:
            owned.update(role_tool_names(role))

        dedicated = {_TOOLS[kind] for kind in ("stock_selection", "stock_move")}
        assert dedicated <= registered
        assert not dedicated & owned
        orphan = sorted(name for name in registered - owned - mcp_tools - dedicated if model_can_call(name))
        assert not orphan, (
            f"以下工具缺少角色归属或普通聊天专用任务: {orphan}。"
        )

    def test_unknown_role_raises(self):
        with pytest.raises(KeyError):
            role_tool_names("no-such-role")


class TestMcpToolAssignment:
    """资金流 MCP 工具只给数据官，且只给常用 4 个（上下文管理）"""

    FUND_FLOW = (
        "mcp_stockdata_stock_zt_pool",
        "mcp_stockdata_stock_fund_flow",
        "mcp_stockdata_stock_lhb_ggtj_sina",
        "mcp_stockdata_stock_north_flow",
    )

    def test_charles_owns_fund_flow_tools(self):
        assert set(self.FUND_FLOW) <= set(role_tool_names("charles-data"))

    def test_no_other_role_shares_fund_flow_tools(self):
        for role in ROLE_SKILLS:
            if role == "charles-data":
                continue
            assert not set(self.FUND_FLOW) & set(role_tool_names(role)), role

    def test_low_value_tools_not_assigned(self):
        """两融（当前返回 2018 年数据）与大宗交易（低频）不进角色池"""
        for role in ROLE_SKILLS:
            for name in ("mcp_stockdata_stock_margin_trading",
                         "mcp_stockdata_stock_block_trade"):
                assert name not in role_tool_names(role), (role, name)

    def test_fund_flow_queries_route_to_charles(self):
        """路由靠 SKILL keywords 打分：资金流类问题必须命中数据官"""
        from client.prompts.loader import score_skills

        for message in ("今天龙虎榜有哪些", "北向资金流入多少", "涨停池连板梯队"):
            scored = score_skills(message, names=list(ROLE_SKILLS))
            assert scored and scored[0][1] == "charles-data", (message, scored)


class TestRoleSystemPrompt:
    def test_prompt_is_role_specific_and_nonempty(self):
        prompts = {}
        for role in ROLE_SKILLS:
            text = role_system_prompt(role)
            assert text.strip(), f"{role} 的系统提示词为空"
            prompts[role] = text

        # 四个角色的提示词互不相同（否则等于没有角色隔离）
        assert len(set(prompts.values())) == len(ROLE_SKILLS)

    def test_prompt_excludes_frontmatter(self):
        """提示词应是 SKILL 正文，不含 frontmatter 元数据块"""
        for role in ROLE_SKILLS:
            text = role_system_prompt(role)
            assert "tools:" not in text.split("\n")[0]
            assert not text.lstrip().startswith("---")

    def test_shared_prompt_respects_mounted_tools_and_alert_only_boundary(self) -> None:
        for role in ROLE_SKILLS:
            prompt = role_system_prompt(role)
            assert "仅调用本次提供且已获授权的工具" in prompt
            assert "只生成告警" in prompt
            assert "不存在\"无权调用工具\"" not in prompt
            assert "除非用户明确说\"直接下单\"" not in prompt


class TestRoleAgentInstances:
    def test_real_agently_actions_share_inflight_host_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio
        from threading import Event

        from client.app.role_agents import build_role_agent
        from client.tools.turn_calls import TurnCalls, current_turn_calls

        calls: list[str] = []
        entered, release = Event(), Event()

        def query(code: str) -> dict:
            return {"requests": [{"symbols": [code], "metrics": ["last_price"]}]}

        def lookup(name: str, **kwargs: Any) -> dict:
            calls.append(kwargs["requests"][0]["symbols"][0])
            if kwargs["requests"][0]["symbols"][0] == "600519.SH":
                entered.set()
                assert release.wait(3)
            return {"data": {"last_price": 10.0}}

        monkeypatch.setattr(manager, "call", lookup)
        monkeypatch.setattr("client.app.role_agents.configure_agent_model", lambda *_a, **_kw: None)
        role = build_role_agent("charles-data", model_cfg={})

        async def verify() -> None:
            turn = TurnCalls()
            token = current_turn_calls.set(turn)
            try:
                host = asyncio.create_task(asyncio.to_thread(
                    turn.run, "fin_base_stock_indicator_query", query("600519.SH"),
                    lambda: lookup("fin_base_stock_indicator_query", **query("600519.SH")),
                ))
                assert await asyncio.to_thread(entered.wait, 2)
                same = asyncio.create_task(role.action.async_call_action("fin_base_stock_indicator_query", query("600519.SH")))
                try:
                    different = await role.action.async_call_action("fin_base_stock_indicator_query", query("000001.SZ"))
                    assert different.get("reused") is None and different["data"]["last_price"] == 10.0
                    assert calls == ["600519.SH", "000001.SZ"]
                finally:
                    release.set()
                assert (await host)[1] is False
                assert (await same)["reused"] is True
                assert calls == ["600519.SH", "000001.SZ"]
            finally:
                current_turn_calls.reset(token)

        asyncio.run(verify())

    def test_skill_cannot_grant_host_only_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from inspect import unwrap
        from unittest.mock import Mock
        from client.app import role_agents

        monkeypatch.setattr(role_agents, "role_tool_names", lambda _role: [
            "fin_base_stock_indicator_query", "web_search", "save_memory", "write_stock_file",
        ])
        agent = Mock()
        assert role_agents._register_role_tools(agent, "charles-data") == ["fin_base_stock_indicator_query"]
        agent.action_func.assert_called_once()
        assert unwrap(agent.action_func.call_args.args[0]) is manager.get_action_func("fin_base_stock_indicator_query")

    def test_instances_are_distinct_and_tool_scoped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """4 个角色各自成为独立实例，且只装载自己的工具"""
        from client.app.role_agents import build_role_agent

        monkeypatch.setattr("client.app.role_agents.configure_agent_model", lambda *_args, **_kwargs: None)
        agents = {role: build_role_agent(role, model_cfg={}) for role in ROLE_SKILLS}

        # 实例互异
        assert len({id(a) for a in agents.values()}) == len(ROLE_SKILLS)

        for role, agent in agents.items():
            registered = set(agent.action.get_action_info().keys())
            # MCP 工具是否注册取决于运行配置，不参与静态一致性比对
            expected = {n for n in role_tool_names(role)
                        if not n.startswith("mcp_")}
            # 注册的工具名应与声明一致（tag 前缀由框架决定，这里比对名称集合）
            got = {name.split(".")[-1] for name in registered
                   if not name.split(".")[-1].startswith("mcp_")}
            assert got == expected, (
                f"{role} 装载的工具与声明不一致: 多={sorted(got - expected)} "
                f"少={sorted(expected - got)}"
            )

    def test_instances_do_not_leak_tools_across_roles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """某个角色的专属工具不应出现在其它角色实例上（越权防线）"""
        from client.app.role_agents import build_role_agent

        monkeypatch.setattr("client.app.role_agents.configure_agent_model", lambda *_args, **_kwargs: None)
        charles = build_role_agent("charles-data", model_cfg={})
        kris = build_role_agent("kris-risk", model_cfg={})

        charles_tools = {n.split(".")[-1] for n in charles.action.get_action_info()}
        kris_tools = {n.split(".")[-1] for n in kris.action.get_action_info()}

        # kris 是风控官，不应持有下单/数据类工具
        assert "place_order" not in kris_tools
        assert "fin_base_stock_indicator_query" not in kris_tools
        # charles 是数据官，不应持有下单工具
        assert "place_order" not in charles_tools


def test_required_research_action_must_be_available_in_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通角色仍可注册多工具，限定任务只授予实际存在的所需工具。"""
    from client.app import role_agents

    monkeypatch.setattr(role_agents, "configure_agent_model", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(role_agents, "role_tool_names", lambda _role: ["get_report_data", "search_research_kb"])
    selected = role_agents.build_role_agent("charles-data", model_cfg={}, required_tool="search_research_kb")
    assert [entry["name"] for entry in selected.agent_prompt["tools"]] == ["search_research_kb"]

    monkeypatch.setattr(role_agents, "role_tool_names", lambda _role: ["get_report_data"])
    with pytest.raises(ValueError, match="角色未注册所需的工具"):
        role_agents.build_role_agent("charles-data", model_cfg={}, required_tool="search_research_kb")
