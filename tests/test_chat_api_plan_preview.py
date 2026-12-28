"""对话技能和工具时限契约。"""
import pytest

pytestmark = pytest.mark.integration


class TestSystemPromptWithSkills:
    """手写工具循环必须显式注入 Skills（让模型了解计划的确认边界）

    spec 48 起改为**渐进式加载**：目录常驻 + 按用户消息命中技能全文注入。
    因此断言都带上"当前消息"；注入策略本身的完整契约见 tests/test_skills.py。
    """

    def test_skills_are_appended(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        out = _build_system_prompt_with_skills("基础行为准则", "茅台现在股价多少")
        assert "基础行为准则" in out
        assert "[技能目录]" in out
        assert "# Charles: 数据官" in out      # 命中技能全文

    def test_trade_plan_skill_contract_present(self):
        """交易计划消息必须注入 trade-plan 全文（读取工具与确认边界）"""
        from client.app.chat_api import _build_system_prompt_with_skills
        out = _build_system_prompt_with_skills("", "帮我生成600519.SH的交易计划")
        assert "get_trade_plan" in out
        assert "确认写入" in out
        assert "write_trade_plan" not in out

    def test_unmatched_skill_body_not_injected(self):
        """未命中技能只出现在目录里，正文不注入（渐进式加载的核心收益）"""
        from client.app.chat_api import _build_system_prompt_with_skills
        out = _build_system_prompt_with_skills("", "茅台现在股价多少")
        assert "# 交易计划" not in out
        assert "trade-plan" in out              # 目录中仍可见

    def test_full_mode_restores_legacy_behaviour(self):
        """回退开关：SKILL_INJECTION=full 时等价 spec 48 之前的全文注入"""
        from client.app.chat_api import _build_system_prompt_with_skills
        out = _build_system_prompt_with_skills("", "", mode="full")
        assert "[技能]" in out
        assert "get_trade_plan" in out
        assert "正式卡片" in out

    def test_empty_base_ok(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        out = _build_system_prompt_with_skills("")
        assert out.startswith("[技能目录]")     # 基础提示为空时不留前导空行


class TestToolExecTimeout:
    """工具执行超时分级：重工具（内部含 LLM/批量计算）需要远大于 15s"""

    def test_default_timeout(self):
        from client.app.chat_api import _tool_exec_timeout
        assert _tool_exec_timeout("get_market_quote") == 30
        assert _tool_exec_timeout("get_positions") == 30

    def test_backtest_timeout(self):
        from client.app.chat_api import _tool_exec_timeout
        assert _tool_exec_timeout("backtest_strategy") == 120
