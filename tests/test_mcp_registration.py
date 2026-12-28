"""MCP 工具注册 / 标签注入 / 三级降级链测试（spec 88 §2.2 §2.3 §2.5 §2.6）

与 `tests/test_mcp_client.py` 的分工：
  - 那边测**传输层**（会话、桥接、配置解析）；
  - 这边测**注册层与降级链**（Action 形状、开关两态、标签/超时注入、降级事件）。

安全网（**本文件最重要的一条**）：MCP 注册会写两处**进程级全局状态** ——
`client.tools.manager` 的 `_actions`、`client.app.chat_api` 的
`TOOL_LABELS` / `TOOL_TIMEOUTS`。
若不还原，`tests/test_action_registration.py` 的 `EXPECTED_TOOL_COUNT = 43`
会因测试顺序不同而随机变红。`_isolated_globals` fixture 负责逐项快照/还原。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from typing import get_args, get_origin
from unittest.mock import MagicMock

import pytest
from flask import Flask

pytestmark = pytest.mark.unit

import client.tools as tools_pkg
import client.tools.search_tool as search_mod
from client.services import app_config
from client.services.mcp_client import DEFAULT_TIMEOUT, MCPClient
from client.tools import manager
from client.tools.action_manager import ActionManager
from tests.test_action_registration import EXPECTED_TOOL_COUNT

SEARCH_LOG = "client.tools.search_tool"
MCP_LOG = "client.tools.mcp_client"


# ══ 全局状态隔离 ═════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _isolated_globals():
    """快照并还原 MCP 注册会写到的所有进程级全局状态"""
    actions_before = dict(manager._actions)

    # 用例以 EXPECTED_TOOL_COUNT 个内置工具为基线，结束后恢复原注册表。
    for name in [n for n in manager._actions if n.startswith("mcp_")]:
        manager._actions.pop(name)

    from client.app.chat_api import TOOL_LABELS, TOOL_TIMEOUTS
    labels_before = dict(TOOL_LABELS)
    timeouts_before = dict(TOOL_TIMEOUTS)

    from client.tools import mcp_tools
    pending_before = (dict(mcp_tools._PENDING_LABELS),
                      dict(mcp_tools._PENDING_TIMEOUTS))

    # 搜索去重缓存是模块级状态：每个用例前清空，避免跨用例串结果
    search_mod.clear_dedup_cache()

    yield

    manager._actions.clear()
    manager._actions.update(actions_before)
    TOOL_LABELS.clear()
    TOOL_LABELS.update(labels_before)
    TOOL_TIMEOUTS.clear()
    TOOL_TIMEOUTS.update(timeouts_before)
    mcp_tools._PENDING_LABELS.clear()
    mcp_tools._PENDING_LABELS.update(pending_before[0])
    mcp_tools._PENDING_TIMEOUTS.clear()
    mcp_tools._PENDING_TIMEOUTS.update(pending_before[1])


# ══ 测试数据与注入辅助 ═══════════════════════════════════════════════

SEARCH_TOOL = {
    "name": "search", "description": "联网搜索获取实时信息",
    "inputSchema": {"type": "object",
                    "properties": {"query": {"type": "string", "description": "关键词"},
                                   "max_results": {"type": "integer"}},
                    "required": ["query"]},
}
EXTRACT_TOOL = {
    "name": "extract", "description": "抓取网页正文",
    "inputSchema": {"type": "object",
                    "properties": {"urls": {"type": "array",
                                            "items": {"type": "string",
                                                      "description": "链接"}}}},
}


def _config(monkeypatch, *, enabled=True, servers=None, present=True):
    """把 settings.yaml 注入为 {"mcp": {...}}（唯一入口 = app_config.load_settings）"""
    raw = {"mcp": {"enabled": enabled, "servers": servers or []}} if present else {}
    monkeypatch.setattr(app_config, "load_settings", lambda force=False: raw)


def _server(name="tavily", label="Tavily", timeout=DEFAULT_TIMEOUT, tools=None,
            stype="http"):
    """一个 server 配置（`timeout` 默认取配置默认值 30，便于断言 `+5` 后的 35）"""
    base = {"name": name, "label": label, "type": stype, "timeout": timeout,
            "tools": tools or []}
    if stype == "http":
        base["url"] = f"https://mcp.{name}.test/mcp"
        base["headers"] = {}
    else:
        base["command"] = "npx.cmd"
        base["args"] = ["-y", "srv"]
    return base


def _patch_list_tools(monkeypatch, by_server):
    """按 server 名返回工具清单（绕过真实传输）"""
    def _list_tools(self, timeout=None):
        return [dict(t) for t in by_server.get(self.name, [])]

    monkeypatch.setattr(MCPClient, "list_tools", _list_tools)


def _patch_call_tool(monkeypatch, fn):
    monkeypatch.setattr(MCPClient, "call_tool", fn)


def _mcp_call_payload(results, *, text=None):
    """构造 MCPClient.call_tool 的成功返回体（content[] 文本块内是 JSON）"""
    body = text if text is not None else json.dumps({"results": results})
    return {"ok": True, "data": {"content": [{"type": "text", "text": body}]},
            "server": "fake", "tool": "search"}


# ══ 1. Action 命名与形状（§2.2 / §2.3）═══════════════════════════════

class TestActionNaming:
    def test_name_pattern_and_sanitizing(self):
        from client.tools.mcp_tools import action_name

        assert action_name("tavily", "search") == "mcp_tavily_search"
        assert action_name("my-server", "web.search") == "mcp_my_server_web_search"
        assert action_name("a b", "c-d") == "mcp_a_b_c_d"

    def test_registered_action_name(self, monkeypatch):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mgr = ActionManager()
        mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp")
        assert mgr.has("mcp_tavily_search")


class TestStdioTransport:
    """stdio 型 server 注册出的工具必须走 stdio 传输（2026-10-21 修复）

    修复前 `register_mcp_tool` 无条件 `connect_http`，而 stdio server 的 url 为空，
    每次调用都报 `UnsupportedProtocol: Request URL is missing an 'http://' ...`。
    """

    def test_registered_tool_calls_stdio_client(self, monkeypatch):
        server = {"name": "stockdata", "label": "A股资金流", "type": "stdio",
                  "command": "uvx", "args": ["stock-data-mcp"],
                  "env": {"A": "1"}, "timeout": 60, "tools": []}
        _config(monkeypatch, servers=[server])

        captured = {}

        class _FakeClient:
            def call_tool(self, tool_name, args, timeout=None):
                captured.update(tool_name=tool_name, args=args, timeout=timeout)
                return {"ok": True, "data": {"content": []}}

        def _stdio(name, command, args=None, timeout=DEFAULT_TIMEOUT, env=None):
            captured["connect"] = {"name": name, "command": command,
                                   "args": args, "timeout": timeout, "env": env}
            return _FakeClient()

        def _http(*args, **kwargs):
            raise AssertionError("stdio server 不得走 HTTP 传输")

        monkeypatch.setattr(MCPClient, "connect_stdio", staticmethod(_stdio))
        monkeypatch.setattr(MCPClient, "connect_http", staticmethod(_http))

        mgr = ActionManager()
        action = mgr.register_mcp_tool(
            name="mcp_stockdata_stock_zt_pool", desc="涨停股池",
            server_url="", tool_name="stock_zt_pool",
            args_schema={"type": "object", "properties": {}},
            server=server)
        action.func()

        assert captured["connect"] == {"name": "stockdata", "command": "uvx",
                                       "args": ["stock-data-mcp"],
                                       "timeout": 60, "env": {"A": "1"}}
        assert captured["tool_name"] == "stock_zt_pool"


class TestRegisterMcpTool:
    """§2.3：注册出的 Action 必须满足既有的四项工具面断言"""
    def _register(self, monkeypatch, tool=None, *, desc=None, name="mcp_tavily_search",
                  server_url="https://mcp.tavily.test/mcp", label="Tavily",
                  timeout=20, mgr=None):
        """注意 `timeout` 默认刻意取 20（非配置默认 30），以便断言「配置的超时
        被原样透传给 MCPClient」，而不是被某个硬编码默认值顶掉。"""
        _config(monkeypatch, servers=[_server(label=label, timeout=timeout)])
        mgr = mgr or ActionManager()
        tool = tool if tool is not None else SEARCH_TOOL
        return mgr.register_mcp_tool(
            name=name,
            desc=tool["description"] if desc is None else desc,
            server_url=server_url,
            tool_name=tool["name"],
            args_schema=tool["inputSchema"]), mgr

    def test_desc_short_is_padded_to_min_10(self, monkeypatch):
        """`:62-64` 要求 desc ≥ 10 —— 过短则补后缀（可断言）"""
        action, _ = self._register(monkeypatch, desc="搜索")
        assert len(action.desc) >= 10
        assert "Tavily" in action.desc and "search" in action.desc

    def test_desc_missing_is_padded(self, monkeypatch):
        action, _ = self._register(monkeypatch, desc="")
        assert len(action.desc) >= 10

    def test_long_desc_untouched(self, monkeypatch):
        action, _ = self._register(monkeypatch)
        assert action.desc == "联网搜索获取实时信息"

    def test_every_param_gets_description(self, monkeypatch):
        """`:66-73`：每个参数必须有非空 description"""
        action, _ = self._register(monkeypatch)
        props = action.args_schema["properties"]
        assert props["query"]["description"] == "关键词"      # MCP 自带的保留
        assert props["max_results"]["description"]            # 缺失的补上
        assert "max_results" in props["max_results"]["description"]

    def test_declared_types_preserved(self, monkeypatch):
        """`:75-82`：归一化不得覆盖 MCP 声明的 type"""
        action, _ = self._register(monkeypatch, tool=EXTRACT_TOOL,
                                   name="mcp_tavily_extract")
        assert action.args_schema["properties"]["urls"]["type"] == "array"
        assert action.args_schema["properties"]["urls"]["items"]["type"] == "string"

    def test_missing_type_defaults_to_string(self, monkeypatch):
        action, _ = self._register(monkeypatch, tool={
            "name": "search", "description": "联网搜索获取实时信息",
            "inputSchema": {"type": "object", "properties": {"q": {}}}})
        assert action.args_schema["properties"]["q"]["type"] == "string"

    def test_required_preserved_and_missing_becomes_absent(self, monkeypatch):
        action, _ = self._register(monkeypatch)
        assert action.args_schema["required"] == ["query"]

        action2, _ = self._register(monkeypatch, tool=EXTRACT_TOOL,
                                    name="mcp_tavily_extract")
        assert "required" not in action2.args_schema

    def test_missing_properties_becomes_empty_object(self, monkeypatch):
        action, _ = self._register(monkeypatch, tool={
            "name": "search", "description": "联网搜索获取实时信息",
            "inputSchema": {"type": "object"}})
        assert action.args_schema == {"type": "object", "properties": {}}

    def test_tags_carry_mcp_and_server_label(self, monkeypatch):
        action, _ = self._register(monkeypatch, label="联网搜索")
        assert "mcp" in action.tags
        assert "联网搜索" in action.tags

    def test_duplicate_name_raises_value_error(self, monkeypatch):
        """沿用既有 `register` 的重名语义，不新增语义"""
        action, mgr = self._register(monkeypatch)
        with pytest.raises(ValueError, match="已注册"):
            mgr.register_mcp_tool(
                name=action.name, desc="另一个工具描述",
                server_url="https://mcp.tavily.test/mcp",
                tool_name="search", args_schema=SEARCH_TOOL["inputSchema"])

    # ── Agently 反射契约（关键：不满足则模型看不到参数甚至工具全塌成一个）──

    def test_func_name_equals_action_name(self, monkeypatch):
        """Agently 用 `func.__name__` 作 action_id（AgentlyToolManager.py:197）；
        若 MCP 工具共用同一函数名，39+N 个工具会塌成 1 个"""
        action, mgr = self._register(monkeypatch)
        assert mgr.get_action_func(action.name).__name__ == action.name

    def test_func_doc_equals_desc(self, monkeypatch):
        """Agently 用 `inspect.getdoc(func)` 作 desc（:198）"""
        action, mgr = self._register(monkeypatch)
        assert inspect.getdoc(mgr.get_action_func(action.name)) == action.desc

    def test_func_signature_exposes_params_with_descriptions(self, monkeypatch):
        """Agently 用 `inspect.signature` 反射出 kwargs（:199-214）；
        MCP 参数必须出现在签名里且带描述，否则模型只能盲调"""
        action, mgr = self._register(monkeypatch)
        sig = inspect.signature(mgr.get_action_func(action.name))
        assert "query" in sig.parameters
        assert "max_results" in sig.parameters
        annotation = sig.parameters["query"].annotation
        assert "关键词" in str(annotation)

    def test_func_signature_preserves_non_string_types(self, monkeypatch):
        """array 参数必须仍是 array（否则模型会把数组当字符串传）"""
        action, mgr = self._register(monkeypatch, tool=EXTRACT_TOOL,
                                     name="mcp_tavily_extract")
        sig = inspect.signature(mgr.get_action_func(action.name))
        base = get_args(sig.parameters["urls"].annotation)[0]
        assert get_origin(base) is list
        assert get_args(base) == (str,)

    def test_call_forwards_kwargs_to_mcp(self, monkeypatch):
        captured = {}

        def _call_tool(self, tool_name, args=None, timeout=None):
            captured["tool"] = tool_name
            captured["args"] = args
            captured["timeout"] = timeout
            return _mcp_call_payload([{"title": "T", "url": "u", "content": "c"}])

        _patch_call_tool(monkeypatch, _call_tool)
        action, mgr = self._register(monkeypatch)
        result = mgr.call(action.name, query="茅台", max_results=3)
        assert captured["tool"] == "search"
        assert captured["args"] == {"query": "茅台", "max_results": 3}
        assert captured["timeout"] == 20
        assert result["ok"] is True

    def test_call_never_raises_when_mcp_fails(self, monkeypatch):
        """MCP 失败 → 错误体，绝不把异常抛进模型循环（§2.8）"""
        def _call_tool(self, tool_name, args=None, timeout=None):
            return {"ok": False, "error": "连接超时", "server": "tavily", "tool": tool_name}

        _patch_call_tool(monkeypatch, _call_tool)
        action, mgr = self._register(monkeypatch)
        result = mgr.call(action.name, query="x")
        assert result["ok"] is False
        assert "超时" in result["error"]


# ══ 1b. 复合 schema 必须原样保留（anyOf / 无顶层 type）══════════════════
#
# 回归背景（2026-10-17，**只有真实对话路径暴露**）：旧 `normalize_schema` 照
# spec 88 §2.3 的「type 缺失补 string」**无条件**补 `type: "string"`，把 Tavily 的
#   exact_match: {"anyOf": [{"type": "boolean"}, {"type": "null"}]}
#   time_range:   {"anyOf": [{"enum": [...], "type": "string"}, {"type": "null"}]}
# 都标成了 string → 模型传字符串 → Tavily 服务端 pydantic 校验直接拒绝：
#   `MCPError: Internal error: 1 validation error for call[tavily_search] exact_match`
# 当时的单测用的是简单 schema（`{"type": "string"}` 这种），**全绿**。
# 下面这份 schema 逐字取自真实 Tavily `tavily_search`（demo/_probe_mcp_schema_raw.py）。

TAVILY_ANYOF_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"description": "Search query", "type": "string"},
        "max_results": {"default": 5, "description": "最大结果数", "type": "integer"},
        "time_range": {
            "anyOf": [{"enum": ["day", "week", "month", "year"], "type": "string"},
                      {"type": "null"}],
            "default": None,
            "description": "The time range back from the current date",
        },
        "exact_match": {
            "anyOf": [{"type": "boolean"}, {"type": "null"}],
            "default": None,
            "description": "Only return results containing the exact phrase(s)",
        },
    },
    "required": ["query"],
}


class TestCompositeSchema:
    def test_normalize_does_not_inject_type_into_anyof(self):
        from client.tools.mcp_tools import normalize_schema

        props = normalize_schema(TAVILY_ANYOF_SCHEMA, "描述")["properties"]
        for name in ("time_range", "exact_match"):
            assert "type" not in props[name], (
                f"{name} 是 anyOf 形状，补顶层 type 会把模型引向错误类型")
            assert props[name]["anyOf"] == \
                TAVILY_ANYOF_SCHEMA["properties"][name]["anyOf"], "anyOf 被改动"
            assert props[name]["description"], "原有描述必须保留"

    def test_normalize_keeps_declared_types(self):
        from client.tools.mcp_tools import normalize_schema

        props = normalize_schema(TAVILY_ANYOF_SCHEMA, "描述")["properties"]
        assert props["query"]["type"] == "string"
        assert props["max_results"]["type"] == "integer"

    def test_normalize_still_fills_bare_param(self):
        """真正「没有任何类型关键字」的参数才补 string（原规则在这里仍成立）"""
        from client.tools.mcp_tools import normalize_schema

        props = normalize_schema({"type": "object", "properties": {"q": {}}},
                                 "描述")["properties"]
        assert props["q"]["type"] == "string"
        assert props["q"]["description"]

    @pytest.mark.parametrize("param_spec,expected", [
        ({"anyOf": [{"type": "boolean"}, {"type": "null"}]}, bool),
        ({"anyOf": [{"enum": ["a"], "type": "string"}, {"type": "null"}]}, str),
        ({"anyOf": [{"type": "integer"}, {"type": "null"}]}, int),
        ({"oneOf": [{"type": "number"}, {"type": "null"}]}, float),
        ({"type": "boolean"}, bool),
        ({}, str),
    ])
    def test_python_type_handles_composites(self, param_spec, expected):
        from client.tools.mcp_tools import _python_type

        assert _python_type(param_spec) is expected

    def test_python_type_array_inside_anyof_keeps_items(self):
        """array 嵌在 anyOf 里也要保留 items（不得退化成裸 list）"""
        from client.tools.mcp_tools import _python_type

        got = _python_type({"anyOf": [{"type": "array",
                                       "items": {"type": "string"}},
                                      {"type": "null"}]})
        assert get_origin(got) is list
        assert get_args(got) == (str,)

    def test_signature_types_for_anyof_params(self):
        """Agently 反射出的参数类型必须与真实类型一致（bool / str，而不是一律 string）"""
        from client.tools.mcp_tools import build_signature, normalize_schema

        schema = normalize_schema(TAVILY_ANYOF_SCHEMA, "描述")
        sig = build_signature(schema)
        assert get_args(sig.parameters["exact_match"].annotation)[0] is bool
        assert get_args(sig.parameters["time_range"].annotation)[0] is str

    def test_registered_action_keeps_composite_shape(self, monkeypatch):
        """面向模型的那份 args_schema（chat_api.py:1468 拼 tools_defs 用它）不得改坏"""
        _config(monkeypatch, servers=[_server()])
        mgr = ActionManager()
        action = mgr.register_mcp_tool(
            name="mcp_tavily_tavily_search",
            desc="Search the web for current information on any topic",
            server_url="https://mcp.tavily.test/mcp",
            tool_name="tavily_search",
            args_schema=TAVILY_ANYOF_SCHEMA)

        props = action.args_schema["properties"]
        assert "type" not in props["exact_match"]
        assert "type" not in props["time_range"]
        assert action.args_schema["required"] == ["query"]

        serialized = json.dumps(action.args_schema, ensure_ascii=False)
        assert '"boolean"' in serialized and '"null"' in serialized, \
            "anyOf 分支在序列化后丢失，模型将看不到真实的可空布尔类型"


# ══ 1c. 非必填参数必须"看起来可省"，入参要兜底清洗 ══════════════════════
#
# 回归背景（2026-10-17 真机）：合成签名时**没给非必填参数默认值** → 15 个参数在
# Agently/模型眼里全是必填 → 模型给用不上的 enum 参数编了个空字符串，
# Tavily 服务端直接拒绝：
#   `Input should be 'day', 'week', 'month' or 'year' [input_value='', input_type=str]`
# 既有 39 个工具的签名来自真实函数、本来就有默认值，所以只有 MCP 工具踩到。

class TestOptionalParamsAndArgumentGuard:
    def test_non_required_params_get_none_default(self):
        from client.tools.mcp_tools import build_signature, normalize_schema

        schema = normalize_schema(TAVILY_ANYOF_SCHEMA, "描述")
        sig = build_signature(schema)
        assert sig.parameters["query"].default is inspect.Parameter.empty, \
            "必填参数不应有默认值"
        for name in ("max_results", "time_range", "exact_match"):
            assert sig.parameters[name].default is None, \
                f"{name} 非必填，必须给 None 默认值（否则模型以为必填、会编值）"

    def test_agently_sees_default_marker_in_description(self):
        """Agently 把 `Default: <值>` 追加进参数描述（AgentlyToolManager.py:212）——
        这是模型判断"可省"的唯一依据，必须真的出现"""
        import inspect as _inspect

        from client.tools.mcp_tools import build_signature, normalize_schema

        schema = normalize_schema(TAVILY_ANYOF_SCHEMA, "描述")
        sig = build_signature(schema)
        param = sig.parameters["time_range"]
        annotations = getattr(param.annotation, "__metadata__", ())
        rendered = ";".join([*[str(a) for a in annotations],
                             f"Default: {param.default}"])
        assert "Default: None" in rendered

    # ── 入参兜底清洗 ──

    def test_drops_empty_string_for_enum_param(self):
        """真机失败正是这一条：time_range="" 被服务端拒绝"""
        from client.tools.mcp_tools import sanitize_arguments

        props = TAVILY_ANYOF_SCHEMA["properties"]
        got = sanitize_arguments(TAVILY_ANYOF_SCHEMA,
                                 {"query": "比亚迪", "time_range": ""})
        assert got == {"query": "比亚迪"}, "非法空 enum 值应被丢弃"
        assert "" not in props["time_range"].get("enum", [])  # 前提："" 确实不在 enum

    def test_drops_empty_string_for_boolean_param(self):
        from client.tools.mcp_tools import sanitize_arguments

        got = sanitize_arguments(TAVILY_ANYOF_SCHEMA,
                                 {"query": "x", "exact_match": ""})
        assert got == {"query": "x"}

    def test_drops_none_when_null_not_allowed(self):
        from client.tools.mcp_tools import sanitize_arguments

        schema = {"type": "object",
                  "properties": {"q": {"type": "string"}}}
        assert sanitize_arguments(schema, {"q": None}) == {}

    def test_keeps_legitimate_values(self):
        from client.tools.mcp_tools import sanitize_arguments

        args = {"query": "比亚迪", "max_results": 3, "search_depth": "advanced",
                "topic": "news", "include_images": False, "include_domains": [],
                "exact_match": True, "time_range": "week", "country": ""}
        # country 是 string 型，空串合法 → 保留；boolean/array/enum 的合法值保留
        got = sanitize_arguments(TAVILY_ANYOF_SCHEMA, args)
        assert got["query"] == "比亚迪"
        assert got["max_results"] == 3
        assert got["exact_match"] is True
        assert got["time_range"] == "week"
        assert got["include_images"] is False
        assert got["include_domains"] == []

    def test_keeps_empty_string_for_plain_string_param(self):
        """裸 string 参数的空串是合法值，不得被误删"""
        from client.tools.mcp_tools import sanitize_arguments

        schema = {"type": "object", "properties": {"q": {"type": "string"}}}
        assert sanitize_arguments(schema, {"q": ""}) == {"q": ""}

    def test_keeps_none_when_null_allowed(self):
        from client.tools.mcp_tools import sanitize_arguments

        schema = {"type": "object",
                  "properties": {"q": {"anyOf": [{"type": "string"},
                                                 {"type": "null"}]}}}
        assert sanitize_arguments(schema, {"q": None}) == {"q": None}

    def test_unknown_params_passed_through(self):
        from client.tools.mcp_tools import sanitize_arguments

        assert sanitize_arguments(TAVILY_ANYOF_SCHEMA, {"weird": "x"}) == {"weird": "x"}

    def test_registered_call_sanitizes_before_mcp(self, monkeypatch):
        """端到端接线：注册出的 Action 必须真的清洗后再调 MCP"""
        captured = {}

        def _call_tool(self, tool_name, args=None, timeout=None):
            captured["args"] = args
            return _mcp_call_payload([{"title": "T", "url": "u", "content": "c"}])

        _patch_call_tool(monkeypatch, _call_tool)
        _config(monkeypatch, servers=[_server()])
        mgr = ActionManager()
        action = mgr.register_mcp_tool(
            name="mcp_tavily_tavily_search",
            desc="Search the web for current information on any topic",
            server_url="https://mcp.tavily.test/mcp",
            tool_name="tavily_search",
            args_schema=TAVILY_ANYOF_SCHEMA)
        mgr.call(action.name, query="比亚迪", time_range="", exact_match="")
        assert captured["args"] == {"query": "比亚迪"}


# ══ 2. register_mcp 的降级与幂等（§2.2）══════════════════════════════

class TestRegisterMcp:
    def test_registers_discovered_tools(self, monkeypatch):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})
        mgr = ActionManager()
        actions = mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp")
        assert sorted(a.name for a in actions) == ["mcp_tavily_extract", "mcp_tavily_search"]
        assert mgr.count() == 2

    def test_headers_none_is_accepted(self, monkeypatch):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mgr = ActionManager()
        assert len(mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp",
                                    headers=None)) == 1

    def test_connection_failure_returns_empty_never_raises(self, monkeypatch, caplog):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {})   # 发现不到任何工具（= 连接失败已降级）
        mgr = ActionManager()
        with caplog.at_level(logging.WARNING, logger=MCP_LOG):
            assert mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp") == []
        assert mgr.count() == 0
        assert caplog.text  # 应有失败 warning

    def test_idempotent_second_call_registers_nothing(self, monkeypatch):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mgr = ActionManager()
        assert len(mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp")) == 1
        assert mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp") == []
        assert mgr.count() == 1

    def test_name_collision_with_existing_action_is_skipped_not_raised(self, monkeypatch):
        """与既有 Action 重名 → 跳过并 warning，不破坏「绝不抛」"""
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mgr = ActionManager()

        def _placeholder():
            """占位"""

        mgr.register(_placeholder, name="mcp_tavily_search", desc="占位工具描述")
        assert mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp") == []
        assert mgr.count() == 1

    def test_tools_without_name_are_skipped(self, monkeypatch):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [{"description": "无名"}, SEARCH_TOOL]})
        mgr = ActionManager()
        assert len(mgr.register_mcp(name="tavily", url="https://mcp.tavily.test/mcp")) == 1


# ══ 3. mcp_tools.register（§2.5）═════════════════════════════════════

class TestMcpToolsRegister:
    def test_disabled_returns_zero(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, enabled=False, servers=[_server()])
        assert mcp_tools.register(manager) == 0
        assert manager.count() == EXPECTED_TOOL_COUNT

    def test_missing_section_returns_zero(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, present=False)
        assert mcp_tools.register(manager) == 0

    def test_enabled_registers_http_tools(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})
        assert mcp_tools.register(manager) == 2
        assert manager.count() == EXPECTED_TOOL_COUNT + 2

    def test_enabled_registers_stdio_tools(self, monkeypatch):
        """stdio 型 server（无 Tavily Key 时的通路验证路径）"""
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server(name="fs", stype="stdio")])
        _patch_list_tools(monkeypatch, {"fs": [{"name": "read_file",
                                                "description": "读取文件内容",
                                                "inputSchema": {"type": "object",
                                                                "properties": {}}}]})
        assert mcp_tools.register(manager) == 1
        assert manager.has("mcp_fs_read_file")

    def test_whitelist_filters_tools(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server(tools=["search"])])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})
        assert mcp_tools.register(manager) == 1
        assert manager.has("mcp_tavily_search")
        assert not manager.has("mcp_tavily_extract")

    def test_whitelist_unknown_name_skipped(self, monkeypatch, caplog):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server(tools=["nope"])])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        with caplog.at_level(logging.WARNING, logger=MCP_LOG):
            assert mcp_tools.register(manager) == 0
        assert "nope" in caplog.text

    def test_all_servers_failing_returns_zero(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server("a"), _server("b")])
        _patch_list_tools(monkeypatch, {})
        assert mcp_tools.register(manager) == 0
        assert manager.count() == EXPECTED_TOOL_COUNT

    def test_second_server_still_runs_after_first_fails(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server("dead"), _server("alive")])
        _patch_list_tools(monkeypatch, {"alive": [SEARCH_TOOL]})
        assert mcp_tools.register(manager) == 1
        assert manager.has("mcp_alive_search")

    def test_missing_mcp_package_returns_zero(self, monkeypatch, caplog):
        """惰性依赖：缺 `mcp` 包 → 返回 0，不阻断启动（§2.4）"""
        import builtins

        from client.tools import mcp_tools

        real_import = builtins.__import__

        def _fake_import(name, *a, **kw):
            if name == "mcp" or name.startswith("mcp."):
                raise ImportError("No module named 'mcp'")
            return real_import(name, *a, **kw)

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        monkeypatch.setattr(builtins, "__import__", _fake_import)
        with caplog.at_level(logging.WARNING, logger=MCP_LOG):
            assert mcp_tools.register(manager) == 0
        assert "mcp" in caplog.text

    def test_registered_names_lists_mcp_tools(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})
        mcp_tools.register(manager)
        assert sorted(mcp_tools.registered_names()) == ["mcp_tavily_extract",
                                                       "mcp_tavily_search"]

    def test_registered_names_empty_when_disabled(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, enabled=False)
        assert mcp_tools.registered_names() == []


class TestMcpBackgroundDiscovery:
    def test_importing_tools_does_not_discover_mcp(self) -> None:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", "\n".join([
                "from unittest.mock import patch",
                "from client.services import mcp_client",
                "config = {'enabled': True, 'servers': [{'name': 'stockdata', 'label': '行情', "
                "'type': 'http', 'url': 'http://127.0.0.1:1', 'timeout': 30}]}",
                "with patch.object(mcp_client, 'load_mcp_config', return_value=config), "
                "patch.object(mcp_client.MCPClient, 'list_tools') as discover:",
                "    import client.tools",
                "    discover.assert_not_called()",
            ])],
            capture_output=True, text=True, encoding="utf-8", timeout=15, check=False,
        )
        assert result.returncode == 0, result.stderr

    def test_servers_discover_independently_and_retry_restores_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.app import role_agents
        from client.app.settings_api import settings_bp
        from client.tools import mcp_runtime

        slow_started, release_slow = Event(), Event()
        calls: list[str] = []
        old_charles = object()
        monkeypatch.setattr(role_agents, "_role_agents", {"charles-data": old_charles, "zoe-analysis": object()})
        zoe = role_agents.get_role_agent("zoe-analysis")
        monkeypatch.setattr(mcp_runtime, "_states", {})
        _config(monkeypatch, servers=[_server("stockdata"), _server()])

        def discover(client: MCPClient, timeout: int | None = None) -> list[dict]:
            calls.append(client.name)
            if client.name == "stockdata":
                if calls.count("stockdata") == 1:
                    slow_started.set()
                    assert release_slow.wait(timeout=8)
                    raise TimeoutError("http://private.invalid/token")
                return [{**SEARCH_TOOL, "name": "stock_fund_flow"}]
            return [SEARCH_TOOL]

        monkeypatch.setattr(MCPClient, "discover_tools", discover)
        app = Flask(__name__)
        app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
        client = app.test_client()
        path = "/api/local/settings/mcp"

        def wait_for(name: str, status: str) -> dict:
            deadline = monotonic() + 4
            while monotonic() < deadline:
                servers = client.get(path).get_json()["data"]["servers"]
                server = next(item for item in servers if item["name"] == name)
                if server["status"] == status:
                    return server
                sleep(0.01)
            pytest.fail(f"{name} 未进入状态 {status}")

        mcp_runtime.start_discovery()
        try:
            assert slow_started.wait(timeout=4)
            assert wait_for("tavily", "ready")["tool_count"] == 1
            pending = client.post(f"{path}/retry", json={"name": "stockdata"})
            assert pending.status_code == 202
            assert pending.get_json()["data"]["status"] == "connecting"
            assert calls.count("stockdata") == 1
        finally:
            release_slow.set()

        failure = wait_for("stockdata", "failed")
        assert "超时" in failure["message"]
        assert "private.invalid" not in str(failure)
        assert role_agents.get_role_agent("charles-data") is old_charles

        assert client.post(f"{path}/retry", json={"name": "stockdata"}).status_code == 202
        assert wait_for("stockdata", "ready")["tool_count"] == 1
        assert manager.has("mcp_stockdata_stock_fund_flow")
        assert "charles-data" not in role_agents._role_agents
        assert role_agents.get_role_agent("zoe-analysis") is zoe

        assert client.post(f"{path}/retry", json={"name": "unknown"}).status_code == 404
        assert client.post(f"{path}/retry", json={"url": "https://example.test"}).status_code == 400


# ══ 4. 标签 / 超时注入（§2.3）════════════════════════════════════════

class TestSyncLabels:
    def test_injects_label_and_timeout(self, monkeypatch):
        from client.app.chat_api import TOOL_LABELS, TOOL_TIMEOUTS
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server()])          # timeout 缺省 30
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mcp_tools.register(manager)
        assert mcp_tools.sync_labels() >= 1

        assert TOOL_LABELS["mcp_tavily_search"] == "Tavily·search"
        assert TOOL_TIMEOUTS["mcp_tavily_search"] == 35          # timeout(30) + 5 余量
        assert TOOL_TIMEOUTS["mcp_tavily_search"] > 30
        assert TOOL_TIMEOUTS["mcp_tavily_search"] >= 31          # spec §2.3 的断言口径

    @pytest.mark.parametrize("server_timeout,expected", [
        (1, 6), (20, 25), (30, 35), (300, 305),
    ])
    def test_timeout_is_server_timeout_plus_five(self, monkeypatch, server_timeout,
                                                 expected):
        """注入值恒为 `server timeout + 5`（桥接余量）—— 与 §2.3 的 `>= 31`
        口径是两件事：`>= 31` 只在缺省 30s 时成立，自定义超时按 +5 计算。"""
        from client.app.chat_api import TOOL_TIMEOUTS
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server(timeout=server_timeout)])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mcp_tools.register(manager)
        mcp_tools.sync_labels()
        assert TOOL_TIMEOUTS["mcp_tavily_search"] == expected
        assert TOOL_TIMEOUTS["mcp_tavily_search"] > server_timeout

    def test_label_uses_configured_label(self, monkeypatch):
        from client.app.chat_api import TOOL_LABELS
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server(label="联网搜索")])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mcp_tools.register(manager)
        mcp_tools.sync_labels()
        assert TOOL_LABELS["mcp_tavily_search"] == "联网搜索·search"

    def test_setdefault_never_overwrites_existing(self, monkeypatch):
        from client.app.chat_api import TOOL_LABELS, TOOL_TIMEOUTS
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mcp_tools.register(manager)
        TOOL_LABELS["mcp_tavily_search"] = "既有标签"
        TOOL_TIMEOUTS["mcp_tavily_search"] = 999
        mcp_tools.sync_labels()
        assert TOOL_LABELS["mcp_tavily_search"] == "既有标签"
        assert TOOL_TIMEOUTS["mcp_tavily_search"] == 999

    def test_idempotent(self, monkeypatch):
        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mcp_tools.register(manager)
        mcp_tools.sync_labels()
        mcp_tools.sync_labels()   # 第二次不应抛、不应改坏
        assert manager.count() == EXPECTED_TOOL_COUNT + 1

    def test_chat_api_unavailable_stages_pending_then_retries(self, monkeypatch):
        """环形导入边界（§2.3）：chat_api 未就绪 → 暂存，等幂等重试"""
        import builtins

        from client.tools import mcp_tools

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        mcp_tools.register(manager)

        real_import = builtins.__import__

        def _fake_import(name, *a, **kw):
            if name == "client.app.chat_api":
                raise ImportError("partially initialized module")
            return real_import(name, *a, **kw)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        assert mcp_tools.sync_labels() == 0
        assert "mcp_tavily_search" in mcp_tools._PENDING_LABELS

        monkeypatch.setattr(builtins, "__import__", real_import)
        from client.app.chat_api import TOOL_LABELS

        assert mcp_tools.sync_labels() == 1
        assert TOOL_LABELS["mcp_tavily_search"] == "Tavily·search"

    def test_pending_is_drained(self, monkeypatch):
        from client.tools import mcp_tools

        mcp_tools._PENDING_LABELS["mcp_x_y"] = "L·y"
        mcp_tools._PENDING_TIMEOUTS["mcp_x_y"] = 31
        _config(monkeypatch, enabled=False)
        mcp_tools.sync_labels()
        assert mcp_tools._PENDING_LABELS == {}


# ══ 5. 注册入口 register_mcp_tools（§2.5）════════════════════════════

class TestRegisterMcpToolsEntry:
    def test_disabled_keeps_tool_count(self, monkeypatch):
        _config(monkeypatch, enabled=False, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        assert tools_pkg.register_mcp_tools() == 0
        assert manager.count() == EXPECTED_TOOL_COUNT

    def test_missing_mcp_section_keeps_count(self, monkeypatch):
        _config(monkeypatch, present=False)
        assert tools_pkg.register_mcp_tools() == 0
        assert manager.count() == EXPECTED_TOOL_COUNT

    def test_enabled_increases_count_and_registers_tools(self, monkeypatch):
        """角色池已由 SKILL 声明，注册入口只负责把工具注册进 manager"""
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})

        assert tools_pkg.register_mcp_tools() == 2
        assert manager.count() == EXPECTED_TOOL_COUNT + 2
        assert manager.has("mcp_tavily_search")
        assert manager.has("mcp_tavily_extract")

    def test_idempotent(self, monkeypatch):
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        assert tools_pkg.register_mcp_tools() == 1
        assert tools_pkg.register_mcp_tools() == 0    # 第二次不新增
        assert manager.count() == EXPECTED_TOOL_COUNT + 1
        assert manager.has("mcp_tavily_search")

    def test_tool_count_increases_when_enabled(self, monkeypatch):
        """spec §3 验收：开启后 `manager.count() == 39 + N` 且 `N >= 1`"""
        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})
        assert manager.count() == EXPECTED_TOOL_COUNT  # 前置：基线就是 39

        n = tools_pkg.register_mcp_tools()
        assert n >= 1
        assert manager.count() == EXPECTED_TOOL_COUNT + n

    def test_labels_present_for_all_registered(self, monkeypatch):
        """开启后 `test_every_tool_has_server_label` 的口径仍成立（§2.3）"""
        from client.app.chat_api import TOOL_LABELS

        _config(monkeypatch, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL, EXTRACT_TOOL]})
        tools_pkg.register_mcp_tools()
        missing = [n for n in manager.names() if n not in TOOL_LABELS]
        assert not missing, f"缺标签: {missing}"

    def test_no_new_actions_when_disabled_regardless_of_config(self, monkeypatch):
        """回退条款：开关置回 false = 一键回到现状"""
        _config(monkeypatch, enabled=False, servers=[_server()])
        _patch_list_tools(monkeypatch, {"tavily": [SEARCH_TOOL]})
        tools_pkg.register_mcp_tools()
        assert not any(n.startswith("mcp_") for n in manager.names())


# ══ 6. 三级降级链（§2.6）══════════════════════════════════════════════

def _fake_agently(results=None, error=None):
    async def _search(query, max_results=5):
        if error is not None:
            raise error
        return results

    inst = MagicMock()
    inst.search = _search
    return inst


def _register_fake_mcp_search(mgr=None, *, payload=None, error=None):
    """把二级工具直接注册进 manager（绕过传输层，专测链路选择与映射）"""
    mgr = mgr or manager
    name = "mcp_tavily_search"

    def _fn(query="", max_results=5):
        """假 MCP 搜索"""
        if error is not None:
            raise error
        return payload

    mgr.register(_fn, name=name, desc="假 MCP 搜索工具（测试用）",
                 args_schema={"type": "object",
                              "properties": {"query": {"type": "string",
                                                       "description": "关键词"}}},
                 tags=["mcp", "fake"])
    return name


def _fallback_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == SEARCH_LOG]


class TestSearchFallbackChain:
    def test_only_registered_tavily_actions_receive_search(self, monkeypatch: pytest.MonkeyPatch) -> None:
        names = {"mcp_a_search", "mcp_stockdata_search"}
        monkeypatch.setattr(manager, "has", names.__contains__)
        assert search_mod._pick_mcp_search_tool() is None
        names.add("mcp_tavily_tavily_search")
        assert search_mod._pick_mcp_search_tool() == "mcp_tavily_tavily_search"

    def test_chain_disabled_returns_no_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """关闭链路时只采集 Agently 的阶段状态。"""
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: False)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently([{"title": "T", "url": "u", "snippet": "s"}]))
        result = search_mod.web_search(query="x")
        assert result == {"data": [{"title": "T", "url": "u", "snippet": "s"}], "total": 1,
                          "search_statuses": {"agently": "returned"}}

    def test_chain_disabled_does_not_touch_manager(self, monkeypatch):
        """关闭时不得去查 MCP 工具（默认路径零副作用）"""
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: False)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently([{"title": "T", "url": "u", "snippet": "s"}]))

        def _boom():
            raise AssertionError("关闭态不应选择二级工具")

        monkeypatch.setattr(search_mod, "_pick_mcp_search_tool", _boom)
        assert search_mod.web_search(query="x")["total"] == 1

    def test_mcp_chain_enabled_seam_reads_config(self, monkeypatch):
        monkeypatch.delenv("QTRADER_DISABLE_MCP", raising=False)
        _config(monkeypatch, enabled=True)
        assert search_mod.mcp_chain_enabled() is True
        _config(monkeypatch, enabled=False)
        assert search_mod.mcp_chain_enabled() is False

    def test_mcp_chain_enabled_is_false_on_error(self, monkeypatch):
        monkeypatch.setattr(app_config, "load_settings",
                            lambda force=False: (_ for _ in ()).throw(RuntimeError("x")))
        assert search_mod.mcp_chain_enabled() is False

    # ── provider 字段（只出现在「有结果」分支）──

    def test_provider_agently(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently([{"title": "T", "url": "u", "snippet": "s"}]))
        assert search_mod.web_search(query="x")["provider"] == "agently"

    def test_agently_preserves_links_from_ddgs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: False)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently([{"title": "交易所", "href": "https://www.sse.com.cn/", "body": "摘要"}]))

        result = search_mod.web_search(query="公开规则")

        assert result["data"] == [{"title": "交易所", "url": "https://www.sse.com.cn/", "snippet": "摘要"}]

    def test_provider_tavily_mcp(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        _register_fake_mcp_search(payload=_mcp_call_payload(
            [{"title": "T", "url": "u", "content": "c"}]))
        result = search_mod.web_search(query="x")
        assert result["provider"] == "tavily_mcp"
        assert result["data"] == [{"title": "T", "url": "u", "snippet": "c"}]
        assert result["total"] == 1

    def test_provider_ddgs(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b"}])
        result = search_mod.web_search(query="x")
        assert result["provider"] == "ddgs"
        assert result["data"] == [{"title": "T", "url": "u", "snippet": "b"}]

    def test_entry_items_always_exactly_three_keys(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b",
                                           "extra": 1}])
        result = search_mod.web_search(query="x")
        assert all(set(i) == {"title", "url", "snippet"} for i in result["data"])

    # ── 四类降级原因各产生一条事件（§3 验收口径）──

    def test_fallback_reason_error(self, monkeypatch, caplog):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently(error=RuntimeError("后端全挂")))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__", lambda q, n: [])
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            search_mod.web_search(query="x")
        lines = _fallback_lines(caplog)
        # 顺序调整后：Tavily 级先行，失败/不可用即降 Agently；Agently 报错再降 ddgs
        assert "[search-fallback] from=agently to=ddgs reason=error" in lines

    def test_fallback_reason_timeout(self, monkeypatch, caplog):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently(error=asyncio.TimeoutError()))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__", lambda q, n: [])
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            search_mod.web_search(query="x")
        assert "[search-fallback] from=agently to=ddgs reason=timeout" \
            in _fallback_lines(caplog)

    def test_fallback_reason_empty(self, monkeypatch, caplog):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently([]))
        _register_fake_mcp_search(payload=_mcp_call_payload([]))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b"}])
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            search_mod.web_search(query="x")
        lines = _fallback_lines(caplog)
        assert "[search-fallback] from=tavily_mcp to=agently reason=empty" in lines
        assert "[search-fallback] from=agently to=ddgs reason=empty" in lines

    def test_fallback_reason_parse(self, monkeypatch, caplog):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        _register_fake_mcp_search(payload=_mcp_call_payload(None, text="不是 JSON"))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b"}])
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            search_mod.web_search(query="x")
        assert "[search-fallback] from=tavily_mcp to=agently reason=parse" \
            in _fallback_lines(caplog)

    def test_fallback_reason_missing_dep(self, monkeypatch, caplog):
        import builtins

        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__", None)

        real_import = builtins.__import__

        def _fake_import(name, *a, **kw):
            if name == "ddgs" or name.startswith("ddgs."):
                raise ImportError("No module named 'ddgs'")
            return real_import(name, *a, **kw)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            result = search_mod.web_search(query="x")
        assert "[search-fallback] from=ddgs to=none reason=missing_dep" \
            in _fallback_lines(caplog)
        assert result["search_statuses"]["ddgs"] == "missing_dep"

    def test_mcp_error_falls_through_to_ddgs(self, monkeypatch, caplog):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        _register_fake_mcp_search(error=RuntimeError("MCP 挂了"))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b"}])
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            result = search_mod.web_search(query="x")
        assert result["provider"] == "ddgs"
        assert "[search-fallback] from=tavily_mcp to=agently reason=error" \
            in _fallback_lines(caplog)

    def test_mcp_not_ok_body_falls_through(self, monkeypatch, caplog):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        _register_fake_mcp_search(payload={"ok": False, "error": "超时"})
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b"}])
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            search_mod.web_search(query="x")
        assert "[search-fallback] from=tavily_mcp to=agently reason=error" \
            in _fallback_lines(caplog)

    # ── 入参和错误证据契约 ──

    def test_missing_query_has_no_provider(self):
        assert search_mod.web_search(query="   ") == {"error": "缺少参数: query"}

    def test_all_levels_empty_returns_no_result_error(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently([]))
        _register_fake_mcp_search(payload=_mcp_call_payload([]))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__", lambda q, n: [])
        result = search_mod.web_search(query="没有结果的关键词")
        assert result == {"error": "公网搜索没有返回候选。",
                          "search_statuses": {"tavily_mcp": "empty", "agently": "empty", "ddgs": "empty"}}

    def test_chain_disabled_error_does_not_expose_upstream_detail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: False)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE",
                            _fake_agently(error=RuntimeError("所有搜索后端均失败")))
        result = search_mod.web_search(query="x")
        assert result == {"error": "公网搜索失败。", "search_statuses": {"agently": "error"}}

    def test_no_asyncio_run_in_source(self):
        """§2.4 不变量 1：调用线程内禁止 asyncio 的 run 入口"""
        assert "asyncio.run(" not in inspect.getsource(search_mod)

    def test_register_includes_both_search_actions(self) -> None:
        mgr = ActionManager()
        assert search_mod.register(mgr) == 2
        assert mgr.names() == ["web_search", "search_deepseek_news"]


# ══ 6b. 链路顺序与内建级硬超时（2026-10-19 契约修订）════════════════════

class TestChainOrderAndAgentlyTimeout:
    """链路调整为「Tavily MCP → Agently 内建 → ddgs」，且内建级加硬超时

    背景：原顺序把 Agently 内建放一级，其 `backend="auto"` 底层仍是 ddgs 的
    多引擎串行，网络不通时逐引擎超时叠加（实测 3 分 14 秒），把角色拖到超时上限；
    且它与三级 ddgs 同源，失败必然重复。现改为 Tavily 优先 + 内建级设硬超时。
    """

    def test_agently_timeout_constant(self):
        assert search_mod.AGENTLY_TIMEOUT == 10

    def test_tavily_is_tried_before_agently(self, monkeypatch):
        """Tavily 命中后不得再调 Agently（顺序：Tavily 优先）"""
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        agently_called = {"n": 0}

        def _mcp(query, n):
            return _mcp_call_payload([{"title": "T", "url": "u", "content": "c"}])

        def _pick():
            return "mcp_fake_search"

        async def _agently(query, max_results=5):
            agently_called["n"] += 1
            return [{"title": "A", "url": "u2", "snippet": "s"}]

        monkeypatch.setattr(search_mod, "_mcp_search", _mcp)
        monkeypatch.setattr(search_mod, "_pick_mcp_search_tool", _pick)
        inst = MagicMock()
        inst.search = _agently
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", inst)

        result = search_mod.web_search(query="x")
        assert result["provider"] == "tavily_mcp"
        assert agently_called["n"] == 0, "Tavily 命中后不应再调 Agently"

    def test_agently_timeout_falls_through_to_ddgs(self, monkeypatch, caplog):
        """内建级挂死时必须在硬超时内放弃并降级（不得拖长工具轮次）"""
        import time as _time

        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "_pick_mcp_search_tool", lambda: None)
        monkeypatch.setattr(search_mod, "AGENTLY_TIMEOUT", 0.3)

        async def _hang(query, max_results=5):
            await asyncio.sleep(10)
            return []

        inst = MagicMock()
        inst.search = _hang
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", inst)
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "u", "body": "b"}])

        started = _time.monotonic()
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            result = search_mod.web_search(query="x")
        elapsed = _time.monotonic() - started

        assert elapsed < 2, f"内建级硬超时未生效（耗时 {elapsed:.1f}s）"
        assert result["provider"] == "ddgs"
        assert "[search-fallback] from=agently to=ddgs reason=timeout" \
            in _fallback_lines(caplog)


# ══ 6c. 同质搜索去重（2026-10-19）════════════════════════════════════

class TestSearchDedup:
    """同一 query 在窗口内复用上次结果，打断「反复搜同一问题」的循环"""

    def _install_chain(self, monkeypatch, calls):
        def _mcp(query, n):
            calls.append(query)
            return _mcp_call_payload([{"title": query, "url": "u", "content": "c"}])

        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "_mcp_search", _mcp)
        monkeypatch.setattr(search_mod, "_pick_mcp_search_tool", lambda: "mcp_fake")

    def test_same_query_reuses_result(self, monkeypatch):
        calls: list[str] = []
        self._install_chain(monkeypatch, calls)
        first = search_mod.web_search(query="同一问题")
        second = search_mod.web_search(query="同一问题")
        assert calls == ["同一问题"], "第二次同 query 不应再检索"
        assert second == {**first, "search_cached": True}

    def test_different_query_not_deduped(self, monkeypatch):
        calls: list[str] = []
        self._install_chain(monkeypatch, calls)
        search_mod.web_search(query="问题甲")
        search_mod.web_search(query="问题乙")
        assert calls == ["问题甲", "问题乙"]

    def test_cached_result_is_isolated_copy(self, monkeypatch):
        calls: list[str] = []
        self._install_chain(monkeypatch, calls)
        first = search_mod.web_search(query="隔离测试")
        first["data"][0]["title"] = "被调用方改坏"
        second = search_mod.web_search(query="隔离测试")
        assert second["data"][0]["title"] == "隔离测试", \
            "缓存必须返回副本，不能被调用方污染"

    def test_expired_entry_triggers_new_search(self, monkeypatch):
        calls: list[str] = []
        self._install_chain(monkeypatch, calls)
        monkeypatch.setattr(search_mod, "DEDUP_TTL", 0.0)  # 立即过期
        search_mod.web_search(query="会过期的")
        search_mod.web_search(query="会过期的")
        assert calls == ["会过期的", "会过期的"], "TTL 过期后应重新检索"


# ══ 7. DDGS 三级：硬超时与映射（§2.6）════════════════════════════════

class TestDdgsLevel:
    def test_maps_href_and_body(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__",
                            lambda q, n: [{"title": "T", "href": "https://u", "body": "B"}])
        assert search_mod.web_search(query="x")["data"] == [
            {"title": "T", "url": "https://u", "snippet": "B"}]

    def test_hard_timeout_is_five_seconds(self, monkeypatch, caplog):
        """ddgs 真挂死时必须在 5s 内放弃（不得拖长工具轮次）"""
        import time as _time

        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))

        def _hang(q, n):
            _time.sleep(30)
            return []

        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__", _hang)
        started = _time.monotonic()
        with caplog.at_level(logging.WARNING, logger=SEARCH_LOG):
            result = search_mod.web_search(query="x")
        elapsed = _time.monotonic() - started
        assert elapsed < 8, f"ddgs 硬超时未生效（耗时 {elapsed:.1f}s）"
        assert result["search_statuses"]["ddgs"] == "timeout"
        assert "[search-fallback] from=ddgs to=none reason=timeout" \
            in _fallback_lines(caplog)

    def test_timeout_constant(self):
        assert search_mod.DDGS_TIMEOUT == 5

    def test_missing_fields_default_empty(self, monkeypatch):
        monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: True)
        monkeypatch.setattr(search_mod, "__SEARCH_INSTANCE", _fake_agently(None))
        monkeypatch.setattr(search_mod, "__DDGS_SEARCH__", lambda q, n: [{"href": "u"}])
        assert search_mod.web_search(query="x")["data"][0] == {
            "title": "", "url": "u", "snippet": ""}
