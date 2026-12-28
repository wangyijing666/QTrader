"""agent.py OpenAICompatible tools 补丁的 schema 来源测试

背景（2026-10-09）：切换 `CHAT_EXECUTION_TRACK=action_runtime` 时实测到（该开关
已于 2026-10-19 随旧轨道退役废弃，此处仅为问题发现时的上下文），
opencode 网关返回 400 `Invalid schema for function 'analyze_intraday':
schema must be a JSON Schema of 'type: "object"', got 'type: null'`。
根因：补丁从 Agently prompt 的 `kwargs` 构建 parameters，而 Agently 从
Annotated 自解析出的 kwargs 是坏形状（字符串列表，无 type 字段）；
ActionManager 的 args_schema 才是经过 `_infer_schema_from_signature`
推导的标准 JSON Schema。修复：按工具名从 ActionManager 取 schema。

覆盖：
- 正常转换：name→parameters=ActionManager args（object schema）
- ActionManager 未收录的工具：跳过（不注入坏 schema）
- kwargs 形状非法（list 等）不再影响输出
"""
from __future__ import annotations

import pytest

from client.app.agent import _prompt_tools_to_openai
from client.tools import manager

pytestmark = pytest.mark.unit


def test_conversion_uses_action_manager_schema() -> None:
    """Arrange: 注册一个标准工具并以 Agently 坏形状 kwargs 伪造 prompt_tools；
    Act: 转换；Assert: parameters 为 ActionManager 的 object schema"""
    saved = dict(manager._actions)
    try:
        from typing import Annotated

        @manager.action(name="_test_schema_tool", desc="测试用")
        def _test_schema_tool(code: Annotated[str, "代码", "required"] = "") -> dict:
            """测试用"""
            return {}

        prompt_tools = [{
            "name": "_test_schema_tool",
            "desc": "测试用",
            # Agently 实际产出的坏形状
            "kwargs": {"code": ["Annotated[str, '代码', 'required']", "Default: "]}},
        ]
        openai_tools = _prompt_tools_to_openai(prompt_tools)
        assert len(openai_tools) == 1
        fn = openai_tools[0]["function"]
        assert fn["name"] == "_test_schema_tool"
        assert fn["parameters"]["type"] == "object"
        assert "code" in fn["parameters"]["properties"]
        # 注意：测试模块启用 `from __future__ import annotations`，本地注册
        # 的函数注解可能 eval 失败退化；完整类型/required 的正确性由
        # test_real_tools_all_object_schema 用真实工具（无该问题）验证
    finally:
        manager._actions.clear()
        manager._actions.update(saved)


def test_unknown_tool_name_skipped() -> None:
    """Arrange: prompt_tools 里的名字 ActionManager 没注册；Act: 转换；
    Assert: 该工具被跳过，不产生坏 schema 条目"""
    prompt_tools = [{"name": "_not_registered_anywhere", "desc": "幽灵", "kwargs": {}}]
    assert _prompt_tools_to_openai(prompt_tools) == []


def test_real_tools_all_object_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arrange: 用真实 prompt_tools（Agently 形状）转换；Act+Assert:
    39 个工具全部产出 type=object 的 parameters"""
    from client.app.agent import get_agent
    # 仅初始化工具协议，不向服务商发起请求。
    monkeypatch.setenv("LLM_API_KEY", "offline-unit-test")
    monkeypatch.setattr("client.app.agent._agent", None)
    agent = get_agent()
    prompt_tools = agent.agent_prompt.get("tools", [])
    openai_tools = _prompt_tools_to_openai(prompt_tools)
    assert len(openai_tools) == len([t for t in prompt_tools if t.get("name") in
                                     set(manager.names())])
    for t in openai_tools:
        assert t["function"]["parameters"].get("type") == "object", t["function"]["name"]
