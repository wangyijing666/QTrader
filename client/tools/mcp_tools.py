"""MCP 工具注册、Action 形状归一化、标签/超时注入（spec 88 §2.2 §2.3 §2.5）

本模块只做**纯函数 + 注册编排**，不 import `client.tools` 的模块级符号
（`manager` 一律由调用方传入），因此不会与 `client/tools/__init__.py` 形成
环形导入。

两处「非显然但必须做对」的地方：

1. **函数名即 action_id**。`client/app/agent.py:303` 走
   `agent.action_func(fn)`，而 Agently 取 `func.__name__` 作 action_id
   （`AgentlyToolManager.py:197`）。MCP 工具若共用一个内部函数名，39+N 个工具
   会在 Agently 侧**塌成一个**。故 `make_mcp_func` 把 `__name__` / `__qualname__`
   / `__doc__` / `__signature__` 全部伪装成该 Action 的身份。

2. **签名要为模型可读**。Agently 用 `inspect.signature` + `Annotated` 元数据
   生成给模型的 kwargs（`AgentlyToolManager.py:199-214`）；若只用
   `def _invoke(**kwargs)`，模型看到的参数表是**空的**。故按 JSON Schema 合成
   `inspect.Signature`，参数注解用 `Annotated[<python 类型>, "<描述>"]`。

   注：Agently 的 `kwargs` 结构不表达「必填」，`LocalFunctionActionExecutor`
   执行时直接 `func(**action_input)` 不做校验，所以这里**不设默认值**；
   必填信息由 `args_schema["required"]` 承载 —— 主对话路径
   （`chat_api.py:1468-1471`）用的正是 `manager.get_all_infos()` 的 `args`。
"""
from __future__ import annotations

import inspect
import logging
import re
from typing import TYPE_CHECKING, Annotated, Any, Callable

if TYPE_CHECKING:
    from client.services.mcp_client import MCPClient
    from client.tools.action_manager import Action, ActionManager

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30

_SAFE_RE = re.compile(r"[^A-Za-z0-9_]")
_MIN_DESC_LEN = 10

# 环形导入边界（spec §2.3）：`client.app.chat_api` 若尚未完成初始化，
# 待注入项先暂存在这里，由幂等的 `sync_labels()` 重试。
_PENDING_LABELS: dict[str, str] = {}
_PENDING_TIMEOUTS: dict[str, int] = {}


# ══ 命名与描述（§2.2）════════════════════════════════════════════════

def safe_token(text: Any) -> str:
    """不属于 `[A-Za-z0-9_]` 的字符一律替换为 `_`"""
    return _SAFE_RE.sub("_", str(text))


def action_name(server: str, tool_name: str) -> str:
    """Action 命名（写死，供断言）：`mcp_{server}_{tool}`（均已安全化）"""
    return f"mcp_{safe_token(server)}_{safe_token(tool_name)}"


def server_token_from_action(action_id: str, tool_name: str) -> str:
    """配置里找不到该 server 时，从 Action 名反推 server 标识（兜底标签用）"""
    core = action_id[len("mcp_"):] if action_id.startswith("mcp_") else action_id
    suffix = f"_{safe_token(tool_name)}"
    if suffix != "_" and core.endswith(suffix):
        core = core[: -len(suffix)]
    return core or action_id


def ensure_desc(desc: Any, server_label: str, tool_name: str) -> str:
    """描述规范化：不足 10 字则补后缀，保证既有「desc ≥ 10」断言成立（§2.3）"""
    text = desc.strip() if isinstance(desc, str) else ""
    if len(text) >= _MIN_DESC_LEN:
        return text
    text = (f"{text}（MCP {server_label}/{tool_name}）" if text
            else f"MCP 工具 {server_label}/{tool_name}")
    if len(text) < _MIN_DESC_LEN:  # pragma: no cover — server/tool 名极短时兜底
        text = f"通过 MCP 调用 {server_label} 的 {tool_name} 工具"
    return text


# ══ JSON Schema → args_schema / Python 签名（§2.3）════════════════════

# 表达"参数类型"的 JSON Schema 关键字。只要命中任一，就**不得**再补 `type`。
# 实测教训（2026-10-17，真实对话路径）：Tavily 的可空参数用
#   "time_range": {"anyOf": [{"enum": [...], "type": "string"}, {"type": "null"}], "default": null}
#   "exact_match": {"anyOf": [{"type": "boolean"}, {"type": "null"}], "default": null}
# 这种 **没有顶层 `type`** 的形状。旧实现照本 spec §2.3 的「type 缺失补 string」
# 无条件补了 `type: "string"` → 模型被告知 exact_match 是字符串 → 传字符串 →
# **Tavily 服务端 pydantic 校验直接拒绝**（MCPError: validation error for call[tavily_search]）。
# 单测当时用的是简单 schema，全绿；只有真机对话暴露。
_TYPE_KEYWORDS = ("type", "anyOf", "oneOf", "allOf", "$ref", "enum", "const")


def normalize_schema(schema: Any, action_desc: str) -> dict:
    """归一化 MCP `inputSchema`

    - 每个参数补非空 `description`（缺失 → `"<工具描述> · <参数名>"`）
    - `type` **只在完全没有任何类型关键字时**才补 `"string"`；
      带 `anyOf` / `oneOf` / `allOf` / `$ref` / `enum` 的复合 schema **原样保留**
      （补 `type` 会与它们冲突，并把模型引向错误的类型）
    - `required` 原样保留（缺失 → 不输出该键），并剔除未声明的属性名
    """
    src = schema if isinstance(schema, dict) else {}
    raw_props = src.get("properties")
    raw_props = raw_props if isinstance(raw_props, dict) else {}

    properties: dict[str, dict] = {}
    for param_name, param_spec in raw_props.items():
        spec = dict(param_spec) if isinstance(param_spec, dict) else {}
        if not any(key in spec for key in _TYPE_KEYWORDS):
            spec["type"] = "string"
        if not spec.get("description"):
            spec["description"] = f"{action_desc} · {param_name}"
        properties[str(param_name)] = spec

    out: dict[str, Any] = {"type": "object", "properties": properties}
    raw_required = src.get("required")
    if isinstance(raw_required, list):
        required = [r for r in raw_required
                    if isinstance(r, str) and r.strip() and r in properties]
        if required:
            out["required"] = required
    return out


_JSON_TO_PYTHON: dict[str, Any] = {
    "integer": int, "number": float, "boolean": bool,
    "object": dict, "array": list, "string": str,
}


def _python_type(param_spec: Any) -> Any:
    """JSON Schema 类型 → Python 类型（array 递归取 items；anyOf/oneOf 取首个非 null 分支）"""
    if not isinstance(param_spec, dict):
        return str
    # 可空参数的表达（实测 Tavily）：{"anyOf": [<真实类型>, {"type": "null"}]}
    for key in ("anyOf", "oneOf"):
        branches = param_spec.get(key)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict) and branch.get("type") not in (None, "null"):
                    return _python_type(branch)
            return str
    if param_spec.get("type") == "array":
        items = param_spec.get("items")
        inner = _python_type(items) if isinstance(items, dict) else str
        try:
            return list[inner]  # type: ignore[valid-type]
        except TypeError:  # pragma: no cover — inner 不是合法类型参数
            return list
    jtype = param_spec.get("type")
    return _JSON_TO_PYTHON.get(jtype if isinstance(jtype, str) else "", str)


def build_signature(schema: dict) -> inspect.Signature:
    """按 `args_schema` 合成可被 Agently 反射的签名（参数全部 KEYWORD_ONLY）

    **非必填参数必须给 `None` 默认值**。Agently 在反射时会把
    `Default: <值>` 追加进参数描述（`AgentlyToolManager.py:212-213`），模型才知道
    「这个可以不传」。若一律不给默认值，15 个参数在模型眼里**全是必填**，它就会
    给每个都编一个值 —— 实测给出 `time_range=""` 这种非法 enum，被服务端
    pydantic 直接拒绝（`Input should be 'day', 'week', 'month' or 'year'`）。

    既有 39 个工具的签名来自**真实 Python 函数**，本来就有默认值，所以只有
    合成签名的 MCP 工具会踩这个坑。
    """
    required = {str(r) for r in (schema.get("required") or [])}
    parameters = []
    for param_name, param_spec in (schema.get("properties") or {}).items():
        description = ""
        if isinstance(param_spec, dict):
            description = str(param_spec.get("description") or "")
        default = (inspect.Parameter.empty if str(param_name) in required else None)
        parameters.append(inspect.Parameter(
            str(param_name),
            inspect.Parameter.KEYWORD_ONLY,
            annotation=Annotated[_python_type(param_spec), description],
            default=default,
        ))
    return inspect.Signature(parameters=parameters)


# ── 入参兜底清洗（防"必然非法"的空值）────────────────────────────────

def _schema_types(param_spec: dict) -> set[str]:
    types: set[str] = set()
    if isinstance(param_spec.get("type"), str):
        types.add(param_spec["type"])
    for key in ("anyOf", "oneOf"):
        branches = param_spec.get(key)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    types |= _schema_types(branch)
    return types


def _enum_values(param_spec: dict) -> list:
    values: list = []
    if isinstance(param_spec.get("enum"), list):
        values.extend(param_spec["enum"])
    for key in ("anyOf", "oneOf"):
        branches = param_spec.get(key)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    values.extend(_enum_values(branch))
    return values


def sanitize_arguments(schema: dict, args: dict) -> dict:
    """丢掉**必然非法**的空值参数，其余原样透传

    实测（2026-10-17）：模型会给用不上的 enum 参数传空字符串，例如
    `time_range=""` → Tavily 服务端报
    `Input should be 'day', 'week', 'month' or 'year' [input_value='']`。

    这里**只**处理三种"必然非法"的情形，不做通用校验（那会与模型意图打架）：
    1. `""` 且该参数声明了 `enum` 而 `""` 不在其中 → 丢弃
    2. `""` 且该参数的类型不含 `string` → 丢弃
    3. `None` 且该参数的 schema 不接受 `null` → 丢弃
    """
    props = schema.get("properties") or {}
    kept: dict = {}
    for key, value in args.items():
        spec = props.get(key)
        if not isinstance(spec, dict):
            kept[key] = value
            continue
        if value == "":
            enums = _enum_values(spec)
            types = _schema_types(spec)
            if (enums and "" not in enums) or (types and "string" not in types):
                logger.debug("[MCP] 丢弃非法空值参数 %s=%r（schema 不接受空字符串）",
                             key, value)
                continue
        elif value is None:
            types = _schema_types(spec)
            if types and "null" not in types:
                logger.debug("[MCP] 丢弃 None 参数 %s（schema 不接受 null）", key)
                continue
        kept[key] = value
    return kept


def make_mcp_func(*, action_id: str, desc: str, schema: dict,
                  call: Callable[[dict], Any]) -> Callable[..., Any]:
    """把「一次 MCP 调用」包装成带真实身份与签名的普通函数

    `call` 收到的是模型传来的参数字典，原样转发给 MCP（不做 None 过滤：
    模型显式传 `null` 与省略参数是两种语义）。
    """

    def _invoke(**kwargs: Any) -> Any:
        return call(kwargs)

    _invoke.__name__ = action_id
    _invoke.__qualname__ = action_id
    _invoke.__doc__ = desc
    # setattr 而非直接赋值：`__signature__` 是 CPython 认、类型存根不认的钩子
    # （mypy: "has no attribute __signature__"），setattr 语义等价且不引入忽略注释。
    setattr(_invoke, "__signature__", build_signature(schema))
    return _invoke


# ══ 配置查找 ═════════════════════════════════════════════════════════

def find_server_by_url(url: str) -> dict | None:
    """按 url 在 `mcp.servers` 里反查 http 型 server（找不到 → None）"""
    if not url:
        return None
    from client.services.mcp_client import load_mcp_config

    for server in load_mcp_config().get("servers") or []:
        if server.get("type") == "http" and server.get("url") == url:
            return server
    return None


def connect_server(server: dict) -> MCPClient:
    """按配置建一个（惰性）MCPClient（http / stdio 两种传输）"""
    from client.services.mcp_client import MCPClient

    if server.get("type") == "http":
        return MCPClient.connect_http(server["name"], server["url"],
                                      headers=server.get("headers"),
                                      timeout=server["timeout"])
    return MCPClient.connect_stdio(server["name"], server["command"],
                                   args=server.get("args"),
                                   env=server.get("env"),
                                   timeout=server["timeout"])


# ══ 注册（§2.2 幂等 / §2.5）══════════════════════════════════════════

def register_client_tools(manager: ActionManager, client: MCPClient, *, server: dict | None,
                          server_name: str, url: str) -> list[Action]:
    """把一个 MCPClient 发现的工具逐个注册为 Action；返回本次新注册的列表

    幂等：已注册（`manager.has`）的直接跳过。
    """
    discovered = client.list_tools()
    if not discovered:
        # 连接失败 / 超时 / 服务端没有工具：三种情况在传输层已降级成 []，
        # 这里补一条 warning，保证「失败必有日志」可被断言（spec §2.2）。
        logger.warning("[MCP] server %s 未发现任何工具（连接失败或工具为空），已跳过",
                       server_name)

    actions, _ = register_discovered_tools(manager, discovered, server=server,
                                            server_name=server_name, url=url)
    return actions


def register_discovered_tools(manager: ActionManager, discovered: list[dict], *,
                              server: dict | None, server_name: str,
                              url: str) -> tuple[list[Action], int]:
    """发布本次白名单内的工具，返回新增 Action 和本次发现的可用工具数。"""
    whitelist = set((server or {}).get("tools") or [])
    actions: list[Action] = []
    available: set[str] = set()
    for tool in discovered:
        tool_name = (tool.get("name") or "").strip() if isinstance(tool, dict) else ""
        if not tool_name:
            continue
        if whitelist and tool_name not in whitelist:
            continue
        name = action_name(server_name, tool_name)
        if manager.has(name):
            available.add(name)
            continue
        try:
            actions.append(manager.register_mcp_tool(
                name=name,
                desc=tool.get("description") or "",
                server_url=url,
                tool_name=tool_name,
                args_schema=tool.get("inputSchema") or {},
                server=server,
            ))
            available.add(name)
        except ValueError as e:  # 重名竞态：跳过而非中断整批注册
            logger.warning("[MCP] 跳过工具 %s: %s", name, e)

    for wanted in whitelist:
        if not manager.has(action_name(server_name, wanted)):
            logger.warning("[MCP] 白名单工具 %s 在 server %s 上未发现，已跳过",
                           wanted, server_name)
    return actions, len(available)


def register(manager) -> int:
    """读配置 → 逐个 server 发现并注册；返回本次新注册数

    未启用 / 无 server / 缺 `mcp` 包 / 全部失败 → `0`，**任何失败静默降级**
    （不阻断服务启动）。
    """
    from client.services.mcp_client import load_mcp_config

    config = load_mcp_config()
    if not config.get("enabled"):
        return 0
    servers = config.get("servers") or []
    if not servers:
        return 0

    try:
        import mcp  # noqa: F401  # 惰性依赖：缺包只降级，不影响 client.tools 导入
    except Exception as e:  # noqa: BLE001
        logger.warning("[MCP] 未安装 mcp 包，跳过 MCP 工具注册"
                       "（.venv/Scripts/pip install mcp）: %s", e)
        return 0

    total = 0
    for server in servers:
        name = server.get("name")
        try:
            client = connect_server(server)
            actions = register_client_tools(manager, client,
                                            server=server,
                                            server_name=server["name"],
                                            url=server.get("url") or "")
            total += len(actions)
        except Exception as e:  # noqa: BLE001 — 单个 server 失败不影响其他
            logger.warning("[MCP] server %s 注册失败: %s", name, e)
    return total


def registered_names() -> list[str]:
    """已注册的 MCP 工具名（按注册顺序）"""
    from client.tools import manager

    return [n for n in manager.names() if n.startswith("mcp_")]


# ══ 标签 / 超时注入（§2.3）═══════════════════════════════════════════

def _desired_labels(servers: list[dict]) -> dict[str, tuple[str, int]]:
    """`{action_name: (标签, 超时)}`；超时 = server timeout + 5（桥接余量）"""
    from client.tools import manager

    out: dict[str, tuple[str, int]] = {}
    for action_id in manager.names():
        if not action_id.startswith("mcp_"):
            continue
        for server in servers:
            prefix = f"mcp_{safe_token(server['name'])}_"
            if not action_id.startswith(prefix):
                continue
            tool_part = action_id[len(prefix):]
            out[action_id] = (f"{server['label']}·{tool_part}",
                              int(server["timeout"]) + 5)
            break
    return out


def sync_labels() -> int:
    """把 MCP 工具的标签与超时注入 `chat_api` 的两张表（幂等，返回新注入数）

    - 一律 `setdefault` 语义：**不覆盖**既有 39 个工具的标签与超时；
    - `chat_api` 尚未就绪（环形导入中间态）→ 暂存进 `_PENDING_*`，下次重试。
    """
    from client.services.mcp_client import load_mcp_config

    servers = load_mcp_config().get("servers") or []
    items = _desired_labels(servers)
    for action_id, label in _PENDING_LABELS.items():
        items.setdefault(action_id, (label, _PENDING_TIMEOUTS.get(action_id,
                                                                 DEFAULT_TIMEOUT + 5)))
    if not items:
        return 0

    try:
        from client.app.chat_api import TOOL_LABELS, TOOL_TIMEOUTS
    except Exception as e:  # noqa: BLE001 — 环形导入：延后重试
        _PENDING_LABELS.update({k: v[0] for k, v in items.items()})
        _PENDING_TIMEOUTS.update({k: v[1] for k, v in items.items()})
        logger.debug("[MCP] chat_api 尚未就绪，标签注入延后: %s", e)
        return 0

    injected = 0
    for action_id, (label, timeout) in items.items():
        if action_id not in TOOL_LABELS:
            TOOL_LABELS[action_id] = label
            injected += 1
        TOOL_TIMEOUTS.setdefault(action_id, timeout)
        _PENDING_LABELS.pop(action_id, None)
        _PENDING_TIMEOUTS.pop(action_id, None)
    return injected
