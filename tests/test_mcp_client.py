"""MCP 客户端 / 同步↔异步桥接 / 配置解析测试（spec 88 §2.1 §2.4）

覆盖 spec 88 §3 验收标准要求的五类：`connect_http` / `list_tools` / `call_tool` /
超时 / 连接失败降级，并逐条断言「失败返回 `[]` 或错误体，**绝不抛**」。

设计约束（与 spec 88 §2.4 一致）：
- 全部用 fake session（monkeypatch `MCPClient._open_session`），**不打网络**；
- **不依赖 `mcp` 包已安装** —— 真实 SDK 只在 `_open_session` 内部惰性 import，
  本文件整体替换该缝，因此缺包也能跑（这是可导入性不变量的守卫）。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import time
from contextlib import asynccontextmanager

import pytest

pytestmark = pytest.mark.unit

from client.services import app_config, mcp_client
from client.services.mcp_client import (
    DEFAULT_TIMEOUT,
    MCPBridge,
    MCPClient,
    load_mcp_config,
    mcp_enabled,
)

LOG = "client.services.mcp_client"


# ══ 测试替身：三个最小对象，形状对齐真实 MCP SDK 的返回类型 ══════════

class _Tool:
    def __init__(self, name, description=None, inputSchema=None):
        self.name = name
        self.description = description
        # 刻意不做默认填充：`_normalize_tool` 必须自己把缺失的 inputSchema
        # 兜成 {}，这里若替它填了就等于绕过了被测行为
        self.inputSchema = inputSchema


class _ListResult:
    def __init__(self, tools):
        self.tools = tools


class _TextBlock:
    def __init__(self, text):
        self.type = "text"
        self.text = text


class _CallResult:
    def __init__(self, content=None, isError=False, structuredContent=None):
        self.content = content if content is not None else []
        self.isError = isError
        if structuredContent is not None:
            self.structuredContent = structuredContent


class _FakeSession:
    def __init__(self, *, tools=None, call_result=None, error=None, delay=0.0,
                 init_error=None, list_result=None):
        self._tools = tools or []
        self._list_result = list_result
        self._call_result = call_result
        self._error = error
        self._delay = delay
        self._init_error = init_error
        self.calls: list[tuple] = []

    async def initialize(self):
        if self._init_error is not None:
            raise self._init_error

    async def list_tools(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return self._list_result if self._list_result is not None \
            else _ListResult(self._tools)

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return self._call_result


def _install_session(monkeypatch, session: _FakeSession):
    """把 MCPClient 的会话缝替换为返回 fake session 的异步上下文管理器

    刻意复刻真实 `_open_session` 的生命周期 —— 先 `initialize()` 再交出会话，
    否则 `init_error`（连接失败）这类用例会假绿。
    """

    @asynccontextmanager
    async def _open(self):
        await session.initialize()
        yield session

    monkeypatch.setattr(MCPClient, "_open_session", _open)
    return session


@pytest.fixture(autouse=True)
def _isolate_bridge():
    """每个用例后用掉桥接单例：不留后台事件循环线程、不跨用例串状态"""
    yield
    MCPBridge.reset()


# ══ 1. 桥接（§2.4 不变量 2）══════════════════════════════════════════

class TestBridge:
    def test_singleton(self):
        assert MCPBridge.instance() is MCPBridge.instance()

    def test_returns_coroutine_result(self):
        async def _work():
            return 42

        assert MCPBridge.instance().run(_work, timeout=5) == 42

    def test_propagates_exception(self):
        async def _boom():
            raise RuntimeError("桥接内异常")

        with pytest.raises(RuntimeError, match="桥接内异常"):
            MCPBridge.instance().run(_boom, timeout=5)

    def test_hard_timeout_raises(self):
        """result(timeout=...) 超时 → concurrent.futures.TimeoutError（§2.4）"""
        async def _hang():
            await asyncio.sleep(30)

        started = time.monotonic()
        with pytest.raises(concurrent.futures.TimeoutError):
            MCPBridge.instance().run(_hang, timeout=0.3)
        assert time.monotonic() - started < 5, "超时未在预期时间内返回"

    def test_timeout_cancels_the_task(self):
        """超时必须取消协程，不能让它在后台一直跑（§2.4）"""
        state: dict = {}

        async def _hang():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise

        with pytest.raises(concurrent.futures.TimeoutError):
            MCPBridge.instance().run(_hang, timeout=0.3)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not state.get("cancelled"):
            time.sleep(0.02)
        assert state.get("cancelled") is True, "超时后协程未被取消"

    def test_pump_thread_is_daemon_and_named(self):
        async def _work():
            return None

        MCPBridge.instance().run(_work, timeout=5)
        names = [t.name for t in __import__("threading").enumerate() if t.is_alive()]
        assert "mcp-async-pump" in names

    def test_coroutine_created_inside_pump_thread(self):
        """协程对象必须在桥接线程内创建并 await（§2.4 不变量 2）"""
        async def _whoami():
            import threading
            return threading.current_thread().name

        assert MCPBridge.instance().run(_whoami, timeout=5) == "mcp-async-pump"

    def test_reset_shuts_down_loop(self):
        async def _work():
            return None

        bridge = MCPBridge.instance()
        bridge.run(_work, timeout=5)
        MCPBridge.reset()
        assert MCPBridge.instance() is not bridge

    def test_no_asyncio_run_in_source(self):
        """§2.4 不变量 1：本模块（调用线程侧）禁止出现 asyncio.run"""
        assert "asyncio.run(" not in inspect.getsource(mcp_client)


# ══ 2. connect_http / connect_stdio（§2.4 公开签名）═══════════════════

class TestConnect:
    def test_connect_http_attributes(self):
        c = MCPClient.connect_http("tavily", "https://example.test/mcp", timeout=12)
        assert c.name == "tavily"
        assert c.transport == "http"
        assert c.url == "https://example.test/mcp"
        assert c.headers == {}
        assert c.timeout == 12

    def test_connect_http_headers_default_none_becomes_empty_dict(self):
        assert MCPClient.connect_http("s", "u", headers=None).headers == {}

    def test_connect_http_does_not_touch_network(self, monkeypatch):
        """connect_* 只记录配置、不建连接（惰性）；建连接发生在 list_tools/call_tool"""
        def _explode(self):  # pragma: no cover - 被调用即失败
            raise AssertionError("connect_http 不应建立会话")

        monkeypatch.setattr(MCPClient, "_open_session", _explode)
        MCPClient.connect_http("s", "https://example.test/mcp")  # 不应抛

    def test_connect_stdio_attributes(self):
        c = MCPClient.connect_stdio("fs", "npx.cmd", args=["-y", "server"], timeout=7)
        assert (c.name, c.transport, c.command, c.args, c.timeout) == (
            "fs", "stdio", "npx.cmd", ["-y", "server"], 7)

    def test_connect_stdio_args_default_empty(self):
        assert MCPClient.connect_stdio("fs", "npx.cmd").args == []

    def test_connect_stdio_env_default_empty(self):
        assert MCPClient.connect_stdio("fs", "npx.cmd").env == {}

    def test_connect_stdio_env_passed(self):
        c = MCPClient.connect_stdio("fs", "npx.cmd", env={"A": "1"})
        assert c.env == {"A": "1"}

    def test_timeout_is_clamped(self):
        assert MCPClient.connect_http("s", "u", timeout=0).timeout == 1
        assert MCPClient.connect_http("s", "u", timeout=99999).timeout == 300
        assert MCPClient.connect_http("s", "u", timeout="abc").timeout == DEFAULT_TIMEOUT

    def test_close_is_idempotent_noop(self):
        c = MCPClient.connect_http("s", "u")
        c.close()
        c.close()  # 第二次不应抛


class TestStdioEnvReachesSdk:
    """`_open_session` 必须把 env 传给 StdioServerParameters

    漏传是本改动最容易犯的错：配置解析全绿、工具也能注册，但子进程收不到
    `ENABLE_EASTMONEY_PATCH` 之类的开关，表现为"配置没生效但没有任何报错"。
    这里用 monkeypatch 替换真实 SDK 的传输函数，不启动子进程。
    """

    def test_open_session_passes_env(self, monkeypatch):
        import mcp
        stdio_mod = pytest.importorskip("mcp.client.stdio")

        captured = {}

        class _Params:
            def __init__(self, **kwargs):
                captured["params"] = kwargs

        class _FakeSession:
            def __init__(self, *args):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def initialize(self):
                return None

        @asynccontextmanager
        async def _stdio_client(params):
            yield ("read", "write")

        monkeypatch.setattr(stdio_mod, "StdioServerParameters", _Params)
        monkeypatch.setattr(stdio_mod, "stdio_client", _stdio_client)
        monkeypatch.setattr(mcp, "ClientSession", _FakeSession)

        client = MCPClient.connect_stdio("s", "uvx", env={"A": "1"})

        def _use():
            async def _go():
                async with client._open_session():
                    return None
            return _go()

        MCPBridge.instance().run(_use, timeout=5)
        assert captured["params"]["env"] == {"A": "1"}


# ══ 3. list_tools（§2.4：失败 → []，绝不抛）══════════════════════════

class TestListTools:
    def test_normalizes_tools(self, monkeypatch):
        schema = {"type": "object", "properties": {"query": {"type": "string"}}}
        _install_session(monkeypatch, _FakeSession(tools=[
            _Tool("search", "搜索", schema),
        ]))
        got = MCPClient.connect_http("tavily", "u").list_tools()
        assert got == [{"name": "search", "description": "搜索", "inputSchema": schema}]

    def test_accepts_dict_shaped_tools(self, monkeypatch):
        _install_session(monkeypatch, _FakeSession(tools=[
            {"name": "search", "description": "d", "inputSchema": {"type": "object"}},
        ]))
        assert MCPClient.connect_http("t", "u").list_tools()[0]["name"] == "search"

    def test_missing_fields_become_empty(self, monkeypatch):
        _install_session(monkeypatch, _FakeSession(tools=[_Tool("t")]))
        got = MCPClient.connect_http("t", "u").list_tools()[0]
        assert got == {"name": "t", "description": "", "inputSchema": {}}

    def test_no_tools_returns_empty_list(self, monkeypatch):
        _install_session(monkeypatch, _FakeSession(tools=[]))
        assert MCPClient.connect_http("t", "u").list_tools() == []

    def test_connection_failure_degrades_to_empty(self, monkeypatch, caplog):
        """连接失败（如 DNS/拒绝连接）→ [] + warning，绝不抛（§3）"""
        session = _FakeSession(init_error=ConnectionError("Connection refused"))
        _install_session(monkeypatch, session)
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert MCPClient.connect_http("t", "u").list_tools() == []
        assert "工具发现失败" in caplog.text

    def test_session_error_degrades_to_empty(self, monkeypatch, caplog):
        _install_session(monkeypatch, _FakeSession(error=RuntimeError("500")))
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert MCPClient.connect_http("t", "u").list_tools() == []
        assert "工具发现失败" in caplog.text

    def test_asyncio_timeout_degrades_to_empty(self, monkeypatch, caplog):
        _install_session(monkeypatch, _FakeSession(error=asyncio.TimeoutError()))
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert MCPClient.connect_http("t", "u").list_tools() == []
        assert "工具发现失败" in caplog.text

    def test_bridge_hard_timeout_degrades_to_empty(self, monkeypatch, caplog):
        """挂死的服务端：桥接硬超时生效 → []，不拖死调用线程"""
        _install_session(monkeypatch, _FakeSession(delay=30))
        with caplog.at_level(logging.WARNING, logger=LOG):
            started = time.monotonic()
            assert MCPClient.connect_http("t", "u", timeout=1).list_tools() == []
        assert time.monotonic() - started < 10

    def test_importerror_when_package_missing(self, monkeypatch, caplog):
        """`mcp` 包缺失 → [] + warning（惰性依赖契约，§2.4）"""
        import builtins
        real_import = builtins.__import__

        def _fake_import(name, *a, **kw):
            if name == "mcp" or name.startswith("mcp."):
                raise ImportError("No module named 'mcp'")
            return real_import(name, *a, **kw)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert MCPClient.connect_http("t", "u").list_tools() == []


# ══ 4. call_tool（§2.4：成功/失败返回体写死，绝不抛）══════════════════

class TestCallTool:
    def test_success_shape(self, monkeypatch):
        session = _install_session(monkeypatch, _FakeSession(
            call_result=_CallResult(content=[_TextBlock('{"results": []}')])))
        got = MCPClient.connect_http("tavily", "u").call_tool(
            "search", {"query": "茅台", "max_results": 5})
        assert got["ok"] is True
        assert got["server"] == "tavily"
        assert got["tool"] == "search"
        assert got["data"]["content"] == [{"type": "text", "text": '{"results": []}'}]
        assert session.calls == [("search", {"query": "茅台", "max_results": 5})]

    def test_error_shape_and_never_raises(self, monkeypatch, caplog):
        _install_session(monkeypatch, _FakeSession(error=RuntimeError("upstream 500")))
        with caplog.at_level(logging.WARNING, logger=LOG):
            got = MCPClient.connect_http("tavily", "u").call_tool("search", {})
        assert got["ok"] is False
        assert "upstream 500" in got["error"]
        assert (got["server"], got["tool"]) == ("tavily", "search")

    def test_timeout_reason_is_readable(self, monkeypatch):
        _install_session(monkeypatch, _FakeSession(error=asyncio.TimeoutError()))
        got = MCPClient.connect_http("tavily", "u").call_tool("search", {})
        assert got["ok"] is False
        assert "超时" in got["error"]

    def test_mcp_iserror_marks_not_ok(self, monkeypatch):
        """MCP 协议级 isError=True → ok=False（调用通但工具自身失败）"""
        _install_session(monkeypatch, _FakeSession(call_result=_CallResult(
            content=[_TextBlock("bad request")], isError=True)))
        got = MCPClient.connect_http("tavily", "u").call_tool("search", {})
        assert got["ok"] is False
        assert "bad request" in got["error"]

    def test_args_none_becomes_empty_dict(self, monkeypatch):
        session = _install_session(monkeypatch, _FakeSession(call_result=_CallResult()))
        MCPClient.connect_http("t", "u").call_tool("search", None)
        assert session.calls == [("search", {})]

    def test_structured_content_preserved(self, monkeypatch):
        _install_session(monkeypatch, _FakeSession(call_result=_CallResult(
            structuredContent={"results": [{"title": "t"}]})))
        got = MCPClient.connect_http("t", "u").call_tool("search", {})
        assert got["data"]["structuredContent"] == {"results": [{"title": "t"}]}

    def test_result_defaults_include_content_key(self, monkeypatch):
        _install_session(monkeypatch, _FakeSession(call_result=_CallResult()))
        got = MCPClient.connect_http("t", "u").call_tool("search", {})
        assert got["data"]["content"] == []


# ══ 4b. 会话复用（2026-10-19）═══════════════════════════════════════

class TestSessionReuse:
    """复用会话，避免每次调用重走建连 + `initialize()` 握手

    背景：原实现每次调用独立开合，实测单次 `call_tool` 6.4 秒；一次对话可能
    连调 7 次搜索，握手开销成主耗时。现改为首次建立后长期持有、失败即丢弃重建。
    """

    @staticmethod
    def _install_counting(monkeypatch, target):
        """安装会话缝并统计「开启次数」；target 需提供 initialize / call_tool"""
        opened = {"n": 0}

        @asynccontextmanager
        async def _open(self):
            opened["n"] += 1
            await target.initialize()
            yield target

        monkeypatch.setattr(MCPClient, "_open_session", _open)
        return opened

    def test_reuses_session_across_calls(self, monkeypatch):
        session = _FakeSession(call_result=_CallResult())
        opened = self._install_counting(monkeypatch, session)
        client = MCPClient.connect_http("tavily", "u")
        client.call_tool("search", {"query": "a"})
        client.call_tool("search", {"query": "b"})
        assert opened["n"] == 1, "第二次调用不应重建会话"
        assert len(session.calls) == 2

    def test_distinct_clients_do_not_share_session(self, monkeypatch):
        opened = self._install_counting(
            monkeypatch, _FakeSession(call_result=_CallResult()))
        MCPClient.connect_http("a", "u").call_tool("search", {})
        MCPClient.connect_http("b", "u").call_tool("search", {})
        assert opened["n"] == 2, "不同 client 各持自己的会话"

    def test_rebuilds_session_after_failure(self, monkeypatch):
        """首次调用抛错 → 丢弃会话 → 重建后重试成功（会话失效自愈）"""

        class _Flaky:
            def __init__(self):
                self.calls = []

            async def initialize(self):
                return None

            async def call_tool(self, name, args):
                self.calls.append((name, args))
                if len(self.calls) == 1:
                    raise RuntimeError("session 已失效")
                return _CallResult()

        flaky = _Flaky()
        opened = self._install_counting(monkeypatch, flaky)
        got = MCPClient.connect_http("tavily", "u").call_tool("search", {"query": "x"})
        assert got["ok"] is True, "失效后应重建会话并重试成功"
        assert opened["n"] == 2, "失败后应重建一次会话"


# ══ 5. 配置解析 load_mcp_config / mcp_enabled（§2.1）══════════════════

def _with_config(monkeypatch, raw):
    """把 settings.yaml 的整个内容替换为 {"mcp": raw}（走 app_config 唯一入口）"""
    monkeypatch.setattr(app_config, "load_settings",
                        lambda force=False: {} if raw is None else {"mcp": raw})


class TestLoadMcpConfig:
    def test_release_gate_does_not_read_configured_mcp(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """确定性检查即使本机配置了 MCP，也不会初始化外部服务。"""
        monkeypatch.setenv("QTRADER_DISABLE_MCP", "1")
        _with_config(monkeypatch, {"enabled": True, "servers": [{"name": "configured"}]})
        assert load_mcp_config() == {"enabled": False, "servers": []}

    def test_missing_section_means_disabled(self, monkeypatch):
        _with_config(monkeypatch, None)
        assert load_mcp_config() == {"enabled": False, "servers": []}
        assert mcp_enabled() is False

    def test_enabled_must_be_bool_true(self, monkeypatch):
        """enabled 缺失 / 字符串 "true" / 数字 1 一律视为关闭（写死语义）"""
        for bad in ({}, {"enabled": "true"}, {"enabled": 1}, {"enabled": None}):
            _with_config(monkeypatch, bad)
            assert load_mcp_config()["enabled"] is False, bad
            assert mcp_enabled() is False, bad
        _with_config(monkeypatch, {"enabled": True})
        assert mcp_enabled() is True

    def test_servers_non_list_means_empty(self, monkeypatch):
        _with_config(monkeypatch, {"enabled": True, "servers": "oops"})
        assert load_mcp_config()["servers"] == []

    def test_http_server_happy_path(self, monkeypatch):
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "tavily", "type": "http", "url": "https://mcp.test/mcp",
             "headers": {"Authorization": "Bearer x"}, "timeout": 20}]})
        srv = load_mcp_config()["servers"][0]
        assert srv == {"name": "tavily", "label": "tavily", "type": "http",
                       "timeout": 20, "tools": [],
                       "url": "https://mcp.test/mcp",
                       "headers": {"Authorization": "Bearer x"}}

    def test_custom_label_used(self, monkeypatch):
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "tavily", "label": "联网搜索", "type": "http", "url": "u"}]})
        assert load_mcp_config()["servers"][0]["label"] == "联网搜索"

    def test_stdio_server_happy_path(self, monkeypatch):
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "fs", "type": "stdio", "command": "npx.cmd", "args": ["-y", "s"]}]})
        srv = load_mcp_config()["servers"][0]
        assert srv["type"] == "stdio"
        assert srv["command"] == "npx.cmd"
        assert srv["args"] == ["-y", "s"]
        assert srv["timeout"] == DEFAULT_TIMEOUT

    @pytest.mark.parametrize("bad,why", [
        ({"name": "x", "type": "grpc", "url": "u"}, "type 非法"),
        ({"name": "x", "type": "http"}, "http 缺 url"),
        ({"name": "x", "type": "http", "url": "   "}, "url 空白"),
        ({"name": "x", "type": "stdio"}, "stdio 缺 command"),
        ({"type": "http", "url": "u"}, "缺 name"),
        ({"name": "  ", "type": "http", "url": "u"}, "name 空白"),
        ("not-a-mapping", "非映射"),
    ])
    def test_invalid_server_skipped_with_warning(self, monkeypatch, caplog, bad, why):
        _with_config(monkeypatch, {"enabled": True, "servers": [bad]})
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert load_mcp_config()["servers"] == [], why
        assert caplog.text.strip(), f"{why} 应有 warning"

    @pytest.mark.parametrize("given,expected", [
        (0, 1), (-5, 1), (1, 1), (300, 300), (301, 300), (99999, 300),
        ("abc", 30), (None, 30), (12.7, 12),
    ])
    def test_timeout_clamped_to_1_300(self, monkeypatch, given, expected):
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "t", "type": "http", "url": "u", "timeout": given}]})
        assert load_mcp_config()["servers"][0]["timeout"] == expected

    def test_tools_whitelist(self, monkeypatch):
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "t", "type": "http", "url": "u", "tools": ["search", "extract"]}]})
        assert load_mcp_config()["servers"][0]["tools"] == ["search", "extract"]

    def test_tools_empty_or_invalid_means_discover_all(self, monkeypatch):
        for given in ([], None, "search", [1, 2, "  "]):
            _with_config(monkeypatch, {"enabled": True, "servers": [
                {"name": "t", "type": "http", "url": "u", "tools": given}]})
            assert load_mcp_config()["servers"][0]["tools"] == [], given

    def test_env_placeholder_expanded_in_headers_and_url(self, monkeypatch):
        monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret")
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "t", "type": "http",
             "url": "https://mcp.test/mcp?key=${TAVILY_API_KEY}",
             "headers": {"Authorization": "Bearer ${TAVILY_API_KEY}"}}]})
        srv = load_mcp_config()["servers"][0]
        assert srv["url"].endswith("key=tvly-secret")
        assert srv["headers"]["Authorization"] == "Bearer tvly-secret"

    def test_env_placeholder_expanded_in_stdio_args(self, monkeypatch):
        monkeypatch.setenv("FS_ROOT", "F:/data")
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "fs", "type": "stdio", "command": "npx.cmd",
             "args": ["-y", "srv", "${FS_ROOT}"]}]})
        assert load_mcp_config()["servers"][0]["args"][-1] == "F:/data"

    def test_stdio_env_parsed_and_expanded(self, monkeypatch):
        """stdio server 的 env 段：原样键值 + `${VAR}` 展开（2026-10-21）"""
        monkeypatch.setenv("MCP_FLAG", "true")
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "s", "type": "stdio", "command": "uvx",
             "env": {"ENABLE_EASTMONEY_PATCH": "${MCP_FLAG}", "LOG_LEVEL": "INFO"}}]})
        srv = load_mcp_config()["servers"][0]
        assert srv["env"] == {"ENABLE_EASTMONEY_PATCH": "true", "LOG_LEVEL": "INFO"}

    def test_stdio_env_missing_var_skips_server(self, monkeypatch, caplog):
        """env 里引用未设置变量 → 跳过整个 server（与 args/headers 同一语义）"""
        monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "s", "type": "stdio", "command": "uvx",
             "env": {"TUSHARE_TOKEN": "${TUSHARE_TOKEN}"}}]})
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert load_mcp_config()["servers"] == []
        assert "TUSHARE_TOKEN" in caplog.text

    def test_stdio_env_non_mapping_becomes_empty(self, monkeypatch):
        for given in (None, "x", [1, 2]):
            _with_config(monkeypatch, {"enabled": True, "servers": [
                {"name": "s", "type": "stdio", "command": "uvx", "env": given}]})
            assert load_mcp_config()["servers"][0]["env"] == {}, given

    def test_http_server_keeps_no_env_key(self, monkeypatch):
        """env 是 stdio 专属字段：http 分支不得新增键，避免既有整体断言被打破"""
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "t", "type": "http", "url": "u", "env": {"A": "1"}}]})
        assert "env" not in load_mcp_config()["servers"][0]

    def test_missing_env_var_skips_server_and_never_leaks_placeholder(
            self, monkeypatch, caplog):
        """变量缺失 → 跳过该 server；未展开的 ${...} 原文绝不外发（§2.1）"""
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "tavily", "type": "http", "url": "https://mcp.test/mcp",
             "headers": {"Authorization": "Bearer ${TAVILY_API_KEY}"}}]})
        with caplog.at_level(logging.WARNING, logger=LOG):
            cfg = load_mcp_config()
        assert cfg["servers"] == []
        assert "TAVILY_API_KEY" in caplog.text
        assert "${" not in repr(cfg), "未展开的占位符出现在了返回的配置里"

    def test_empty_env_var_treated_as_missing(self, monkeypatch):
        monkeypatch.setenv("TAVILY_API_KEY", "")
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "t", "type": "http", "url": "u",
             "headers": {"Authorization": "${TAVILY_API_KEY}"}}]})
        assert load_mcp_config()["servers"] == []

    def test_disabled_does_not_parse_servers_or_warn(self, monkeypatch, caplog):
        """关闭态不解析 servers：照抄示例配置（enabled:false + ${VAR} 占位符）
        时不得在每次启动刷「环境变量未设置」的 warning

        `load_mcp_config()` 会在 `client.tools` 导入期被调用，因此导入期刷
        warning 是真实回归（实测踩到过：装好配置后启动即多一条 TAVILY_API_KEY 警告）。
        """
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        _with_config(monkeypatch, {"enabled": False, "servers": [
            {"name": "tavily", "type": "http", "url": "https://mcp.test/mcp",
             "headers": {"Authorization": "Bearer ${TAVILY_API_KEY}"}}]})
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert load_mcp_config() == {"enabled": False, "servers": []}
        assert [r for r in caplog.records if r.name == LOG] == []

    def test_broken_settings_reader_falls_back_to_disabled(self, monkeypatch, caplog):
        def _boom(force=False):
            raise RuntimeError("settings 坏了")

        monkeypatch.setattr(app_config, "load_settings", _boom)
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert load_mcp_config() == {"enabled": False, "servers": []}
        assert "读取配置失败" in caplog.text

    def test_secrets_never_logged(self, monkeypatch, caplog):
        monkeypatch.setenv("TAVILY_API_KEY", "tvly-super-secret")
        _with_config(monkeypatch, {"enabled": True, "servers": [
            {"name": "t", "type": "http", "url": "https://mcp.test/mcp",
             "headers": {"Authorization": "Bearer ${TAVILY_API_KEY}"}}]})
        with caplog.at_level(logging.DEBUG, logger=LOG):
            load_mcp_config()
        assert "tvly-super-secret" not in caplog.text


# ══ 6. 真实 MCP SDK 类型（防「测试全绿但生产全坏」）════════════════════
#
# 背景：本节是**实测踩坑后补的**。实现初稿按 spec 88 §2.4 的 1.x 写法用
# `getattr(tool, "inputSchema")` 取值，而 mcp 2.3.0 的 `Tool` 字段名是
# `input_schema`（camelCase 只是**别名**，属性访问取不到）—— 手写的
# camelCase fake 全绿，真机却会「注册成功但参数表为空、isError 被当成功」。
# 因此这里直接用 `mcp.types` 的真实模型断言，不再依赖自造替身。

class TestRealSdkShapes:
    def test_tool_schema_is_read_from_real_model(self):
        from mcp.types import Tool

        schema = {"type": "object",
                  "properties": {"query": {"type": "string"}},
                  "required": ["query"]}
        tool = Tool(name="search", description="联网搜索", inputSchema=schema)
        got = mcp_client._normalize_tool(tool)
        assert got == {"name": "search", "description": "联网搜索",
                       "inputSchema": schema}
        assert got["inputSchema"], "真实 Tool 的 inputSchema 没读到（字段名可能是 input_schema）"

    def test_list_tools_reads_real_models(self, monkeypatch):
        from mcp.types import ListToolsResult, Tool

        schema = {"type": "object", "properties": {"q": {"type": "string"}}}
        response = ListToolsResult(tools=[Tool(name="search", description="d",
                                               inputSchema=schema)])
        _install_session(monkeypatch, _FakeSession(tools=None, list_result=response))
        got = MCPClient.connect_http("t", "u").list_tools()
        assert got == [{"name": "search", "description": "d", "inputSchema": schema}]

    def test_call_result_content_read_from_real_model(self):
        from mcp.types import CallToolResult, TextContent

        result = CallToolResult(content=[TextContent(type="text", text='{"a": 1}')])
        got = mcp_client._result_to_dict(result)
        assert got["content"] == [{"type": "text", "text": '{"a": 1}'}]
        assert got["isError"] is False

    def test_call_result_is_error_read_from_real_model(self):
        from mcp.types import CallToolResult, TextContent

        result = CallToolResult(content=[TextContent(type="text", text="boom")],
                                isError=True)
        got = mcp_client._result_to_dict(result)
        assert got["isError"] is True, "真实 isError 没读到（字段名可能是 is_error）"

    def test_call_tool_marks_real_iserror_as_not_ok(self, monkeypatch):
        from mcp.types import CallToolResult, TextContent

        _install_session(monkeypatch, _FakeSession(call_result=CallToolResult(
            content=[TextContent(type="text", text="bad request")], isError=True)))
        got = MCPClient.connect_http("t", "u").call_tool("search", {})
        assert got["ok"] is False
        assert "bad request" in got["error"]

    def test_call_tool_forwards_arguments_positionally(self, monkeypatch):
        """真实 `ClientSession.call_tool(name, arguments)` 第二个位置参数就叫
        `arguments`；本实现按位置传参，故 SDK 改名会让这里炸"""
        import inspect as _inspect

        from mcp import ClientSession

        params = list(_inspect.signature(ClientSession.call_tool).parameters)
        assert params[1] == "name", f"SDK 第一参数已改名: {params}"
        assert params[2] == "arguments", f"SDK 第二参数已改名: {params}"

    def test_http_transport_symbol_names_exist(self):
        """`_open_session` 用到的 mcp 2.x 符号必须存在（1.x 的
        `streamablehttp_client` 在 2.x 已不存在，spec 88 §2.4 原文即为此坑）"""
        import mcp.client.streamable_http as http_mod
        import mcp.client.stdio as stdio_mod
        from mcp import ClientSession

        assert hasattr(http_mod, "streamable_http_client")
        assert hasattr(http_mod, "create_mcp_http_client")
        assert hasattr(stdio_mod, "stdio_client")
        assert hasattr(stdio_mod, "StdioServerParameters")
        assert ClientSession is not None

    def test_streamable_http_client_has_no_headers_kwarg(self):
        """`streamable_http_client` **不收** `headers`；headers 必须经
        `create_mcp_http_client(headers=...)` 传入（实测签名）"""
        import inspect as _inspect

        from mcp.client.streamable_http import streamable_http_client

        params = _inspect.signature(streamable_http_client).parameters
        assert "headers" not in params
        assert "http_client" in params
