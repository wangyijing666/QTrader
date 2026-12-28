"""对话上下文预算测试（spec 59）

覆盖：
- 默认值：单条工具结果 14400（从 8000 提升）、轮次 20
- env 覆盖、非法值回落、越界夹到护栏
- `budget_snapshot()` 结构与 source
- `_truncate_tool_result`：未超限原样、超限保结构 + `_truncated`、limit 可注入
- chat_api 接线：按预算截断（默认值生效）、done 统计含用量字段
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from client.app import chat_api, chat_budget as cb

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(cb.ENV_CHARS, raising=False)
    monkeypatch.delenv(cb.ENV_ROUNDS, raising=False)


class TestBudget:
    def test_默认值(self):
        assert cb.tool_result_limit() == 14400
        assert cb.max_tool_rounds() == 20

    def test_默认上限已从8000提升(self):
        """spec 59 的核心行为变更：8000 → 14400（锁死防回归）"""
        assert cb.DEFAULT_TOOL_RESULT_MAX_CHARS == 14400
        assert cb.DEFAULT_TOOL_RESULT_MAX_CHARS > 8000

    def test_env覆盖(self, monkeypatch):
        monkeypatch.setenv(cb.ENV_CHARS, "16000")
        monkeypatch.setenv(cb.ENV_ROUNDS, "12")
        assert cb.tool_result_limit() == 16000
        assert cb.max_tool_rounds() == 12

    @pytest.mark.parametrize("bad", ["abc", "", "0", "-5"])
    def test_非法值回落默认(self, monkeypatch, bad):
        monkeypatch.setenv(cb.ENV_CHARS, bad)
        assert cb.tool_result_limit() == cb.DEFAULT_TOOL_RESULT_MAX_CHARS

    def test_越界夹到护栏(self, monkeypatch):
        monkeypatch.setenv(cb.ENV_CHARS, "999999")
        assert cb.tool_result_limit() == cb.HARD_CEILING_CHARS
        monkeypatch.setenv(cb.ENV_CHARS, "10")
        assert cb.tool_result_limit() == cb.MIN_CHARS

    def test_轮次越界夹到护栏(self, monkeypatch):
        monkeypatch.setenv(cb.ENV_ROUNDS, "999")
        assert cb.max_tool_rounds() == cb.MAX_ROUNDS_CEILING
        monkeypatch.setenv(cb.ENV_ROUNDS, "2")
        assert cb.max_tool_rounds() == 2

    def test_浮点字符串可解析(self, monkeypatch):
        monkeypatch.setenv(cb.ENV_CHARS, "12000.0")
        assert cb.tool_result_limit() == 12000

    def test_snapshot结构与source(self, monkeypatch):
        snap = cb.budget_snapshot()
        assert snap["source"]["tool_result_max_chars"] == "default"
        monkeypatch.setenv(cb.ENV_CHARS, "15000")
        snap2 = cb.budget_snapshot()
        assert snap2["tool_result_max_chars"] == 15000
        assert snap2["source"]["tool_result_max_chars"] == "env"
        assert set(snap2) == {"tool_result_max_chars", "max_tool_rounds", "defaults",
                              "source", "env", "guards"}
        assert snap2["guards"]["hard_ceiling_chars"] == cb.HARD_CEILING_CHARS

    def test_永不抛(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 操作系统禁止环境变量含空字节，在读取边界注入同一非法输入。
        monkeypatch.setattr(cb, "os", SimpleNamespace(environ={cb.ENV_CHARS: "\x00weird"}))
        assert isinstance(cb.tool_result_limit(), int)


class TestTruncate:
    def test_未超限原样返回(self):
        text = "x" * 100
        assert chat_api._truncate_tool_result(text, 1000) == text

    def test_超限保留结构与截断标记(self):
        text = json.dumps({"data": "y" * 5000}, ensure_ascii=False)
        out = chat_api._truncate_tool_result(text, 1000)
        assert len(out) > 1000                      # 头部 + 标记
        marker = json.loads(out.split("\n")[-1])
        assert marker["_truncated"] is True
        assert marker["_original_chars"] == len(text)
        assert "缩小查询范围" in marker["_note"]

    def test_limit缺省用预算(self, monkeypatch):
        monkeypatch.setenv(cb.ENV_CHARS, "2000")
        text = "z" * 3000
        out = chat_api._truncate_tool_result(text)
        assert json.loads(out.split("\n")[-1])["_note"].count("2000") == 1

    def test_默认预算生效(self):
        """不传 limit 时按 14400 —— 14000 字符的结果在旧上限(8000)下会被截，现在不截"""
        text = "z" * 14000
        assert chat_api._truncate_tool_result(text) == text
        assert chat_api._truncate_tool_result(text, 8000) != text

    def test_旧8000会截而现在不截(self):
        text = "z" * 9000
        assert chat_api._truncate_tool_result(text, 8000) != text   # 显式旧上限仍截
        assert chat_api._truncate_tool_result(text) == text         # 新默认不截

    def test_空文本不抛(self):
        assert chat_api._truncate_tool_result("") == ""
        assert chat_api._truncate_tool_result(None) is None


class TestWiring:
    def test_常量对齐预算模块(self):
        assert chat_api.TOOL_RESULT_MAX_CHARS == cb.DEFAULT_TOOL_RESULT_MAX_CHARS

    def test_done统计含用量字段(self):
        """`done` 事件带 `llm_calls` / `tool_calls`（前端消息气泡展示这两项）"""
        from pathlib import Path
        src = Path("client/app/chat_api.py").read_text(encoding="utf-8")
        for field in ('"llm_calls"', '"tool_calls"'):
            assert field in src
