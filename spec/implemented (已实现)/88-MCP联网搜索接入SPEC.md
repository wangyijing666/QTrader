# MCP 联网搜索接入 SPEC

- **状态**：implemented（2026-10-17 落地并真机验证；证据见 §5）
- **领域**：ai-agent
- **更新于**：2026-10-19（§2.6 契约修订：链路顺序调整 + 内建级补 10s 硬超时）
- **负责人**：QTrader
- **上游依据**：`docs/2026-10-16-简历能力补齐SPEC修改方案.md` Phase 1（🔴 投递红线）、§1 事实核对表第 1/2 条
- **落地对象**：`spec/implemented (已实现)/35-AI工具集ActionManager迁移SPEC.md:179-180`（预留签名）、`:318`（未实现项）

## 1. 背景 / 目标

35-spec §3.7 预留了 MCP 扩展点，但**从未实现**：`client/tools/action_manager.py:4` 只有一句「预留 MCP / Sandbox 扩展点」注释，全仓无任何 MCP 代码，`requirements.txt` 无 `mcp` 包，35-spec 的验收清单 `:318` 至今挂着「预留扩展点（MCP / Sandbox 注册）—— **未实现**」。与此同时，简历与面试题库已对外声明「接入 MCP 联网搜索（Tavily，HTTP 传输），按预留扩展点实现工具注册与动态发现」——这是清单中**唯一「简历已写、代码完全没做」**的项（`docs/2026-10-16-简历能力补齐SPEC修改方案.md:81`）。

**目标**：把 35-spec §3.7 的预留签名真正落地为「配置驱动 + 动态发现 + 失败静默降级」的 MCP 客户端与注册器，让数据官（CHARLES）能通过 MCP 调外网检索；同时把 `web_search` 从单层实现改造为**三级降级链**（Tavily MCP → 模型内建联网 → ddgs 短超时兜底；顺序于 2026-10-19 修订，见 §2.6），并把每级降级记成可被指标看板（spec 92）消费的结构化事件。

**两条硬约束贯穿全文**：
1. **工具总数 39 是把锁**：`tests/test_action_registration.py:30` 的 `EXPECTED_TOOL_COUNT = 39` 锁死了工具总数（注释 `:20-29` 记录了 31→39 的历史演进）。MCP 工具若在 import 期无条件注册，既有测试必红 → **MCP 注册必须 opt-in**，`settings.yaml` 的 `mcp.enabled` 默认 `false`，关闭时工具数仍为 **39**。
2. **默认调用范围**：`mcp.enabled=false` 时只调用 Agently 内建搜索。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 配置契约（`client/settings.yaml` 新增 `mcp` 段）

```yaml
mcp:
  enabled: false                 # ← 默认关闭：既有 39 工具契约不变（不变量）
  servers:
    - name: tavily               # 稳定标识，进 Action 名与 tags
      type: http                 # http | stdio，二选一
      url: https://mcp.tavily.com/mcp/
      headers: { Authorization: "Bearer ${TAVILY_API_KEY}" }   # 只放占位符
      tools: []                  # 空 = 动态发现全部；非空 = 白名单
      timeout: 30
    - name: fs                   # stdio 型（无 Tavily Key 时用于通路验证）
      type: stdio
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "."]
      tools: []
      timeout: 30
```

- **缺省语义（写死）**：`mcp` 段缺失、`enabled` 缺失或非 `true` → 一律视为**关闭**；`servers` 缺失或非列表 → 视为空列表。
- **字段规则**：`type∈{http,stdio}`；`type=http` 必须有非空 `url`，`type=stdio` 必须有非空 `command`（`args` 缺省 `[]`）；违反 → 跳过该 server 并打 `logger.warning`，**不抛异常**。
- **`env`（stdio 专属，2026-10-21 新增）**：可选 dict，传给子进程的额外环境变量；支持 `${VAR}` 占位符（与 `args` 同语义，变量缺失 → 跳过该 server）。非 dict → 视为 `{}`。HTTP 分支不产生该键。**为什么必须有**：MCP SDK 的 `StdioServerParameters.env` 只合并 `get_default_environment()` 的安全白名单（PATH/HOME 等），业务开关与 token 不显式传入，子进程一概收不到。
- **`timeout`**：整数秒，有效范围 **1–300**，缺省 **30**；越界 → 收敛到边界值。
- **`tools`**：`[]`/缺失 = 动态发现全部；非空 = 只注册列出的工具原名，未发现的名字跳过并 warning。
- **密钥**：`headers` / `args` 中的字符串支持 `${VAR}` 占位符，读取时从 `os.environ` 展开（**只读 `os.environ`，不自行加载 `.env`**）；变量缺失 → 该 server 跳过 + warning；**未展开的 `${...}` 原文绝不外发**。`settings.yaml` **不得出现明文密钥**。
- **读取入口**：`client/services/mcp_client.py::load_mcp_config() -> dict`（返回 `{"enabled": bool, "servers": list[dict]}`，任何异常 → `{"enabled": False, "servers": []}` + warning）；`mcp_enabled() -> bool` 是唯一开关判定入口。

### 2.2 签名契约（与 35-spec §3.7 逐字符对齐）

`client/tools/action_manager.py` 新增两个方法（**纯增，不改既有 `register` / `action` / `call` 签名**）：

```python
def register_mcp(self, *, name: str, url: str, headers: dict | None = None) -> list[Action]
def register_mcp_tool(self, *, name: str, desc: str, server_url: str,
                      tool_name: str, args_schema: dict,
                      server: dict | None = None) -> Action
```

- `register_mcp_tool` 的 `server` 为**可选**显式 server 配置（2026-10-21 新增）：缺省时按 `server_url` 反查 http 型配置，与旧行为等价；**stdio 型必须显式传入**，因为它没有 url、无法反查。修复前无条件 `connect_http`，stdio server 每次调用都报 `httpx2.UnsupportedProtocol: Request URL is missing an 'http://' or 'https://' protocol`。

- `register_mcp`：连接该 MCP server → 动态发现工具 → 逐个调用 `register_mcp_tool` → 返回本次注册的 `Action` 列表；**连接失败 / 超时 / 发现失败 → 返回 `[]` + `logger.warning`，绝不抛**（对齐 `client/services/llm_client.py:7-8` 的「任何失败都降级」立场）。`headers` 为 `None` 时走空 dict。超时取自 `mcp.servers[name].timeout`，未知 server 名取缺省 30。**幂等**：调用前用 `manager.has()` 跳过已注册项。
- `register_mcp_tool`：注册单个 MCP 工具并返回 `Action`。内部走既有 `self.register(func, name=name, desc=desc, args_schema=args_schema, tags=["mcp", server_label])`；`name` 与既有 Action 重名 → 抛 `ValueError`（沿用 `action_manager.py:91` 的既有语义，不新增语义）。`func` 是闭包，转调 `MCPClient.call_tool`；`server_label` = `mcp.servers` 里该 server 的 `label`，缺省取 `name`。
- **Action 命名（写死，供断言）**：`name = f"mcp_{server}_{tool_name}"`，其中 `server` / `tool_name` 中不属于 `[A-Za-z0-9_]` 的字符替换为 `_`。

### 2.3 注册出的 Action 必须满足的既有断言（逐条对应）

| 既有断言 | 锚点 | 本 spec 的满足方式（写死） |
|---|---|---|
| 描述长度 ≥ 10 | `tests/test_action_registration.py:62-64` | 注册前规范化：`desc` 长度 < 10 时补后缀 `f"（MCP {server_label}/{tool_name}）"`，保证最终 `Action.desc` ≥ 10 |
| 每个参数有 description | `:66-73` | MCP `inputSchema` 归一化：`properties` 中缺 `description` 的参数补 `f"{action_desc} · {param_name}"`（非空）；~~`type` 缺失补 `"string"`~~ → **⚠️ 该规则已按实测更正，见下方勘误**；`properties` 缺失补 `{}`；`required` 原样保留（缺失 → `[]`） |
| 参数类型不得全为 string | `:75-82` | 归一化**不得覆盖** MCP 声明的 `type`（`integer`/`array`/`object` 原样透传）；该断言另由 39 个本地工具兜底 |
| 每个工具必须有 server 中文标签 | `:84-98` | 注册成功后向 `client/app/chat_api.py::TOOL_LABELS` **注入**：`TOOL_LABELS[action_name] = f"{server_label}·{tool_name}"`（纯字符串拼接，可断言）。**⚠️ 实测补充（L4）**：只注入服务端**不够** —— 前端 `chat.ts:392` 的优先级是 `o.label \|\| 前端静态 TOOL_LABELS \|\| o.name`，而服务端 `label` **原本只在手写 httpx 循环路径下发**（`chat_api.py:1363`）；实际跑的 **Agently 路径**（`:895` / `:902` / `:928`）**不带 `label`** → 卡片显示英文原名 `mcp_tavily_tavily_search`。已补（见下方条目更正） |
| LLM 类工具有显式超时 | `:100-113` | 同批注入 `TOOL_TIMEOUTS[action_name] = server_timeout + 5`（桥接开销余量）；`tests/test_mcp_registration.py` 断言 `TOOL_TIMEOUTS.get(name, 30) >= 31` 且 `> server_timeout` |

- **label/timeout 注入方式**：`client/tools/mcp_tools.py::sync_labels() -> int` 做惰性注入（`try: from client.app.chat_api import TOOL_LABELS, TOOL_TIMEOUTS`）。**以 `setdefault` 写入**（不覆盖既有 39 个工具的标签与超时）。
- **注入时机**：正常启动在 `chat_api` 初始化完成后调度后台发现，新增工具发布时同步注入标签与超时。显式同步注册遇到 `chat_api` 尚未就绪时，原有 `_PENDING_LABELS` / `_PENDING_TIMEOUTS` 机制保留待注入项，下次调用 `sync_labels()` 时重试。
- **不改 `client/app/chat_api.py` 源码**：注入是运行期字典写入，该文件的 `TOOL_LABELS`（`:36`）/ `TOOL_TIMEOUTS`（`:361`）/ `:1363` 的 `TOOL_LABELS.get(tool_name, tool_name)` 查找逻辑一律不动。
  **⚠️ 更正（L4 实测，2026-10-17）**：该条按**字面**已被突破 —— Agently 路径的三处事件（`:895` / `:902` 的 `tool`、`:928` 的 `tool_result`）**新增了 `label` 字段**，否则 MCP 工具在对话里恒显示英文原名（原因见上表标签行）。按**意图**仍完整保持：没有硬编任何 MCP 名字、`:1363` 的查找逻辑一字未动、取值仍走 `TOOL_LABELS.get(name, name)` 的既有约定。
- **非必填参数必须"看起来可省"（L4 实测后新增）**：`build_signature` 按 `args_schema.required` 给非必填参数补 `default=None`。Agently 会把 `Default: <值>` 追加进参数描述（`AgentlyToolManager.py:212-213`），这是模型判断"可省"的唯一依据。**不补会让 15 个参数在模型眼里全必填**，它就会给每个都编值 —— 实测给出 `time_range=""` 这种非法 enum，被服务端 pydantic 直接拒绝（`Input should be 'day', 'week', 'month' or 'year'`）。既有 39 个工具的签名来自真实函数、本来就有默认值，故只有 MCP 工具会踩。
- **入参兜底清洗（L4 实测后新增）**：`client/tools/mcp_tools.py::sanitize_arguments(schema, args)` 只丢弃**必然非法**的空值 —— `""` 撞 `enum`（且 `""` 不在其中）或参数类型不含 `string`；`None` 撞不接受 `null` 的 schema。其余一律原样透传（不做通用校验，避免与模型意图打架）。注册出的闭包**必须**先清洗再调 `MCPClient.call_tool`。

**⚠️ `type` 缺失补 `"string"` 的规则已更正（L4 实测，这是最严重的一处勘误）**

原规则对**所有**缺顶层 `type` 的参数补 `"string"`。但真实 MCP server 用 `anyOf` 表达**可空参数**，例如 Tavily：

```json
"exact_match": { "anyOf": [{"type": "boolean"}, {"type": "null"}], "default": null }
"time_range":  { "anyOf": [{"enum": ["day","week","month","year"], "type": "string"}, {"type": "null"}], "default": null }
```

补出来的 `{"type": "string", "anyOf": [...]}` 把 `exact_match` 描述成**字符串** → 模型传字符串 → Tavily 的 pydantic 校验拒绝**整次调用**：

```
MCPError: Internal error: 1 validation error for call[tavily_search]
exact_match
```

**更正后的规则**：仅当参数 schema **完全不含**任何类型关键字（`type`/`anyOf`/`oneOf`/`allOf`/`$ref`/`enum`/`const`）时才补 `"string"`；带复合关键字的**原样保留**。`_python_type` 同步支持 `anyOf`/`oneOf`（取首个非 null 分支，使 Agently 反射出的类型是 `bool`/`str` 而非一律 `string`）。

> 为什么单测没抓到：旧单测用的都是**简单 schema**（`{"type": "string"}` 这种），补 `type` 的行为恰好"看起来正确"。回归测试 `tests/test_mcp_registration.py::TestCompositeSchema` 现在**逐字使用真实 Tavily schema**。

### 2.4 同步 / 异步桥接契约（`client/services/mcp_client.py`）

MCP SDK 是 asyncio 原生，工具层是同步函数。**复用仓库已验证模式**：`client/app/chat_api.py:841-865` 的「后台 asyncio 线程 + `queue.Queue` 桥回同步循环」（该处注释 `:841-842` 已写明「Flask SSE 是同步生成器，因此用后台 asyncio 线程消费、queue 转投回同步循环」）。

- **不变量 1**：**调用线程内禁止出现 `asyncio.run(...)`**。`search_tool.py:33` 的现状（在调用线程直接 `asyncio.run`）是本条要清除的反例：调用线程若已有事件循环 → `RuntimeError: This event loop is already running`。注：`chat_api.py:858` 的 `asyncio.run` 位于**本模块新建的独占后台线程内**，不违反本条。
- **不变量 2**：桥接实现为进程内**单例**——`threading.Thread(daemon=True, name="mcp-async-pump")` 内 `asyncio.new_event_loop()` + `loop.run_forever()`；业务侧 `asyncio.run_coroutine_threadsafe(<async 包装>, loop).result(timeout=...)`。协程对象在**桥接线程内创建并 await**，不在调用线程创建。
- **超时**：`result(timeout=...)` 抛 `concurrent.futures.TimeoutError` → 捕获 → 返回错误体 + warning；该 coroutine 走 `future.cancel()`。超时秒数 = server `timeout`。
- **公开签名（写死）**：

```python
class MCPClient:
    @classmethod
    def connect_http(cls, name: str, url: str, headers: dict | None = None,
                     timeout: int = 30) -> "MCPClient"
    @classmethod
    def connect_stdio(cls, name: str, command: str, args: list[str] | None = None,
                      timeout: int = 30, env: dict | None = None) -> "MCPClient"
    def list_tools(self, timeout: int | None = None) -> list[dict]   # [{name, description, inputSchema}]
    def call_tool(self, tool_name: str, args: dict | None = None,
                  timeout: int | None = None) -> dict
    def close(self) -> None                                          # 幂等
```

- `list_tools` 失败 → `[]` + warning；`call_tool` 成功 → `{"ok": True, "data": <MCP result>, "server": name, "tool": tool_name}`；失败/超时 → `{"ok": False, "error": "<原因>", "server": name, "tool": tool_name}`，**绝不抛**。
- 后台发现复用 `MCPClient.discover_tools()`，连接失败向后台任务抛出，成功返回空列表时显示发现成功、可用工具数为 0。设置接口只返回脱敏后的状态和失败摘要。
- **惰性依赖**：`mcp` 包只在 `connect_*` / 调用路径内 import。`ImportError` → `client/tools/mcp_tools.py::register()` 返回 `0` + warning，**不阻断服务启动、不影响 `client.tools` 包的导入**（这是可导入性不变量）。
- ~~使用 `mcp.client.streamable_http.streamablehttp_client`（HTTP）与 `mcp.client.stdio.stdio_client`（stdio）+ `mcp.ClientSession`。~~
  **⚠️ 实测更正（2026-10-17，`demo/_probe_mcp_api.py` 实证）**：本节原文按 `mcp` **1.x** 写，而实际安装的是 **2.3.0**，HTTP 传输有三处不同：
  1. 符号名是 `mcp.client.streamable_http.streamable_http_client`（**带下划线**）—— 原文的 `streamablehttp_client` 在 2.3.0 里**不存在**；
  2. 该函数**不收 `headers`** 参数 —— 必须经 `create_mcp_http_client(headers=...)` 自建 `httpx2.AsyncClient` 并传 `http_client=`，且由调用方负责 `aclose()`；
  3. 它产出的是 **2 元组 `(read, write)`**（1.x 是三元组带 `get_session_id`）。
  4. SDK 模型的**字段名是 snake_case**（`Tool.input_schema`、`CallToolResult.is_error` / `structured_content`），camelCase 只是 pydantic **别名**、属性访问取不到 —— 必须两种拼写都读（实现见 `mcp_client._field`）。
  stdio 侧（`stdio_client` + `StdioServerParameters`）与 `ClientSession` / `initialize()` / `list_tools()` / `call_tool(name, arguments)` 与原文一致。

### 2.5 注册入口契约

- 导入 `client.tools` 只注册内置 Action。正常模式启动时，`client/app/server.py` 在 Flask 初始化后调用 `client/tools/mcp_runtime.py::start_discovery()`。每个有效配置的 MCP 服务独立后台发现，启动和其他 MCP 服务均无需等待其结果。
- `GET /api/local/settings/mcp` 返回启用状态与各服务最近一次发现的状态、可用工具数和失败摘要。`POST /api/local/settings/mcp/retry` 只接受已启用的配置名 `name`，立即返回 `202`，同名服务尚在连接时复用本次尝试。设置页通过「MCP 服务 → 重试连接」调用该入口并显示结果。
- 发现成功后按配置白名单发布本次新增 Action，已登记工具保持去重。`role_agents` 使声明且获准使用新增 Action 的角色缓存失效，下一次角色请求会装载这些工具。正在执行的请求继续使用原来的角色实例。
- 保留显式同步注册入口 `register_mcp_tools()` 和 `mcp_tools.register(manager)`，返回新增数；未启用、缺依赖或全失败时返回 `0`。本入口用于显式调用，不参与导入和启动。

### 2.6 三级降级链契约（改造 `client/tools/search_tool.py`）

顺序写死（**2026-10-19 修订**）：**一级 Tavily MCP → 二级模型内建联网（Agently `Search`，硬超时 10s）→ 三级 ddgs 短超时兜底（硬超时 5s）**。

> **修订理由**（原文顺序为「内建 → MCP → ddgs」）：内建级的 `backend="auto"` 底层仍是 ddgs 的多引擎串行（yahoo / brave / duckduckgo / google / startpage / mojeek），网络不通时逐引擎超时叠加——**2026-10-19 实测 6 引擎累计 3 分 14 秒**，把角色拖到 180s 上限且产出 0 字；而它与三级 ddgs **同源**，一级失败时三级几乎必然也失败。Tavily MCP 是独立通道，同次实测 2s 内返回。故把 MCP 提前，并给内建级补硬超时围栏。

- **开关（唯一）**：链路级别由 `mcp_enabled()` 决定。`mcp.enabled=false`（默认）→ **只跑内建级**；`mcp.enabled=true` → 三级全开。
- **内建级硬超时（2026-10-19 新增）**：`_run_in_bridge(_call, AGENTLY_TIMEOUT)`，`AGENTLY_TIMEOUT = 10`（秒）。超时由桥接抛 `concurrent.futures.TimeoutError` 并取消桥接线程内的 task，调用方据此降级（事件 `reason=timeout`）。与三级 ddgs 的 5s 硬超时同思路——**任何一级都不得无期限等待**。
- **同质搜索去重**：按 `(max_results, query)` 查模块级 60 秒缓存，命中不重新检索，返回深拷贝和 `search_cached: true`。Trace 显示缓存来源状态属于原查询。
- **内建级调用形态不变（不变量）**：仍是 `await __SEARCH_INSTANCE.search(query, max_results=max_results)`（模块级实例 `search_tool.py:14` 保留原名，测试以 `patch.object(search_mod, "__SEARCH_INSTANCE", fake)` 注入 async 替身），**只替换驱动方式**（`asyncio.run` → 2.4 的桥接）。否则 `tests/test_tools_strategy_file_coverage.py:540-544, 584-592, 622-632` 的 9 条既有用例会碎。
- **降级触发**：当前级「抛异常 / 超时 / 返回空列表」→ 进入下一级，各记一条事件。
- **返回契约（只增不改，写死每个分支）**：

| 分支 | 返回体 | 既有断言约束 |
|---|---|---|
| 缺 `query` | `{"error": "缺少参数: query"}`（**不加 `provider`**） | `tests/test_tools_strategy_file_coverage.py:553` 用 `==` 锁死，加字段即红 |
| 一级/二级/三级拿到结果 | `{"data": [{"title":…, "url":…, "snippet":…}, …], "total": <len>, "provider": <level>}` | `:566-569` 只断言 `total` 与条目三字段等值 → 通过 |
| 全链无结果 | 固定错误文案及 `search_statuses` | 不回显关键词 |
| 异常且链路关闭 | 固定错误文案及 Agently 状态 | 不回显原始异常 |

  → **`provider` 只出现在「有结果」分支**，取值域固定 `{"agently", "tavily_mcp", "ddgs"}`；条目恰好 3 个键（`title`/`url`/`snippet`），缺字段补空串。
  `provider` 仍仅在链路开启且返回候选时附加。`search_statuses` 记录已执行的各来源：返回候选、空结果、未就绪、超时、错误、解析失败或缺依赖；没有执行的来源不记录。Trace 不保存搜索词、原始异常或候选载荷。
  Agently 和直接 DDGS 的结果归一化为同一结构，保留实际返回的 `href` / `body`；对话仍单独校验标题和 HTTP(S) 链接。
- **MCP 级选择器（一级）**：只接受 `mcp_tavily_search` 或 `mcp_tavily_tavily_search`；若均未注册，记录 `reason=unavailable`。通用搜索的调用参数固定 `{"query": query, "max_results": max_results}`，由应用读取本轮独立命令并发起。模型不能调用公网搜索 Action。
- 106 中的公开板块分析可由宿主直接调用已登记的 Tavily 搜索。它使用经行情源确认的名称与日期窗口，结果仅作为当轮分析的公开报道证据。该入口不经过通用搜索链，模型仍不能直接执行 Tavily。
- **MCP 级结果映射**：取 MCP 结果 `content[]` 中 `type == "text"` 的文本块，尝试 `json.loads`；命中 `{"results": [{"title","url","content"}…]}` 结构 → 映射为 `title/url/snippet`（`content`→`snippet`）；无法解析为该结构 → 该级失败（事件 `reason=parse`）降下一级。
- **三级 ddgs（写死映射与超时）**：`ddgs.DDGS(timeout=5).text(query, max_results=n)`，结果 `title`→`title`、`href`→`url`、`body`→`snippet`；单次硬超时 **5 秒**（短超时兜底，不得拖长工具轮次）。实现为模块级可替换入口 `search_tool.__DDGS_SEARCH__`（`None` → 惰性 import 真实实现；测试注入 fake，**单测不打外网**）。惰性 import：`ImportError` → 跳过三级（事件 `reason=missing_dep`）。
- **降级事件（供 spec 92 看板消费）**：每次跨级由 `search_tool._emit_fallback(from_provider, to_provider, reason)` 写**一条结构化日志**：

  ```
  logger.warning("[search-fallback] from=%s to=%s reason=%s", from_provider, to_provider, reason)
  ```

  `from_provider` / `to_provider` ∈ `{agently, tavily_mcp, ddgs, none}`（跨级起点固定为链路下一级）；`reason` ∈ `{error, timeout, empty, unavailable, parse, missing_dep, disabled}`。**事件形状是契约**——spec 92 以此为采集源；本 spec 不新增 `client/infra/metrics.py` 改动。
- **`web_search` 签名与 `args_schema` 逐字符不变**（保 `query: Annotated[str, "搜索关键词", "required"]`、`max_results: Annotated[int, "返回结果数量（1~10）"] = 5`；`as_str` / `as_int(default=5, lo=1, hi=10)` 校验顺序不变）→ `tests/test_action_registration.py:37,125-128` 的 required 断言与 `:62-64` 的描述长度断言不破。
- `search_tool.register(manager)` 仍只注册 `web_search` 一个 Action，**返回值仍为 `1`**。
- **可测性接缝**：`search_tool.mcp_chain_enabled() -> bool`（读 `mcp.enabled`，读失败 → `False`）是链路开关的唯一判定入口，测试可 `monkeypatch` 锁定默认路径（避免开发机 `settings.yaml` 打开开关时既有用例误红）。

### 2.7 数据官（CHARLES）角色接入

- **2026-10-21 修订**：不再向 `CHARLES_TOOLS` 追加（该常量已删除）。MCP 工具注册后对所有 agent 可见；角色工具池由 SKILL 的 `tools` 字段决定。
- **2026-10-21 二次修订（资金流工具）**：`charles-data/SKILL.md` 的 `tools:` 显式声明 4 个资金流工具（`mcp_stockdata_stock_zt_pool` / `_stock_fund_flow` / `_stock_lhb_ggtj_sina` / `_stock_north_flow`），其余两个（两融、大宗）不声明。
  - **为什么现在要硬编**：角色隔离（spec 97）成立后，不写进 SKILL 的工具对子 agent 不可达；此前「MCP 工具名不硬编」的前提是角色池无运行时消费者，已失效。
  - **漂移缓解**：`role_agents._register_role_tools` 对未注册的工具 warning 后跳过；`test_declared_tools_are_registered` 对 `mcp_` 前缀豁免静态校验；名字仍需随 `mcp.servers` 变更手工同步（已知代价）。
  - **上下文管理**：6 个工具定义实测 1,917 字符。只选 4 个常用项（省 684 字符）；同时 `supervisor._ROLE_ONLY_TOOL_PREFIXES` 让主 agent 不再注册 `mcp_stockdata_*`，主 agent 工具定义 20,623 → 18,706 字符（省 1,917）。两端相抵后**净减少约 684 字符**。
  - **路由**：资金流关键词（龙虎榜/北向/资金流/涨停池/连板等）已加入 `charles-data` 的 `keywords`，由 `test_fund_flow_queries_route_to_charles` 锁定。
- `client/prompts/skills/charles-data/SKILL.md` 正文「与 Action 的配合」/「约束」各补一句 MCP 联网搜索的适用边界：**该调**——`get_stock_news` 之后需要交叉验证的时效性事件、用户明确要求「上网查」的行业/政策动态；**不该调**——本地工具已能给出的行情/财务/研报数值（`:36` 已禁编造数据）、全市场批量选股（`:37` 归 zoe）。

### 2.8 不变量 / 边界

- `mcp.enabled=false` 时不会启动外部 MCP，`web_search` 只运行并记录 Agently 内建搜索。
- MCP 相关任何失败 ⇒ 降级 + warning，**绝不阻断服务启动、绝不抛到模型循环**。
- `ActionManager.call` 的「透明直通」语义不变（`action_manager.py:144-154`、`tests/test_action_registration.py:163-184`）。
- 密钥只从环境变量进入内存，**不落 `settings.yaml`、不落日志**（日志只打 server 名与工具名）。

### 2.9 已知可疑行为（锁住现状，改不改另开 issue）

- `search_tool.py:33`：调用线程内 `asyncio.run` —— 现状被 9 条既有用例的 async fake 依赖；本 spec 只换驱动方式（2.4），**不改调用形态**。
- `search_tool.py:44-45`：异常被吞成 `{"error": …}` 且不带 `provider` —— **有意保留**，`:610` 断言锁住文案；诊断信息靠 2.6 的降级事件日志承载。
- `tests/test_action_registration.py:30` 的 `EXPECTED_TOOL_COUNT` 与环境配置耦合：若开发机把 `mcp.enabled` 置 `true`，该断言会红。**这是有意设计**（工具数变更必须显式对账），缓解见 2.6 的 `mcp_chain_enabled` 接缝与 3 的默认用例。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

> 2026-10-17 全部勾选。证据：`docs/metrics/phase1_mcp_live_20261017.txt`（L3 真机）、
> `docs/2026-10-17-MCP联网搜索真机验证记录.md`（含 L4 与 5 处勘误）、
> `docs/metrics/phase1_l4_browser_mcp_label.png`（L4 截图）。

- [x] 默认关闭时工具数仍为 39：`.venv/Scripts/python pytest tests/test_action_registration.py -v` 全绿，`TestRegistration::test_tool_count`（`EXPECTED_TOOL_COUNT = 39`）通过 —— 实测 `manager.count()==39`、`CHARLES_TOOLS` 长度 17
- [x] 开启后 +N 有测试：`tests/test_mcp_registration.py::TestRegisterMcpToolsEntry::test_tool_count_increases_when_enabled` 断言 `manager.count() == 39 + N` 且 `N >= 1`（fake session，**不打网络**）
- [x] `TestMcpBackgroundDiscovery` 验证工具导入无连接、慢服务不影响其他服务、同名重试合并、失败后恢复工具与角色缓存更新。`McpServicesCard.test.ts` 验证设置页空状态、按服务重试与结果更新。
- [x] `tests/test_mcp_client.py` 覆盖 `connect_http` / `list_tools` / `call_tool` / 超时 / 连接失败降级 五类，且断言「失败返回 `[]` 或错误体、绝不抛」
- [x] `tests/test_mcp_registration.py` 断言注册出的 Action 通过描述长度、参数描述、参数类型三项（`tests/test_action_registration.py:62-82` 同口径）+ `TOOL_LABELS` 有标签 + `TOOL_TIMEOUTS > server_timeout`
- [x] `web_search` 契约不破：`tests/test_tools_strategy_file_coverage.py::TestWebSearch` 9 条全绿（该文件唯一改动 = 新增 autouse fixture 锁定 `mcp_chain_enabled=False`，**零断言改动**）
- [x] 三级降级链可观测：`pytest tests/test_mcp_registration.py -k fallback -v` 断言四类原因（`error`/`empty`/`timeout`/`missing_dep`）各产生对应 `[search-fallback]` 日志行，且「有结果」分支必含 `provider ∈ {agently, tavily_mcp, ddgs}` —— 真机另见 `reason=empty` 与 `reason=parse`/`unavailable` 实测
- [x] **开启后真实调用一次联网搜索成功**（人工步骤，`mcp.enabled=true` + Tavily Key）—— **L3**：`POST https://mcp.tavily.com/mcp/` 200/202、动态发现 5 工具、真实 `call_tool` `ok=True`；**L4**：浏览器里工具卡片显示 `✓ 联网搜索·tavily_search`。JSON 已进 §5 与账本 Phase 1 行
- [x] **L4 浏览器验证（本 spec 新增验收项）**：真实浏览器走「发消息 → 模型调用 MCP 工具 → 卡片显示」，断言卡片标签为中文 `联网搜索·tavily_search`、后端 `[MCP]` 零失败、console 零 error
- [x] **复合 schema 不被改坏（本 spec 新增验收项）**：`TestCompositeSchema` 用真实 Tavily schema 断言 `anyOf` 参数**没有**被补顶层 `type`
- [x] **非必填参数可省 + 入参清洗（本 spec 新增验收项）**：`TestOptionalParamsAndArgumentGuard` 断言非必填参数 `default is None`、非法空值被丢弃、且注册出的 Action 真的先清洗再调 MCP
- [x] 35-spec 的复选框已勾：`spec/implemented (已实现)/35-AI工具集ActionManager迁移SPEC.md:318` 改为 `- [x]` 并注明「落地于 spec 88」
- [x] `spec/README.md` 已加 88（`planned` 23→22、`implemented` 78→79，索引一致性脚本核对通过）
- [x] `requirements.txt` 已加 `mcp==2.3.0` 与 `ddgs==9.14.4`（附用途注释），`pip install -r requirements.txt` 成功；缺包时 `client.tools` 仍可导入（有专门测试）
- [x] **测试全绿（如实口径）**：`13 failed / 2635 passed / 10 skipped` —— 13 个失败与 Phase 0 基线**逐条同名**（环境/数据类，非本次引入），收集总数 `2635+13+10=2658` 账目自洽。`mypy client/` 全仓 **427 errors in 104 files**（Phase 0 未记录该基线；本次改动**未增加**条数），受影响文件里新增 **0** 条 —— **不得**宣称「类型检查全绿」
- [x] 文档 / 示例已同步：`client/settings.yaml.example`（**入库**的 `mcp` 段示例，含推荐白名单）、`client/settings.yaml`（本地、gitignored）、`client/prompts/skills/charles-data/SKILL.md` 适用边界已补

## 4. 风险与前置依赖

- **前置依赖**：`mcp`（Python MCP SDK，PyPI 包名 `mcp`，提供 `streamablehttp_client` / `stdio_client` / `ClientSession`）、`ddgs`（`duckduckgo-search` 的后继包）、Tavily MCP 端点 + `TAVILY_API_KEY`、已实现的 `ActionManager`（35-spec）、已验证的同步↔异步桥接模式（`client/app/chat_api.py:841-865`）。无数据库/表依赖。
- **风险等级**：中。
- **主要风险**：
  1. **Tavily MCP 端点不可用 / 需付费**（方案 §4 R1）→ Phase 1 阻塞。
  2. **工具数断言耦合**：`EXPECTED_TOOL_COUNT = 39` 与开关状态强耦合。
  3. **事件循环冲突**：MCP SDK 原生 asyncio，误用调用线程内 `asyncio.run` 会 `RuntimeError`。
  4. **`provider` 字段外溢**：若加进「缺参数 / 无结果」分支，`tests/test_tools_strategy_file_coverage.py:553, 600` 的 `==` 断言立即变红。
  5. **环形导入**：`chat_api` ↔ `client.tools` 的标签注入时机。
  6. **Windows + stdio 型 MCP**：`npx` 在 Windows 上需 `.cmd` 后缀与 UTF-8 管道编码。
- **缓解措施**：
  1. **先接 stdio 型 MCP 验证通路**（本机 `npx` filesystem server），再切 Tavily；Tavily 不可用则改接其他 HTTP MCP 服务（契约与代码零改动，只改 `servers[]` 配置）。
  2. 开关默认 `false` + 2.6 的 `mcp_chain_enabled()` 接缝，让默认用例显式锁定「关闭态」。
  3. 2.4 的独占后台事件循环单例 + 单测 fake session（不打网络）。
  4. 表格 2.6 逐分支写死：`provider` **只加在「有结果」分支**。
  5. `setdefault` 注入 + `_PENDING_*` + 幂等 `sync_labels()`；默认关闭时不进入该分支。
  6. stdio 走 `command` + `args` 显式配置，Windows 下写 `npx.cmd`；失败即降级（不阻塞）。
  7. **回退**：`mcp.enabled=false` 一键回到现状，主流程零影响（方案 Phase 1 回退条款）。
- **预计工作量**：2–4 小时（方案 Phase 1 预估；含 2 个测试文件与 `web_search` 改造）。

## 5. 实现锚点

- **后台发现与手动重试（2026-11-20）**：[运行时](../../client/tools/mcp_runtime.py)、[设置接口](../../client/app/settings_api.py)、[设置卡片](../../client/ui/src/components/settings/McpServicesCard.vue)。本地 `restart.bat` 在两项 MCP 仍处于连接中时通过前后端健康检查。浏览器单独重试 A 股资金流，状态由正在连接转为发现成功，显示 6 个可用工具。Tavily 同期保持 1 个可用工具。
- **实现（已落地，2026-10-17）**：
  - 新建 `client/services/mcp_client.py`：`load_mcp_config` / `mcp_enabled` / `_expand_str` / `_expand` / `_normalize_server` / `_clamp_timeout` / `MCPBridge`（单例后台事件循环线程 `mcp-async-pump`，协程在桥接线程内创建）/ `MCPClient`（**惰性连接**：`connect_*` 只记录传输参数，会话按次开合）/ `_field`（兼容 snake_case 字段名与 camelCase 别名）
  - 新建 `client/tools/mcp_tools.py`：`safe_token` / `action_name` / `server_token_from_action` / `ensure_desc` / `normalize_schema` / `build_signature` / `make_mcp_func` / `find_server_by_url` / `register_client_tools` / `register` / `registered_names` / `sync_labels`（+ `_PENDING_LABELS` / `_PENDING_TIMEOUTS` 环形导入暂存）
  - 改造 `client/tools/action_manager.py`：**纯增** `register_mcp` / `register_mcp_tool`（+71 行，既有代码零改动）
  - 改造 `client/tools/__init__.py`：`register_mcp_tools()` + `CHARLES_TOOLS` 动态追加
  - 改造 `client/tools/search_tool.py`：三级链路 + `_emit_fallback` + `__DDGS_SEARCH__`（线程 join 硬超时 5s）+ `mcp_chain_enabled` + `_pick_mcp_search_tool` + `_map_mcp_payload`
  - 配置与文档：`client/settings.yaml.example`（**committed** 的 `mcp` 段示例，含推荐白名单）、`client/settings.yaml`（本地、gitignored）、`requirements.txt`（`mcp==2.3.0` / `ddgs==9.14.4`）、`client/prompts/skills/charles-data/SKILL.md`（`tools:` 行按 §2.7 未动）
- **测试（已落地）**：新建 `tests/test_mcp_client.py`（**71** 条：桥接 / 连接 / 发现 / 调用 / 配置解析 / **真实 SDK 类型**）、`tests/test_mcp_registration.py`（**99** 条：命名 / Action 形状 / 复合 schema / 可省参数与入参清洗 / 注册 / 标签注入 / 三级降级链 / ddgs 硬超时）；`tests/test_tools_strategy_file_coverage.py` **仅加 1 个 autouse fixture**（钉死 `mcp_chain_enabled=False`，**零断言改动**）。两文件合计 **170** 条。
- **回归（2026-10-17 最终实测）**：`13 failed / 2635 passed / 10 skipped（128.66s）`——失败项与 Phase 0 基线（`13 failed / 2378 passed`）**逐条同名，零回归**；收集总数 **2658 = 2635 + 13 + 10**（账目自洽）；新增 **170** 条 = 2635 − 2465。
- **类型检查**：全仓 `mypy client/` 实测 **427 errors in 104 files**（`types-PyYAML` 未装、`flask_compress`/`apscheduler` 无存根、Flask 视图 `tuple[Response, int]` 等），**Phase 0 未记录该基线**（与 `vue-tsc` 的既有错误同类；首次测量为 431 条 / 106 文件，本次改动后**未增加**）。本次改动在受影响文件里**新增 0 条**：唯一那条属**未改动的既有代码**（`action_manager.py::_json_schema_for` 里 `args = get_args(annotation)` 的赋值类型冲突，行号随插入代码而移动，当前为 `:352`），`git diff --stat` 显示该文件的改动只有新增方法、无修改。
- **真机证据（2026-10-17，L3 真实 HTTP）**：脚本 `demo/_verify_mcp_live.py`，报告原文 `docs/metrics/phase1_mcp_live_20261017.txt`。要点：
  - `POST https://mcp.tavily.com/mcp/` → **200 / 202**，`${TAVILY_API_KEY}` 在真实路径上成功展开（未展开占位符零外发）；
  - 动态发现 **5** 个工具：`tavily_search`(15 参数) / `tavily_crawl`(11) / `tavily_map`(8) / `tavily_extract`(6) / `tavily_research`(2)，**参数名、描述、`required` 全部读到**；
  - 导入期工具数 **39 → 44**、`CHARLES_TOOLS` **17 → 22**；再次调用**幂等**（新增 0）；
  - 注入结果：`TOOL_LABELS["mcp_tavily_tavily_search"] = "联网搜索·tavily_search"`、`TOOL_TIMEOUTS = 35`（= server 30 + 5）；
  - 真实 `call_tool` → `ok=True` / `isError=False` / `content[0].type=text`；`_map_mcp_payload` 从真实 payload 映射出 3 条结果（`content` → `snippet`）；
  - 完整 `web_search` → `provider=agently`，**改造后的一级真实可用**（证明用桥接替换「调用线程内 asyncio 的 run 入口」没有破坏 Agently 内建联网）；
  - 强制一级返回空 → `provider=tavily_mcp` + 降级事件 `[search-fallback] from=agently to=tavily_mcp reason=empty`；
  - 白名单 `tools: ["tavily_search"]` 真机复验：工具数 **40**、`CHARLES_TOOLS` **18**、真实调用仍通过。
- **实测的代价（配置取舍依据）**：工具定义体积（口径同 `chat_api.py:1468`）**44 个 = 24,010 字符**，其中 MCP 5 个 **8,592 字符（35%）**；只留 `tavily_search` → **18,722 字符（省 22%）**。故 `settings.yaml.example` 的推荐值改为 `tools: ["tavily_search"]`。
- **`CHARLES_TOOLS` 扩展的**真实效力（诚实记录）：`CHARLES_TOOLS` 等四个角色池**当前无任何运行时消费者**（`docs/2026-09-23-全量审查报告.md:246`、`62-AI工具集扩展SPEC.md:43`），`chat_api.py:1468` 是把 `get_all_infos()` 全量平铺给每次对话。因此 §2.7 的「MCP 工具只给数据官」**当前并未真正生效** —— 启用后 MCP 工具对**所有角色**可见。本 spec 仍按 §2.5 扩展该列表（Phase 8 的越权断言 `ROLE_TOOLS` 需要它），但**按角色裁剪工具是另一件事，需单独立项**。
- **L4 浏览器验证（2026-10-17 补做，`playwright-cli` headed）**：真实浏览器打开 `http://127.0.0.1:5173/` → AI 助手面板发消息 → 模型调用 MCP 工具 → 断言卡片。**结果**：卡片显示 **`✓ 联网搜索·tavily_search`**、后端 `[MCP]` **零失败**、浏览器 console **零 error**；截图 `docs/metrics/phase1_l4_browser_mcp_label.png`。**L4 抓到并修复 3 个真 bug（全部是 L1~L3 全绿、只有真机对话才暴露的）**：
  1. **参数类型被归一化改坏** → Tavily 校验拒绝**整次调用**（`MCPError: validation error ... exact_match`）。根因是 §2.3 原「`type` 缺失补 `"string"`」**无条件**补类型，砸坏了 `anyOf` 复合 schema。修复：仅当无任何类型关键字时才补；`_python_type` 支持 `anyOf`/`oneOf`。回归测试**逐字用真实 Tavily schema**（`TestCompositeSchema`）。
  2. **合成签名让参数全看起来必填** → 模型给用不上的 enum 参数传 `""`，服务端报 `Input should be 'day', 'week', 'month' or 'year' [input_value='']`。修复：非必填参数补 `default=None`（Agently 据此渲染 `Default: None`）+ 新增 `sanitize_arguments()` 兜底。测试 `TestOptionalParamsAndArgumentGuard`。
  3. **Agently 路径不下发 `label`** → 卡片恒显示英文原名 `mcp_tavily_tavily_search`。修复：`chat_api.py:895/902/928` 三处事件补 `"label": TOOL_LABELS.get(name, name)`。
  - **排查前提（也算一处工程缺陷）**：我原先把 `except Exception` 的 `str(e)` 直接落日志，而 anyio 的 `TaskGroup` 报错**真因在子异常里**（顶层只有 `unhandled errors in a TaskGroup (1 sub-exception)`）。改为 `exc_info=True` + `_describe_exception()` 展开 `ExceptionGroup` 后，bug 1/2 的真因立刻现形。**若不做这一步，这两个 bug 基本无法定位。**

## 6. 兼容性影响

- **公共 import / API 路径**：`client/tools/action_manager.py` **纯增** 2 个方法；`ActionManager.register` 的重名 `ValueError` 语义不变；`client/tools/__init__.py` 新增 `register_mcp_tools()`（既有 `manager` / 四个角色池符号不变）；`client/tools/search_tool.py` 新增 `mcp_chain_enabled` / `_emit_fallback` / `__DDGS_SEARCH__`，`__SEARCH_INSTANCE` 与 `web_search` 签名不变。
- **行为变化**：
  - 工具总数：默认仍 **39**；仅在 `mcp.enabled=true` 时变为 `39 + N`（有意变更，需同步 `tests/test_action_registration.py:30` 与前端 `client/ui/src/stores/chat.test.ts` 的 `ALL_TOOL_NAMES`）。
  - `web_search`「有结果」分支新增 `provider` 字段（**只增**）；「缺参数 / 无结果 / 异常」三分支文案逐字符不变。
  - `client/settings.yaml` 新增 `mcp` 段：缺省 = 关闭，既有部署文件的旧配置无需改动。
  - 新增依赖 `mcp` / `ddgs` 均为**惰性 import**，缺包只降级不报错。
- **弃用**：无。`client/app/chat_api.py` 源码不改（标签/超时表为运行期注入）。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-16 | 初稿：MCP 联网搜索接入（落地 35-spec §3.7 预留扩展点） | 简历能力补齐 · 方案 Phase 1 |
| 2026-10-17 | **落地并真机验证（planned → implemented）**：新增 `client/services/mcp_client.py` + `client/tools/mcp_tools.py`，改造 `action_manager.py`（纯增 2 方法）/ `tools/__init__.py` / `search_tool.py`；新增 148 条 pytest；回归 `13 failed / 2613 passed`（＝基线 13，零回归）；Tavily 真机 `POST https://mcp.tavily.com/mcp/` 200/202，动态发现 5 工具，真实 `call_tool` 成功，三级降级链与 `[search-fallback]` 事件实测可见。证据 `docs/metrics/phase1_mcp_live_20261017.txt` | 简历能力补齐 · 方案 Phase 1 |
| 2026-10-17 | **§2.4 勘误（实测）**：spec 原文按 `mcp` 1.x 写，实际装的 2.3.0 里 `streamablehttp_client` 不存在（真名 `streamable_http_client`）、该函数**不收 `headers`**、产出是 **2 元组**；且 SDK 模型字段名是 snake_case（camelCase 仅为别名）——只按 camelCase 取值会**单测全绿而真机参数表为空 / `isError` 被当成功**。已按实测更正并把「用真实 `mcp.types` 断言」固化成测试 | 实现期勘误（probe 驱动） |
| 2026-10-17 | **§2.5 位置更正**：`register_mcp_tools()` 的调用点必须在模块末尾（`CHARLES_TOOLS` 定义之后），原文说的「启动摘要之前」会在启用 MCP 时 `NameError` | 实现期勘误 |
| 2026-10-17 | **§2.6/§2.8 冲突取舍**：`provider` 字段仅在链路开启时附加（关闭态逐字段等价优先，硬规则 5）；`reason=disabled` 保留未用 | 实现期决策 |
| 2026-10-17 | **§2.7 效力说明**：`CHARLES_TOOLS` 当前零运行时消费，「MCP 只给数据官」并未真正生效；按角色裁剪工具需单独立项 | 实测发现（引用 2026-09-23 审查报告） |
| 2026-10-17 | **L4 浏览器验证补做，抓到并修复 3 个真 bug**（L1~L3 全绿、只有真机对话暴露）：① §2.3 的「`type` 缺失补 `"string"`」砸坏 `anyOf` 复合 schema → Tavily 拒绝整次调用；② 合成签名未标「可省」→ 模型给 enum 参数传 `""` 被拒；③ Agently 路径不下发 `label` → 卡片显示英文原名。同步新增 3 项验收标准、2 个测试类（`TestCompositeSchema` 用真实 Tavily schema / `TestOptionalParamsAndArgumentGuard`）；测试 148→**170** 条，回归 `13 failed / 2635 passed`（仍＝基线 13）。证据 `docs/2026-10-17-MCP联网搜索真机验证记录.md` §3 + `docs/metrics/phase1_l4_browser_mcp_label.png` | L4 验证（`playwright-cli`） |
| 2026-10-17 | **`mcp_client` 失败日志改为 `exc_info=True` + 展开 `ExceptionGroup`**：anyio TaskGroup 的真因在子异常里，只 log 顶层 `str(e)` 会丢掉全部诊断信息（本次正是靠这一改动才定位到上述 bug ①②） | 排查基建 |
| 2026-10-19 | **§2.6 契约修订：链路顺序调整 + 内建级硬超时 + 同质搜索去重**（用户实测反馈「搜索卡好几分钟、时间全花在重试上」）。① **会话复用**：`mcp_client` 由「每次调用独立开合」改为**复用会话**（`_get_session` / `_discard_session`，失败即丢弃并在下次调用重建，`CancelledError` 不重试），实测单次 `call_tool` **6.4s → 3.86s（首次）/ 1.12s（复用）**；② **顺序调整**：内建级 `backend="auto"` 底层是 ddgs 的 6 引擎串行（yahoo/brave/duckduckgo/google/startpage/mojeek），网络不通时逐引擎 TCP 超时（os error 10060，单引擎 ~21s）叠加——**实测累计 3 分 14 秒**，且与三级 ddgs **同源**、失败必然重复；故改为 **Tavily MCP → 内建 → ddgs**；③ **内建级硬超时** `AGENTLY_TIMEOUT = 10`；④ **同质搜索去重**（`DEDUP_TTL=60s`）。**实测结论（重要）**：①②③④ 全部落地后端到端仍从 124s 只降到 **62.5s**——真正决定等待时长的是**模型搜不到答案时不肯停**（一次对话连调十余次搜索直到撞满超时），而 session 复用降的是单次成本、去重只对「重复同一条 query」有效（实测模型是**换关键词**重试，故未命中）。剩余问题属模型行为层（prompt 约束），不在本 spec 范围。测试：`test_mcp_client.py` +3 条（会话复用/隔离/失效重建）、`test_mcp_registration.py` +4 条（去重四态） | 用户实测反馈 |
| 2026-10-21 | **stdio 传输补全 + 接入 stock-data-mcp**：① `mcp.servers[]` 新增 stdio 专属 `env` 字段（`${VAR}` 展开，变量缺失 → 跳过 server，http 分支不产生该键）；② `register_mcp_tool` 新增可选 `server` 参数并改走 `connect_server`，修复 stdio server 被无条件 `connect_http`、每次调用都报 `UnsupportedProtocol` 的缺陷（`connect_http` 只在无法反查到配置时保留为回退）；③ 接入 A股资金流 server（白名单 6 个：龙虎榜/北向/两融/涨停池/个股资金流/大宗交易），实测 **6 个工具均免 `TUSHARE_TOKEN` 可用**，工具总数 43 → 50；④ 实测 `ENABLE_EASTMONEY_PATCH=true` 会触发上游 URL 缺协议 bug，暂不启用；⑤ 已知数据质量问题：`stock_margin_trading` 返回 2018 年数据、`stock_north_flow` 的成交净买额恒为 0（2024-08 起不再披露）。测试：`test_mcp_client.py` +6 条（env 解析/展开/缺失跳过/透传到 SDK）、`test_mcp_registration.py` +1 条（stdio 传输），187 条 MCP 测试全绿 | 用户请求 |
