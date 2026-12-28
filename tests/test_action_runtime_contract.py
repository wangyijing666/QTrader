"""全局 agent 协议与 prompt 规则的契约测试

背景（2026-10-10）：对话执行切换到 Agently 框架自动编排时锁定了三件事。
**2026-10-19 注**：`action_runtime` / `manual` 两条轨道已退役（对话统一走
supervisor），但本文件锁定的内容**仍然有效**且属全局契约 —— 协议由
`agent.py::get_agent()` 持有（supervisor 的角色 agent 共用同一套补丁），
prompt 规则在 `client/prompts/system_prompt.yaml`。故文件保留，仅更正命名与描述。

覆盖：
- 协议锁定（`get_agent()` 初始化后 `action.protocol == native_tool_calls`，
  因为 structured_plan 对 deepseek JSON 合规差，实测出现乱补调用 / 伪拒绝）
- system prompt 明示宿主授权边界、交易告警与同参复用
- `prompts/system_prompt.yaml` 的 rules 段非空且含关键句
"""
from __future__ import annotations

import json
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def test_action_protocol_locked_to_native(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arrange-Act: 建 agent（可能已缓存）；Assert: action.protocol 锁定 native"""
    from client.app.agent import get_agent
    # 仅初始化工具协议，不向服务商发起请求。
    monkeypatch.setenv("LLM_API_KEY", "offline-unit-test")
    monkeypatch.setattr("client.app.agent._agent", None)
    agent = get_agent()
    assert agent is not None
    from agently.utils import SettingsNamespace  # noqa: F401 命名空间可导入即可
    # 直接读 settings 原始值（agent.settings 是 Settings 容器）
    assert agent.settings.get("action.protocol") == "native_tool_calls"


def test_system_prompt_contains_tool_hard_rules() -> None:
    """全局提示必须承认权限缺口并限制实盘声明。"""
    from client.prompts.loader import load_prompt
    rules = load_prompt("system_prompt", "rules") or ""
    assert "仅调用本次提供且已获授权的工具" in rules
    assert "缺少必要工具、权限或资料时，说明具体缺口" in rules
    assert "任何确认都不会提交真实委托" in rules
    assert "重复调用" in rules


def test_prompt_yaml_has_rule_lines() -> None:
    """Assert: prompts/system_prompt.yaml 的 rules 段非空且含我们的新增关键句"""
    import yaml
    from pathlib import Path
    p = Path(__file__).resolve().parent.parent / "client" / "prompts" / "system_prompt.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    rules = str(data.get("rules", ""))
    assert "按用户所问选择足以交付的工具并实际读取" in rules
    assert "同一工具在已完成成功执行后" in rules
