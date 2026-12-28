"""LLM 网关请求头测试（opencode Go 网关 x-opencode-session）

背景（2026-10-08）：`settings.yaml` 的 LLM 网关换成 `https://opencode.ai/zen/go` 后
全线失败——该网关要求 (a) 端点带 `/v1`，(b) 每个请求带 `x-opencode-session`
（缺失直接 400 MissingSessionID；带任意 ID 即 200，文档要求同一对话复用同一 ID）。

此前 9 处调用点各自手写 headers 字面量，漏一处就静默失败（`_probe_llm` 只判 Agent
对象非空，健康检查仍报 ok）。故收口到 `llm_client.llm_headers`，并用源码守卫测试防漏。
"""
import os
import pathlib

import pytest

pytestmark = pytest.mark.unit

from client.services import llm_client


def test_llm_headers_contains_bearer_and_session():
    """公共头含 Bearer 认证、JSON 类型与 x-opencode-session"""
    h = llm_client.llm_headers("sk-test")
    assert h["Authorization"] == "Bearer sk-test"
    assert h["Content-Type"] == "application/json"
    assert h["x-opencode-session"], "opencode 网关缺此头会 400 MissingSessionID"


def test_llm_headers_session_stable_across_calls():
    """缺省 session 在进程内稳定复用（网关要求同一对话复用同一 ID 以优化路由）"""
    first = llm_client.llm_headers("k")["x-opencode-session"]
    second = llm_client.llm_headers("k", session="")["x-opencode-session"]
    assert first == second


def test_llm_headers_accepts_explicit_session():
    """显式传入 session 时使用传入值（对话流按会话隔离）"""
    h = llm_client.llm_headers("k", session="sess-123")
    assert h["x-opencode-session"] == "sess-123"


def test_all_llm_call_sites_use_shared_headers() -> None:
    """守卫：所有拼 /chat/completions 的模块都必须走 llm_headers（防漏改）

    回归背景：新增调用点时若手写字面量 headers，会漏掉 x-opencode-session，
    在 opencode Go 网关下直接 400，且无任何启动期报错。
    """
    root = pathlib.Path(__file__).resolve().parent.parent / "client"
    offenders = []
    for folder, directories, files in os.walk(root):
        if "node_modules" in directories:
            directories.remove("node_modules")
        for name in files:
            if name.endswith(".py"):
                py = pathlib.Path(folder, name)
                src = py.read_text(encoding="utf-8")
                if "chat/completions" in src and "llm_headers" not in src:
                    offenders.append(str(py.relative_to(root)))
    assert not offenders, (
        "以下 LLM 调用点未使用 llm_client.llm_headers，在 opencode Go 网关下会 "
        f"400 MissingSessionID：{offenders}")
