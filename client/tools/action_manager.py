"""
ActionManager：Agent 行动能力的统一管理层

管理 Local Tools（本地 Python 函数），预留 MCP / Sandbox 扩展点。

核心接口：
  - register / @action  — 注册工具（装饰器贴近定义，消除 TOOLS dict 重复）
  - get_info / get_infos / get_all_infos — 按名称读取工具信息（不含 func）
  - call — 按名称查找并执行函数
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from functools import wraps
from dataclasses import dataclass, field
from typing import (
    Annotated,
    Any,
    Callable,
    Optional,
    Union,
    get_args,
    get_origin,
)

logger = logging.getLogger(__name__)


# ── JSON Schema 类型映射 ──

_PYTHON_TO_JSON_SCHEMA = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}

# Annotated 元数据中用于标记「语义必填」的字符串（description 之外的第二个 str）
_REQUIRED_MARKERS = ("required", "必填")


@dataclass
class ToolMetadata:
    """工具生命周期元数据。"""

    version: str = "1.0.0"
    category: str = "general"
    timeout_seconds: float = 30.0
    rate_limit: str = "60/minute"
    deprecated: bool = False


@dataclass
class Action:
    """单个工具的归一化表示"""

    name: str          # 稳定名称（目录索引键）
    desc: str          # 功能描述（给模型看）
    args_schema: dict  # JSON Schema 参数定义（给模型看）
    func: Callable     # 真实执行函数（不给模型）
    tags: list[str] = field(default_factory=list)  # 分类标签
    metadata: ToolMetadata = field(default_factory=ToolMetadata)

    def to_info_dict(self) -> dict:
        """返回公开信息（不含 func）"""
        return {"name": self.name, "desc": self.desc, "args": self.args_schema}


class ActionManager:
    """保存 Action，并提供注册、信息读取和调用三个接口。

    用法::

        manager = ActionManager()

        @manager.action(name="get_quote", desc="获取行情")
        def get_quote(code: Annotated[str, "股票代码"] = "") -> dict:
            ...

        manager.get_info("get_quote")       # {"name": ..., "desc": ..., "args": ...}
        manager.call("get_quote", code="600519.SH")  # → dict
    """

    def __init__(self, rate_limit: str | None = None) -> None:
        self._actions: dict[str, Action] = {}
        from client.services.resilience import RateLimiter, tool_rate_limit_rule
        self._rate_limit_rule = rate_limit or tool_rate_limit_rule()
        self._rate_limiter = RateLimiter(self._rate_limit_rule)

    # ── 注册 ──

    def register(
        self,
        func: Callable,
        *,
        name: str | None = None,
        desc: str | None = None,
        args_schema: dict | None = None,
        tags: list[str] | None = None,
        version: str = "1.0.0",
        category: str | None = None,
        timeout_seconds: float = 30.0,
        rate_limit: str | None = None,
        deprecated: bool = False,
    ) -> Action:
        """注册一个工具函数，返回 Action 实例。"""
        action = self._normalize(
            func, name=name, desc=desc, args_schema=args_schema, tags=tags,
            version=version, category=category, timeout_seconds=timeout_seconds,
            rate_limit=rate_limit or self._rate_limit_rule, deprecated=deprecated,
        )
        if action.name in self._actions:
            raise ValueError(f"Action 已注册: {action.name}")
        self._actions[action.name] = action
        logger.info("[TOOL_REGISTER] name=%s version=%s category=%s timeout=%ss "
                    "rate_limit=%s deprecated=%s", action.name,
                    action.metadata.version, action.metadata.category,
                    action.metadata.timeout_seconds, action.metadata.rate_limit,
                    action.metadata.deprecated)
        return action

    def action(
        self,
        *,
        name: str | None = None,
        desc: str | None = None,
        args_schema: dict | None = None,
        tags: list[str] | None = None,
    ) -> Callable[[Callable], Callable]:
        """装饰器：把普通函数注册为 Action。

        用法::

            @manager.action(name="search_web", desc="搜索网页", tags=["search"])
            def search_web(query: Annotated[str, "搜索词"] = "") -> dict:
                ...
        """

        def decorator(func: Callable) -> Callable:
            self.register(func, name=name, desc=desc, args_schema=args_schema, tags=tags)
            return func

        return decorator

    # ── MCP 扩展点（spec 88，落地 35-spec §3.7 的预留签名）──
    #
    # 惰性 import：`client.tools.mcp_tools` 只在调用时加载，因此本模块保持
    # 「不依赖 MCP / 不依赖网络」的可导入性（缺 `mcp` 包也能 import）。

    def register_mcp(self, *, name: str, url: str,
                     headers: dict | None = None) -> list[Action]:
        """连接一个 HTTP MCP server、动态发现工具并逐个注册

        返回本次新注册的 `Action` 列表（已注册的跳过）。
        **连接失败 / 超时 / 发现失败 → 返回 `[]` + warning，绝不抛**
        —— 对齐 `client/services/llm_client.py` 的「任何失败都降级」立场。
        """
        from client.tools import mcp_tools

        try:
            server = mcp_tools.find_server_by_url(url)
        except Exception as e:  # noqa: BLE001 — 配置不可读不应阻断注册
            logger.warning("[ActionManager] 读取 MCP 配置失败: %s", e)
            server = None

        timeout = int((server or {}).get("timeout") or mcp_tools.DEFAULT_TIMEOUT)
        try:
            from client.services.mcp_client import MCPClient

            client = MCPClient.connect_http(
                name, url,
                headers=headers if headers is not None else (server or {}).get("headers"),
                timeout=timeout)
        except Exception as e:  # noqa: BLE001
            logger.warning("[ActionManager] MCP server %s 建客户端失败: %s", name, e)
            return []

        return mcp_tools.register_client_tools(self, client, server=server,
                                               server_name=name, url=url)

    def register_mcp_tool(self, *, name: str, desc: str, server_url: str,
                          tool_name: str, args_schema: dict,
                          server: dict | None = None) -> Action:
        """注册单个 MCP 工具为 Action

        - `Action.name` = `name`（调用方按 `mcp_{server}_{tool}` 构造）；
        - `tags` = `["mcp", server_label]`，`server_label` 取自 `mcp.servers`
          的 `label`（缺省即 server 名）；
        - 与既有 Action 重名 → 抛 `ValueError`（沿用 `register` 的既有语义）；
        - `func` 是闭包，转调 `MCPClient.call_tool`，**任何失败返回错误体而非抛异常**；
        - `server` 为显式传入的 server 配置（含 `type`），缺省时按 `server_url`
          反查 http 型配置。**stdio 型必须显式传入**：它没有 url，无法反查，
          且走 HTTP 传输会报 `UnsupportedProtocol`（2026-10-21 修复）。
        """
        from client.tools import mcp_tools

        if server is None:
            server = mcp_tools.find_server_by_url(server_url)
        server_label = ((server or {}).get("label")
                        or mcp_tools.server_token_from_action(name, tool_name))
        server_name = (server or {}).get("name") or server_label
        timeout = int((server or {}).get("timeout") or mcp_tools.DEFAULT_TIMEOUT)

        action_desc = mcp_tools.ensure_desc(desc, server_label, tool_name)
        schema = mcp_tools.normalize_schema(args_schema, action_desc)

        from client.services.mcp_client import MCPClient

        if server is not None:
            client = mcp_tools.connect_server(server)
        else:
            client = MCPClient.connect_http(server_name, server_url,
                                            headers=None, timeout=timeout)

        def _call(payload: dict) -> Any:
            # 入参兜底清洗：丢掉"必然非法"的空值（模型会给用不上的 enum 参数
            # 传空字符串，服务端 pydantic 会直接拒绝整次调用）
            return client.call_tool(tool_name,
                                    mcp_tools.sanitize_arguments(schema, payload),
                                    timeout=timeout)

        func = mcp_tools.make_mcp_func(action_id=name, desc=action_desc,
                                       schema=schema, call=_call)
        return self.register(func, name=name, desc=action_desc,
                             args_schema=schema, tags=["mcp", server_label])

    # ── 信息读取 ──

    def get_info(self, name: str) -> dict:
        """返回一个 Action 的公开信息 {name, desc, args}（不含 func）。"""
        action = self._get_action(name)
        return action.to_info_dict()

    def get_infos(self, names: list[str]) -> list[dict]:
        """按名称列表批量读取工具信息。"""
        return [self.get_info(n) for n in names]

    def get_all_infos(self, tags: list[str] | None = None) -> list[dict]:
        """返回所有已注册 Action 的公开信息。可选按标签筛选。"""
        # 保持固定顺序（按名称排序），优化 KV Cache
        sorted_actions = sorted(self._actions.values(), key=lambda a: a.name)
        if tags:
            return [a.to_info_dict() for a in sorted_actions if any(t in a.tags for t in tags)]
        return [a.to_info_dict() for a in sorted_actions]

    def get_by_tags(self, tags: list[str]) -> list[dict]:
        """按标签筛选工具，返回公开信息列表（保持固定顺序）。"""
        sorted_actions = sorted(self._actions.values(), key=lambda a: a.name)
        return [a.to_info_dict() for a in sorted_actions if any(t in a.tags for t in tags)]

    # ── 调用 ──

    def call(self, name: str, **kwargs: Any) -> Any:
        """按名称查找函数并执行（**原样返回**工具结果，异常照常抛出）。

        成功调用保持透明直通；仅新增限流拒绝与 OTel span。工具原有返回结构
        和异常传播语义不变。工具返回契约的统一（补 `ok`、把异常转成模型可读
        错误）仍在面向 LLM 的边界处理，即 `normalize_tool_result()`。
        """
        action = self._get_action(name)
        from client.infra import execution_evidence as evidence
        from client.infra.tracing import trace_span
        if not self._rate_limiter.allow(action.name):
            evidence.record("tool.dispatch.skipped", data={"name": name, "reason": "rate_limited"})
            return {"error": f"工具 [{action.name}] 调用频率超限"}
        if action.metadata.deprecated:
            logger.warning("[TOOL_DEPRECATED] %s 已被标记废弃", action.name)
        started = time.monotonic()
        success = False
        try:
            with trace_span("agent.tool_execution", {
                    "tool_name": action.name,
                    "version": action.metadata.version,
                    "category": action.metadata.category}) as span:
                try:
                    result = self._invoke_action(action, kwargs)
                    success = not (isinstance(result, dict) and result.get("error"))
                    if span is not None:
                        span.set_attribute("success", success)
                    return result
                except Exception:
                    if span is not None:
                        span.set_attribute("success", False)
                    raise
        finally:
            logger.debug("[TOOL] %s latency_ms=%.2f success=%s", action.name,
                         (time.monotonic() - started) * 1000, success)

    def get_action_func(self, name: str) -> Callable:
        """获取一个 Action 的原始函数引用（供 agent.action_func 注册）。"""
        return self._get_action(name).func

    def call_for_agent(self, name: str, **kwargs: Any) -> Any:
        """让原始调用留存独立证据，在交付给对话前核验源数据时效。"""
        from client.tools.query_freshness import qualify

        if name == "get_sector":
            kwargs = {**kwargs, "dated": True}
        return qualify(name, kwargs, self.call(name, **kwargs))

    @staticmethod
    def _invoke_action(action: Action, kwargs: dict[str, Any]) -> Any:
        """实际调用前保存已传入的参数，返回前提交未经消费处理的结果。"""
        from client.infra import execution_evidence as evidence

        with evidence.span("tool", action.name, inputs=kwargs, label="actual_tool_arguments", owner="action_manager",
                           data={"version": action.metadata.version, "category": action.metadata.category}) as call:
            result = action.func(**kwargs)
            if call is not None:
                failed = isinstance(result, dict) and bool(result.get("error") or result.get("ok") is False)
                call.finish(result, label="raw_tool_result", status="failed" if failed else "succeeded")
            return result

    def get_turn_action_func(self, name: str) -> Callable[..., Any]:
        """保留 Agently 注册签名，在派发前接入当前轮的执行预算与复用。"""
        from client.infra import execution_evidence as evidence
        from client.infra.rag_evidence import action_phase_id
        from client.tools.turn_calls import (
            SIMILAR_SCOPE_UNSUPPORTED, current_turn_calls, effective_arguments, local_read_arguments,
            local_role_reads, similar_history_scope,
        )

        action = self._get_action(name)
        public_indicator_parameters = {
            "fin_base_stock_indicator_query": ("requests",),
            "fin_base_market_indicator_query": ("requests",),
            "fin_base_oper_indicator_query": ("requests", "comparisons"),
        }.get(name)

        @wraps(action.func)
        async def invoke(**kwargs: Any) -> Any:
            if public_indicator_parameters is not None and kwargs.keys() - set(public_indicator_parameters):
                raise ValueError(f"指标查询工具仅接受 {', '.join(public_indicator_parameters)} 参数")
            if name == "get_similar_history" and (scope := similar_history_scope.get()) is not None:
                if scope == "unsupported":
                    evidence.record("tool.dispatch.skipped", data={"name": name, "reason": "similar_scope_unsupported"})
                    return {"error": SIMILAR_SCOPE_UNSUPPORTED, "reason_code": "similar_scope_unsupported"}
                kwargs["scope"] = scope
            if local_role_reads.get():
                scoped = local_read_arguments(name, kwargs)
                if scoped is None:
                    evidence.record("tool.dispatch.skipped", data={"name": name, "reason": "source_restricted"})
                    return {"error": "本项限定本地资料，该工具没有本地读取入口。", "reason_code": "source_restricted"}
                kwargs = scoped
            run = evidence.current_run()
            phase_id = action_phase_id() if run is not None else None
            receipt = None
            if run is not None and phase_id:
                receipt = evidence.ToolCallReceipt()
                run.bind_framework_tool(phase_id, receipt)
            turn = current_turn_calls.get()
            if turn is None:
                with evidence.capture_tool_span(name, receipt):
                    return await asyncio.to_thread(self.call_for_agent, name, **kwargs)
            result, reused = await asyncio.to_thread(
                turn.run, name, effective_arguments(action.func, kwargs), lambda: self.call_for_agent(name, **kwargs),
                receipt=receipt, retry_transient=True,
            )
            if reused and isinstance(result, dict):
                return {"reused": True, **result}
            return result

        if public_indicator_parameters is not None:
            # Agently 也会从签名生成工具说明。来源限制只能由宿主传入。
            signature = inspect.signature(action.func)
            invoke.__signature__ = signature.replace(parameters=[signature.parameters[key] for key in public_indicator_parameters])
        return invoke

    def get_metadata(self, name: str) -> dict:
        """返回工具版本/分类/超时/限流/废弃状态。"""
        from dataclasses import asdict
        return asdict(self._get_action(name).metadata)

    def get_action_funcs(self) -> list[Callable]:
        """获取所有 Action 的函数引用列表（保持固定顺序，优化 KV Cache）。"""
        return [a.func for a in sorted(self._actions.values(), key=lambda a: a.name)]

    # ── 辅助 ──

    def has(self, name: str) -> bool:
        """检查是否已注册指定名称的 Action。"""
        return name in self._actions

    def names(self) -> list[str]:
        """返回所有已注册 Action 的名称列表。"""
        return list(self._actions.keys())

    def count(self) -> int:
        """返回已注册 Action 数量。"""
        return len(self._actions)

    def print_summary(self) -> None:
        """打印注册摘要（启动日志用）。"""
        print(f"[ActionManager] 已注册 {self.count()} 个 Action:")
        for name in self.names():
            action = self._actions[name]
            print(f"  - {name}: {action.desc[:60]}")

    # ── 内部方法 ──

    def _get_action(self, name: str) -> Action:
        if name not in self._actions:
            raise KeyError(f"未注册 Action: {name}")
        return self._actions[name]

    @staticmethod
    def _normalize(
        func: Callable,
        *,
        name: str | None,
        desc: str | None,
        args_schema: dict | None,
        tags: list[str] | None = None,
        version: str = "1.0.0",
        category: str | None = None,
        timeout_seconds: float = 30.0,
        rate_limit: str = "60/minute",
        deprecated: bool = False,
    ) -> Action:
        """归一化函数为 Action 对象。"""
        if not callable(func):
            raise TypeError("func 必须是可调用对象")

        # name：默认取函数名
        action_name = (name or func.__name__).strip()
        if not action_name:
            raise ValueError("Action name 不能为空")

        # desc：默认取 docstring 首段
        action_desc = (desc or inspect.getdoc(func) or action_name).strip()

        # args_schema：未提供时从 Annotated 签名自动推导
        if args_schema is None:
            args_schema = _infer_schema_from_signature(func)

        tag_list = tags or []
        return Action(
            name=action_name,
            desc=action_desc,
            args_schema=args_schema,
            func=func,
            tags=tag_list,
            metadata=ToolMetadata(
                version=version,
                category=category or (tag_list[0] if tag_list else "general"),
                timeout_seconds=float(timeout_seconds),
                rate_limit=rate_limit,
                deprecated=bool(deprecated),
            ),
        )


def normalize_tool_result(result: Any) -> dict:
    """把工具返回值统一成面向前端/LLM 的返回契约（六轮 P1-3）

    保证返回体含布尔 `ok`；`ok=False` 时含模型可读的 `error`。
    刻意**只增不删**字段：既有工具返回的 `data` / `error` / `note` / `total`
    等键原样保留，避免改动模型已见的字段布局。

    调用方：`client/app/chat_api.py`（面向 LLM 的边界）。
    `ActionManager.call` 本身保持透明直通，不自动套用本函数。
    """
    if isinstance(result, dict):
        out = dict(result)
        if "ok" not in out:
            out["ok"] = "error" not in out
        if not out["ok"] and not out.get("error"):
            out["error"] = "工具执行失败（未提供原因）"
        return out
    if result is None:
        return {"ok": True, "data": None}
    # 裸 list / str / 数字 → 包一层 data，保证模型看到的形状稳定
    return {"ok": True, "data": result}


# 向后兼容别名（内部旧引用）
_normalize_result = normalize_tool_result


def _json_schema_for(annotation: Any) -> dict:
    """把 Python 类型注解递归转成 JSON Schema 片段（六轮 P1-9）

    修复点：原先只做 `_PYTHON_TO_JSON_SCHEMA.get(base_type, "string")` 一层
    查表 —— `Optional[list[dict]]`（如 `write_trade_plan.take_profit`、
    `scan_strategy.stock_list`、`backtest_strategy.params`）会落到默认值
    `"string"`，模型被明确告知「这是字符串」，于是把数组序列化成字符串传入。
    代码里 `trade_tools`/`strategy_tools` 已有的 4 处「兼容 LLM 传字符串」
    补丁正是该缺陷的症状。
    """
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {"type": "string"}

    origin = get_origin(annotation)

    # Optional[X] / Union[X, None] / Union[X, Y]
    if origin is Union:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _json_schema_for(args[0])
        return {"type": "string"}      # 多分支 Union 罕见，退化为 string

    # list[X] / set[X] / tuple[X, ...]
    if origin in (list, set, tuple):
        args = get_args(annotation)
        return {"type": "array",
                "items": _json_schema_for(args[0]) if args else {}}

    if origin is dict:
        return {"type": "object"}

    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is str:
        return {"type": "string"}

    mapped = _PYTHON_TO_JSON_SCHEMA.get(annotation)
    return {"type": mapped} if mapped else {"type": "string"}


def _infer_schema_from_signature(func: Callable) -> dict:
    """从函数签名 + Annotated 类型注解自动推导 JSON Schema。

    规则：
    - 从 Annotated[type, "描述"] 提取描述文本
    - `Annotated[type, "描述", "required"]` 的第二个字符串标记语义必填
    - 无默认值 → required
    - 类型映射递归处理 Optional / list / dict（见 `_json_schema_for`）
    """
    try:
        # eval_str=True 关键：各工具模块普遍使用 `from __future__ import
        # annotations`，此时 param.annotation 是**字符串**（如
        # "Annotated[str, '股票代码', 'required']"），get_origin() 恒为 None →
        # 描述、类型、required 全部推导失败（一律退化成 {"type": "string"}）。
        # 六轮 P1-9 实测确认：修复前所有工具的 args 都没有 description/required。
        sig = inspect.signature(func, eval_str=True)
    except (ValueError, TypeError, NameError):
        # 注解无法求值（引用了未导入的名字等）→ 退回未求值签名，至少保住参数名
        try:
            sig = inspect.signature(func)
        except (ValueError, TypeError):
            return {"type": "object", "properties": {}}

    properties = {}
    required = []

    for param_name, param in sig.parameters.items():
        # 跳过 self / cls
        if param_name in ("self", "cls"):
            continue

        annotation = param.annotation
        description = ""
        explicit_required = False

        # 处理 Annotated[type, "描述"(, "required")]
        if get_origin(annotation) is Annotated:
            metadata = getattr(annotation, "__metadata__", ())
            base_type = annotation.__args__[0] if annotation.__args__ else str
            for m in metadata:
                if not isinstance(m, str):
                    continue
                if m in _REQUIRED_MARKERS:
                    explicit_required = True
                elif not description:
                    description = m
            prop = _json_schema_for(base_type)
        else:
            prop = _json_schema_for(annotation)

        if description:
            prop["description"] = description
        properties[param_name] = prop

        # 无默认值 或 显式标记 required → 必填
        if param.default is inspect.Parameter.empty or explicit_required:
            required.append(param_name)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required

    return schema
