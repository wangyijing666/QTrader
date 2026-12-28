"""MCP 客户端 / 配置解析 / 同步↔异步桥接（spec 88 §2.1 §2.4）

设计要点（逐条对应 spec 88 的契约）：

- **惰性依赖**：`mcp` 包只在 `_open_session` 内 import。缺包时 `list_tools()`
  返回 `[]`、`call_tool()` 返回错误体，**不阻断服务启动**（可导入性不变量）。
- **绝不抛**：所有对外方法把异常收敛成 `[]` / `{"ok": False, ...}` + warning，
  对齐 `client/services/llm_client.py` 的「任何失败都降级」立场。
- **同步↔异步桥接**：MCP SDK 是 asyncio 原生，而工具层是同步函数。这里用
  **进程内单例后台事件循环线程**（`mcp-async-pump`）承接协程，
  调用线程侧只做 `asyncio.run_coroutine_threadsafe` 等的等价等待。
  **调用线程内不得出现 asyncio 的 run 入口**（那会与既有事件循环打架）——
  该不变量由 `tests/test_mcp_client.py::TestBridge::test_no_asyncio_run_in_source` 守卫。
- **密钥只从环境变量进入内存**：配置里的 `${VAR}` 在读取时展开，变量缺失即跳过
  该 server，未展开的占位符原文绝不外发；日志只打 server 名与工具名。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import re
import threading
from typing import Any, Awaitable, Callable, Coroutine

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30
MIN_TIMEOUT = 1
MAX_TIMEOUT = 300

_PUMP_THREAD_NAME = "mcp-async-pump"
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class _MissingEnv(Exception):
    """配置里引用了未设置的环境变量（该 server 应被跳过）"""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


# ══ 配置解析（spec 88 §2.1）══════════════════════════════════════════

def _clamp_timeout(value: Any) -> int:
    """timeout 收敛到 1~300，缺省/非法 → 30"""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, seconds))


def _expand_str(text: str) -> str:
    """展开 `${VAR}`；变量缺失或为空串 → 抛 `_MissingEnv`（空值视同缺失）"""

    def _sub(match: re.Match) -> str:
        name = match.group(1)
        value = os.environ.get(name)
        if not value:
            raise _MissingEnv(name)
        return value

    return _ENV_RE.sub(_sub, text)


def _expand(value: Any) -> Any:
    """递归展开字符串 / 列表 / 字典中的 `${VAR}`"""
    if isinstance(value, str):
        return _expand_str(value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _normalize_server(item: Any) -> dict | None:
    """归一化单个 server 配置；非法/缺字段/缺环境变量 → None（跳过 + warning）"""
    if not isinstance(item, dict):
        logger.warning("[MCP] 跳过非映射的 server 配置")
        return None

    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        logger.warning("[MCP] 跳过缺少 name 的 server 配置")
        return None
    name = name.strip()

    server_type = item.get("type")
    if server_type not in ("http", "stdio"):
        logger.warning("[MCP] server %s 的 type 非法（须为 http/stdio）: %r", name, server_type)
        return None

    label = item.get("label")
    if not isinstance(label, str) or not label.strip():
        label = name

    tools_raw = item.get("tools")
    tools = ([t.strip() for t in tools_raw if isinstance(t, str) and t.strip()]
             if isinstance(tools_raw, list) else [])

    server: dict[str, Any] = {
        "name": name,
        "label": label.strip(),
        "type": server_type,
        "timeout": _clamp_timeout(item.get("timeout", DEFAULT_TIMEOUT)),
        "tools": tools,
    }

    try:
        if server_type == "http":
            url = item.get("url")
            if not isinstance(url, str) or not url.strip():
                logger.warning("[MCP] server %s 缺少 url，已跳过", name)
                return None
            server["url"] = _expand_str(url.strip())
            headers = item.get("headers")
            server["headers"] = _expand(headers) if isinstance(headers, dict) else {}
        else:
            command = item.get("command")
            if not isinstance(command, str) or not command.strip():
                logger.warning("[MCP] server %s 缺少 command，已跳过", name)
                return None
            server["command"] = _expand_str(command.strip())
            args_raw = item.get("args")
            server["args"] = _expand(args_raw) if isinstance(args_raw, list) else []
            # stdio 子进程只继承 SDK 的安全白名单变量（PATH/HOME 等），
            # 业务开关与 token 必须经此段显式传入（2026-10-21）。
            env_raw = item.get("env")
            server["env"] = _expand(env_raw) if isinstance(env_raw, dict) else {}
    except _MissingEnv as e:
        logger.warning("[MCP] server %s 引用的环境变量 %s 未设置，已跳过", name, e.name)
        return None

    return server


def load_mcp_config() -> dict:
    """读 `mcp` 段并归一化。

    缺省语义（写死）：`mcp` 段缺失 / `enabled` 非布尔 `True` / `servers` 非列表
    → 一律视为**关闭**（既有部署的旧 settings.yaml 无需改动）。
    任何异常 → `{"enabled": False, "servers": []}` + warning，**不抛**。

    **关闭时不解析 `servers`**：既不浪费，也避免为占位符刷无意义的 warning。
    """
    disabled: dict[str, Any] = {"enabled": False, "servers": []}
    if os.environ.get("QTRADER_DISABLE_MCP") == "1":
        return disabled
    try:
        from client.services.app_config import section

        raw = section("mcp")
    except Exception as e:  # noqa: BLE001 — 配置不可读时按未启用处理
        logger.warning("[MCP] 读取配置失败，按未启用处理: %s", e)
        return disabled

    if not isinstance(raw, dict):
        return disabled
    if raw.get("enabled") is not True:
        # 关闭时保留占位符，避免对停用的服务报告缺少环境变量。
        return disabled

    servers: list[dict] = []
    raw_servers = raw.get("servers")
    if isinstance(raw_servers, list):
        for item in raw_servers:
            server = _normalize_server(item)
            if server is not None:
                servers.append(server)
    return {"enabled": True, "servers": servers}


def mcp_enabled() -> bool:
    """MCP 开关的**唯一**判定入口（缺省 False）"""
    return load_mcp_config().get("enabled") is True


# ══ 同步↔异步桥接（spec 88 §2.4）══════════════════════════════════════

class MCPBridge:
    """进程内单例：独占后台事件循环线程，供同步代码等待协程

    - 线程 `mcp-async-pump`（daemon）内 `new_event_loop()` + `run_forever()`；
    - 调用方提交的是**协程工厂**（零参可调用），协程对象在桥接线程内创建，
      避免「在调用线程创建协程却不 await」导致的 never-awaited 泄漏；
    - `run()` 超时抛 `concurrent.futures.TimeoutError` 并 `cancel()` 该任务。
    """

    _lock = threading.Lock()
    _instance: "MCPBridge | None" = None

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "MCPBridge":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset(cls) -> None:
        """关停并丢弃单例（测试隔离用；生产路径不需要）"""
        with cls._lock:
            inst, cls._instance = cls._instance, None
        if inst is not None:
            inst._shutdown()

    def _shutdown(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:  # pragma: no cover — 循环已停
            pass
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=2)
        try:
            if not loop.is_running() and not loop.is_closed():
                loop.close()
        except Exception:  # noqa: BLE001  # pragma: no cover
            pass
        self._loop = None
        self._thread = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _run() -> None:  # pragma: no cover — 线程体
                asyncio.set_event_loop(loop)
                loop.call_soon(ready.set)
                loop.run_forever()

            thread = threading.Thread(target=_run, daemon=True, name=_PUMP_THREAD_NAME)
            thread.start()
            if not ready.wait(timeout=5):  # pragma: no cover
                logger.warning("[MCP] 桥接事件循环启动超时")
            self._loop = loop
            self._thread = thread
            return loop

    def run(self, async_fn: Callable[[], Coroutine[Any, Any, Any]],
            timeout: float | None = None) -> Any:
        """在桥接线程内执行 `async_fn()` 并同步等待结果

        参数要求是**协程工厂**（`async def` 或返回协程的可调用），不接受任意
        Awaitable —— `loop.create_task` 只认协程，且协程对象必须在桥接线程内创建。

        `timeout=None` → 无期限等待（与改造前的同步行为等价）。
        """
        loop = self._ensure_loop()
        box: dict[str, asyncio.Task[Any]] = {}
        future: concurrent.futures.Future = concurrent.futures.Future()

        def _schedule() -> None:
            try:
                task = loop.create_task(async_fn())
            except BaseException as e:  # noqa: BLE001 — 工厂本身抛错
                if not future.cancelled():
                    future.set_exception(e)
                return
            box["task"] = task

            def _done(t: asyncio.Task) -> None:
                if future.cancelled():
                    return
                if t.cancelled():
                    future.cancel()
                    return
                exc = t.exception()
                if exc is not None:
                    future.set_exception(exc)
                else:
                    future.set_result(t.result())

            task.add_done_callback(_done)

        loop.call_soon_threadsafe(_schedule)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            task = box.get("task")
            if task is not None:
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:  # pragma: no cover
                    pass
            future.cancel()
            raise


# ══ MCP 客户端（spec 88 §2.4 公开签名）════════════════════════════════

class MCPClient:
    """单个 MCP server 的客户端

    **惰性连接**：`connect_http` / `connect_stdio` 只记录传输参数并返回实例，
    **会话复用（2026-10-19）**：`call_tool` 首次调用时建立会话并长期持有，
    后续调用复用；调用失败即丢弃会话，下次调用重建（失效自愈）。

    原实现是「每次调用独立开合」，每次都要重走 `streamable_http_client` 建连 +
    `initialize()` 握手——实测单次调用 **6.4 秒**，而一次对话可能连调 7 次搜索，
    握手开销成了主要耗时。
    """

    def __init__(self, *, name: str, transport: str, timeout: Any = DEFAULT_TIMEOUT,
                 url: str | None = None, headers: dict | None = None,
                 command: str | None = None, args: list | None = None,
                 env: dict | None = None,
                 bridge: MCPBridge | None = None) -> None:
        self.name = name
        self.transport = transport
        self.timeout = _clamp_timeout(timeout)
        self.url = url
        self.headers = dict(headers or {})
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self._bridge = bridge
        # 复用会话：只在桥接事件循环内触碰
        self._session: Any = None
        self._session_stack: contextlib.AsyncExitStack | None = None
        self._session_lock: asyncio.Lock | None = None

    @classmethod
    def connect_http(cls, name: str, url: str, headers: dict | None = None,
                     timeout: int = DEFAULT_TIMEOUT) -> "MCPClient":
        return cls(name=name, transport="http", url=url,
                   headers=dict(headers or {}), timeout=timeout)

    @classmethod
    def connect_stdio(cls, name: str, command: str, args: list[str] | None = None,
                      timeout: int = DEFAULT_TIMEOUT,
                      env: dict | None = None) -> "MCPClient":
        return cls(name=name, transport="stdio", command=command,
                   args=list(args or []), timeout=timeout, env=dict(env or {}))

    @property
    def bridge(self) -> MCPBridge:
        return self._bridge if self._bridge is not None else MCPBridge.instance()

    def _resolve_timeout(self, timeout: Any) -> int:
        return self.timeout if timeout is None else _clamp_timeout(timeout)

    # ── 会话 ──

    @contextlib.asynccontextmanager
    async def _open_session(self):
        """开启一次 MCP 会话（真实 SDK 只在此处惰性 import）

        测试通过替换本方法注入 fake session，因此单测不需要装 `mcp` 包。

        **实测对齐 mcp 2.3.0**（`demo/_probe_mcp_api.py`；
        spec 88 §2.4 原文是 1.x 写法，与已装版本有四处出入，已按实测更正）：
        - 符号名是 `streamable_http_client`，**没有** `streamablehttp_client`；
        - 该函数**不收 `headers`**，要经 `create_mcp_http_client(headers=...)`
          自己建 `httpx2.AsyncClient` 并负责关闭；
        - 它产出的是 **2 元组** `(read, write)`（1.x 是 3 元组带 get_session_id）。
        """
        from mcp import ClientSession  # noqa: PLC0415 — 惰性依赖（缺包即降级）

        if self.transport == "http":
            from mcp.client.streamable_http import (  # noqa: PLC0415
                create_mcp_http_client,
                streamable_http_client,
            )

            http_client = (create_mcp_http_client(headers=dict(self.headers))
                           if self.headers else None)
            try:
                async with streamable_http_client(
                    self.url, http_client=http_client
                ) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session
            finally:
                if http_client is not None:
                    await http_client.aclose()
        else:
            from mcp.client.stdio import (  # noqa: PLC0415
                StdioServerParameters,
                stdio_client,
            )

            params = StdioServerParameters(command=self.command,
                                           args=list(self.args or []),
                                           env=dict(self.env) or None)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

    async def _list_tools_async(self) -> list[dict]:
        async with self._open_session() as session:
            resp = await session.list_tools()
        tools = getattr(resp, "tools", None)
        if tools is None and isinstance(resp, dict):
            tools = resp.get("tools")
        return [_normalize_tool(t) for t in (tools or []) if _tool_name(t)]

    async def _get_session(self) -> Any:
        """取复用会话；不存在则建立（并发下用锁保证只建一个）"""
        if self._session is not None:
            return self._session
        if self._session_lock is None:
            self._session_lock = asyncio.Lock()
        async with self._session_lock:
            if self._session is None:
                stack = contextlib.AsyncExitStack()
                try:
                    session = await stack.enter_async_context(self._open_session())
                except BaseException:
                    await stack.aclose()
                    raise
                self._session_stack, self._session = stack, session
        return self._session

    async def _discard_session(self) -> None:
        """丢弃当前会话（下次调用重建）；关闭失败不影响调用方"""
        stack, self._session_stack, self._session = self._session_stack, None, None
        if stack is not None:
            try:
                await stack.aclose()
            except BaseException:  # noqa: BLE001 — 关闭失败不应影响调用结果
                logger.debug("[MCP] %s 丢弃会话时关闭失败", self.name, exc_info=True)

    async def _call_tool_async(self, tool_name: str, payload: dict) -> dict:
        try:
            session = await self._get_session()
            result = await session.call_tool(tool_name, payload)
        except asyncio.CancelledError:
            await self._discard_session()  # 超时取消 → 会话状态未知，丢弃
            raise
        except Exception:
            await self._discard_session()  # 会话可能已失效 → 重建后重试一次
            session = await self._get_session()
            result = await session.call_tool(tool_name, payload)
        return _result_to_dict(result)

    # ── 对外接口 ──

    def discover_tools(self, timeout: int | None = None) -> list[dict]:
        """发现工具并向调用方报告错误，以区分连接失败和空工具列表。"""
        return self.bridge.run(self._list_tools_async, self._resolve_timeout(timeout))

    def list_tools(self, timeout: int | None = None) -> list[dict]:
        """动态发现该 server 的工具；失败/超时 → `[]` + warning，**绝不抛**"""
        try:
            return self.discover_tools(timeout)
        except Exception as e:  # noqa: BLE001 — 对齐「任何失败都降级」
            logger.warning("[MCP] %s 工具发现失败: %s", self.name,
                           _describe_exception(e), exc_info=True)
            return []

    def call_tool(self, tool_name: str, args: dict | None = None,
                  timeout: int | None = None) -> dict:
        """调用 MCP 工具；失败/超时 → `{"ok": False, "error": …}`，**绝不抛**"""
        seconds = self._resolve_timeout(timeout)
        payload = dict(args or {})
        try:
            data = self.bridge.run(
                lambda: self._call_tool_async(tool_name, payload), seconds)
        except Exception as e:  # noqa: BLE001
            logger.warning("[MCP] %s.%s 调用失败: %s", self.name, tool_name,
                           _describe_exception(e), exc_info=True)
            return {"ok": False, "error": _error_reason(e, seconds),
                    "server": self.name, "tool": tool_name}

        if not isinstance(data, dict):  # pragma: no cover — 防御非预期返回
            data = {"content": [], "raw": repr(data)}
        is_error = bool(data.get("isError"))
        body: dict[str, Any] = {"ok": not is_error, "data": data,
                                "server": self.name, "tool": tool_name}
        if is_error:
            # 协议级 isError：调用通了但工具自身失败 → 显式 ok=False，
            # 让调用方（search_tool 二级）据此降级，而不是把错误当结果用。
            body["error"] = _first_text(data) or "MCP 工具返回 isError"
        return body

    def close(self) -> None:
        """幂等空操作：复用会话由桥接事件循环持有，随进程退出销毁

        保留本方法是为了兼容既有调用方与 `test_close_is_idempotent_noop`。
        """
        return None


# ══ 返回体归一化辅助 ═════════════════════════════════════════════════

def _field(obj: Any, *names: str, default: Any = None) -> Any:
    """按多种拼写取值：MCP 2.x 的模型字段是 snake_case，别名才是 camelCase

    实测（`demo/_probe_mcp_api.py` §6）：`mcp.types.Tool` 的字段名是 `input_schema`
    （别名 `inputSchema`）、`CallToolResult` 是 `is_error` / `structured_content`。
    属性访问只认**字段名**，不认别名 —— 只按 camelCase 取值会静默拿到 `None`，
    导致「工具注册成功但参数表为空」「isError 被当成成功」。
    这里同时兼容字段名、别名与 dict 键，三种形状都能读。
    """
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _tool_name(tool: Any) -> str:
    name = _field(tool, "name")
    return name.strip() if isinstance(name, str) else ""


def _normalize_tool(tool: Any) -> dict:
    """`{name, description, inputSchema}`；缺字段补空，类型非预期一律回退"""
    name = _field(tool, "name")
    desc = _field(tool, "description")
    schema = _field(tool, "inputSchema", "input_schema")
    return {
        "name": name if isinstance(name, str) else "",
        "description": desc if isinstance(desc, str) else "",
        "inputSchema": schema if isinstance(schema, dict) else {},
    }


def _result_to_dict(result: Any) -> dict:
    """把 MCP `CallToolResult` 转成纯 dict（`content[]` 结构对外保持原样）"""
    if isinstance(result, dict):
        return result

    out: dict[str, Any] = {}
    is_error = _field(result, "isError", "is_error")
    if is_error is not None:
        out["isError"] = bool(is_error)

    blocks: list[dict] = []
    for item in (_field(result, "content") or []):
        if isinstance(item, dict):
            blocks.append(dict(item))
            continue
        block: dict[str, Any] = {}
        block_type = _field(item, "type")
        if block_type is not None:
            block["type"] = block_type
        block_text = _field(item, "text")
        if block_text is not None:
            block["text"] = block_text
        blocks.append(block or {"type": "text", "text": str(item)})
    out["content"] = blocks

    structured = _field(result, "structuredContent", "structured_content")
    if structured is not None:
        out["structuredContent"] = structured
    return out


def _describe_exception(exc: BaseException) -> str:
    """展开 `ExceptionGroup` 的子异常

    anyio 的 TaskGroup 报错只有 `unhandled errors in a TaskGroup (1 sub-exception)`
    这一句 —— **真正的成因在子异常里**。只 log 顶层 str 会把诊断信息全丢掉
    （实测：真实对话路径第一次调用就栽在这里，而日志没给出任何线索）。
    """
    parts = [f"{type(exc).__name__}: {exc}"]
    subs = getattr(exc, "exceptions", None)
    if isinstance(subs, (list, tuple)):
        for i, sub in enumerate(subs, 1):
            for line in _describe_exception(sub).splitlines():
                parts.append(f"  └─[{i}] {line}")
    return "\n".join(parts)


def _first_text(data: dict) -> str:
    for block in data.get("content") or []:
        if (isinstance(block, dict) and block.get("type") == "text"
                and isinstance(block.get("text"), str)):
            return block["text"]
    return ""


def _error_reason(exc: BaseException, timeout: float) -> str:
    if isinstance(exc, (asyncio.TimeoutError, concurrent.futures.TimeoutError)):
        return f"调用超时（{timeout}s）"
    return f"{type(exc).__name__}: {exc}"
