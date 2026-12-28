"""对话层记忆注入接线测试 — spec 43 §3.7

验证 `_generate_supervisor` 把记忆检索结果拼进 `extra_context`（最终经
`execution.info()` 传给角色与汇总），以及关闭 / 失败时不注入。
"""
from typing import Any, Literal
from unittest.mock import Mock

import pytest

from client.app import chat_api
from client.services import chat_subtasks


def _run(monkeypatch, captured: dict) -> None:
    async def fake_run(message, on_event=None, **kwargs):
        captured.update(kwargs)
        return {"final_text": "ok", "results": [], "requires_confirmation": False}

    monkeypatch.setattr("client.app.supervisor.run_supervisor", fake_run)
    out = "".join(chat_api._generate_supervisor(
        "", {}, "", "茅台能不能加仓", True))
    assert "data:" in out


def test_memory_injected_into_context(monkeypatch):
    monkeypatch.setattr(
        "client.services.agent_memory.build_memory_context",
        lambda q, top_k=3, min_similarity=0.45: "[相关记忆]\n- (规则) 仓位上限 20%")
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"inject": {"enabled": True}} if name == "memory" else {})

    captured: dict = {}
    _run(monkeypatch, captured)

    assert "[相关记忆]" in captured["context"]
    assert "仓位上限 20%" in captured["context"]


def test_memory_not_injected_when_disabled(monkeypatch):
    called: list = []
    monkeypatch.setattr(
        "client.services.agent_memory.build_memory_context",
        lambda *a, **k: called.append(1) or "不该出现")
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"inject": {"enabled": False}} if name == "memory" else {})

    captured: dict = {}
    _run(monkeypatch, captured)

    assert called == [], "关闭时不应触发检索"
    assert "不该出现" not in captured["context"]


def test_memory_empty_does_not_pollute_context(monkeypatch):
    monkeypatch.setattr(
        "client.services.agent_memory.build_memory_context", lambda *a, **k: "")
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"inject": {"enabled": True}} if name == "memory" else {})

    captured: dict = {}
    _run(monkeypatch, captured)
    assert "相关记忆" not in captured["context"]


def test_memory_failure_does_not_break_chat(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("memory exploded")

    monkeypatch.setattr("client.services.agent_memory.build_memory_context", _boom)
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"inject": {"enabled": True}} if name == "memory" else {})

    captured: dict = {}
    _run(monkeypatch, captured)  # 不抛即通过
    assert "相关记忆" not in captured["context"]


@pytest.mark.parametrize("kind", ["bar_math", "direct"])
def test_web_turn_loads_memory_only_after_routing_when_applicable(
    monkeypatch: pytest.MonkeyPatch, kind: Literal["bar_math", "direct"],
) -> None:
    """确定性算式和普通直答都不应等候不会被消费的记忆检索。"""
    calls: list[str] = []
    tasks = {"bar_math": {"bar_math": {"trade_date": "2026-11-16", "left": "close", "right": "open"}},
             "direct": {"answer": "好的。"}}

    async def route(*args: Any, **kwargs: Any) -> chat_subtasks.TurnPlan:
        calls.append("route")
        return chat_subtasks.TurnPlan(tasks=[chat_subtasks.Task(kind=kind, question="核对日线差额", **tasks[kind])])

    def load_memory(message: str) -> str:
        calls.append("memory")
        return "[相关记忆]"

    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", load_memory)
    monkeypatch.setattr(chat_api, "_save_session_messages", Mock())

    stream = "".join(chat_api._generate_supervisor("web-memory-test", {}, "", "核对日线差额", is_new=True))

    assert "event: done" in stream
    assert calls == ["route"]


def test_inject_config_defaults_when_missing(monkeypatch):
    monkeypatch.setattr("client.services.app_config.section", lambda name: {})
    cfg = chat_api._memory_inject_config()
    assert cfg == {"enabled": True, "top_k": 3, "min_similarity": 0.45}


def test_inject_config_reads_values(monkeypatch):
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"inject": {"enabled": True, "top_k": 5, "min_similarity": 0.6}})
    cfg = chat_api._memory_inject_config()
    assert cfg == {"enabled": True, "top_k": 5, "min_similarity": 0.6}
