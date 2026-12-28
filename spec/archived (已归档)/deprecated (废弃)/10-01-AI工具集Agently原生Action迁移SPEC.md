# AI 工具集 Agently 原生 Action 迁移 SPEC

- **状态**：deprecated（2026-09-02 废弃：Agently 4.1.4.7 的 ActionRuntime 存在根本性缺陷，详见下方废弃说明）
- **领域（feature-domain）**：ai-agent / tools / runtime
- **更新于**：2026-09-02（废弃轨道 B，保留代码供后续 Agently 版本修复后参考）
- **负责人**：Claude Code
- **前置 SPEC**：`10-AI工具集SPEC.md`（当前 38 个工具）、`04-AI智能体系统SPEC.md`（Agent 架构）
- **基线版本**：Agently 4.1.4.7（已验证，存在缺陷）

---

## 废弃说明（2026-09-02）

轨道 B（ActionRuntime 自动循环）经完整调试验证，发现 Agently 4.1.4.7 存在以下无法从外部修复的根本性缺陷：

| 缺陷 | 表现 | 根因 |
|------|------|------|
| generator 提前退出 | tool_result 事件捕获不到，工具执行结果丢失 | Tunnel 订阅在工具执行完成前关闭 |
| 模型文本不桥接 | final_text_parts 永远为空，落到兜底语 | planning handler 内部消费 delta 文本，不输出到 stream |
| get_result() CancelledError | execution 的 body future 在 generator 退出后被 cancel | StageCallBridge 的 future 生命周期问题 |

**结论**：手动循环（轨道 A）是经过充分验证的可靠方案，体验与 ActionRuntime 无差异（都是自动 ReAct loop），无需为"用框架"而切换到有缺陷的实现。

**后续**：待 Agently 版本更新修复上述问题后，可重新启用轨道 B。代码已保留（`_generate_action_runtime`、`_action_runtime_stream`、`_fallback_text_generation`），标记为 DEPRECATED。

---

## 1. 背景 / 目标

### 1.1 当前问题

当前 AI 工具集（38 个 Action）使用**手动管理模式**，绕过了 Agently 框架的 ActionRuntime：

| 层 | 当前实现 | 问题 |
|---|---------|------|
| **注册** | 手写 `TOOLS` dict 列表 + `agent.register_action(**act)` | 元数据与执行器割裂，无标签/安全策略 |
| **Schema** | 手写 JSON Schema（`kwargs` dict） | 与 Python 类型注解脱节，维护成本高 |
| **工具循环** | `chat_api.py` 手动 httpx 调 LLM + 手动匹配执行（~130 行） | 绕过 ActionRuntime，无并发/重试/产物管理 |
| **能力扩展** | 仅支持本地 Function | 无法接入 MCP 工具、沙盒执行 |

### 1.2 迁移目标

将工具管理迁移到 **Agently 原生 Action 体系**，实现：

1. **统一注册**：`agent.action_func(fn)` / `agent.use_actions([...], always=True)`，自动提取 name/desc/schema
2. **自动工具循环**：`set_action_loop(enabled=True)` 启用 ActionRuntime 自动 planning → execute → result
3. **标签分组**：`use_actions(tags=[...])` 动态装载工具，支持不同 Agent 职责
4. **安全策略**：`register_action` 的 `approval_required` / `side_effect_level` / `sandbox_required`
5. **MCP 就绪**：ActionRuntime 与 `agent.use_mcp()` 同层注册，后续直接接入
6. **沙盒就绪**：`agent.use_python()` / `agent.use_shell()` 与 Action 同层管理

### 1.3 迁移原则

- **渐进式迁移**：2 个阶段，每阶段可独立验证
- **功能不变**：迁移后 LLM 可用的工具集和行为完全一致
- **双轨兼容**：`ALL_ACTIONS`（旧 dict 格式）与 `ACTIONS`（新函数列表格式）同时导出
- **可回滚**：每阶段保留手动工具循环作为 fallback

### 1.4 v1 修订说明（重要）

v1 中以下 API 假设经实测**不成立**，v2 已修正：

| v1 假设 | 实测结果 | v2 修正 |
|--------|---------|--------|
| `agent.use_actions(market_tools)` 传模块 | ❌ `TypeError: <module> is not a callable object` | 传函数列表 `agent.use_actions([fn1, fn2, ...])` |
| `@agent.action_func` 装饰器在工具模块内 | ❌ 装饰器是 agent 实例方法，工具模块导入时 agent 未创建 | 工具模块导出函数列表，由 `agent.py` 统一注册 |
| `action_func` 生成标准 JSON Schema | ❌ 生成 `{param: (type, annotations)}` 元组格式 | 双轨模式：手动循环继续用 `ALL_ACTIONS` 标准 schema；ActionRuntime 自己消费自有格式 |
| `agent.request().messages(...)` | ❌ `ModelRequest` 无 `messages()` 方法 | 用 `agent.request.input(...)` 或 `agent.create_execution()` + `set_chat_history()` |
| Phase 1 保留手动循环 + Phase 2 再切换 | ❌ 装饰器 schema 与 OpenAI tools 参数不兼容，手动循环会断裂 | 注册层与执行层**必须同时切换**（原子迁移），见 §3 |

---

## 2. 契约（对外行为）

### 2.1 注册规则（已实测）

**Agent 实例 API**（`agently.base.Agent`，组合 `ActionExtension`）：

| 方法 | 签名要点 | 说明 |
|------|---------|------|
| `agent.action_func(fn)` | 单个函数 | 从函数签名+docstring 提取元数据，注册到 agent action 注册表 |
| `agent.use_actions([...], always=True)` | 函数列表/tags | **必须 `always=True`** 才注册到 Agent；否则只对本次 execution 生效 |
| `agent.register_action(...)` | 手动完整注册 | 支持 `approval_required`/`side_effect_level`/`sandbox_required`/`tags` |
| `agent.set_action_loop(enabled=True)` | agent 级开关 | 等价设置 `action.loop.enabled` + `tool.loop.enabled` |

**禁止**：`agent.use_actions(模块对象)` —— 模块既非 callable 也无 `register_actions()`，实测抛 `TypeError`。

### 2.2 工具定义（新格式）

```python
# client/tools/market_tools.py
"""行情数据 Action 工具集（函数列表模式，由 agent.py 统一注册）"""
from typing import Annotated

def get_market_quote(
    code: Annotated[str, "股票代码，如 600519.SH"],
) -> dict:
    """获取单只股票的实时行情快照（最新价/涨跌幅/成交量/五档盘口等）"""
    code = code.strip()
    ...

# ── 新增：函数列表导出（不再导出 TOOLS dict）──
ACTIONS = [
    get_market_quote,
    get_kline_data,
    ...,
]
```

**说明**：
- 每个工具模块导出 `ACTIONS: list[Callable]`（取代 `TOOLS: list[dict]`）
- 函数保持**同步签名**（`def fn(...)`），内部可自行处理线程/异步
- 参数描述用 `Annotated[str, "描述"]`，函数描述用 docstring
- 不需要手写 schema——`action_func` 自动提取（格式为 Agently 自有元组格式，ActionRuntime 自带规划器消费）

### 2.3 注册层（agent.py）

```python
# client/app/agent.py
def _register_actions(agent) -> int:
    """注册所有工具到 Agent（ActionExtension 原生方式，已实测）"""
    from client.tools import market_tools, trade_tools, strategy_tools
    from client.tools import search_tool, stock_file_tools

    funcs = [
        *market_tools.ACTIONS,
        *trade_tools.ACTIONS,
        *strategy_tools.ACTIONS,
        *search_tool.ACTIONS,
        *stock_file_tools.ACTIONS,
    ]
    # 逐个注册（也可以 agent.use_actions(funcs, always=True)）
    for fn in funcs:
        agent.action_func(fn)
    # 交易类工具打标签 + 安全策略（Phase 2 启用）
    # agent.register_action(**{...approval_required=True})
    return len(funcs)
```

### 2.4 执行层：双轨模式（关键设计）

**轨道 A（过渡，现状保留）**：`chat_api.py` 手动工具循环。
- 继续使用 `ALL_ACTIONS`（旧 dict 格式，标准 JSON Schema），发给 OpenAI tools 参数
- 逻辑一行不改，作为回归基线

**轨道 B（目标，ActionRuntime 自动循环）**：
```python
# chat_api.py 目标形态（伪代码，实现时以实测事件结构为准）
execution = agent.create_execution()
execution.use_actions(funcs)          # 本次执行装载工具（或 agent 级已经 always=True 注册）
execution.set_chat_history(messages)  # 多轮历史（Agent 级 API，已实测存在）
execution.set_action_loop(enabled=True)  # 或 agent 级全局开启

for event in execution.get_generator(type="all"):  # tuple[str, AgentExecutionStreamData]
    # AgentExecutionStreamData 字段：path / value / action_id / route / stage_id（已实测类型定义）
    # 桥接映射见 §2.5
    ...
```

**切换条件**：轨道 B 的 SSE 桥接 + 交易计划确认卡 + 超时保护全部通过验收后，轨道 A 移除。

### 2.5 SSE 事件桥接映射（已实测，2026-08-26 probe 验证）

`get_generator(type="all")` 产出 `(str, AgentExecutionStreamData)` 元组（已实测）。

`AgentExecutionStreamData` 字段：`path` / `value` / `is_complete` / `source` / `route` / `stage_id` / `action_id` / `graph_id` / `meta` / `event_type`。

**实测事件 path 清单**（按出现顺序）：

| path 模式 | source | 含义 | 桥接动作 |
|-----------|--------|------|---------|
| `route.selected` | agent_execution | 路由选择 + 完整 action 列表（含 kwargs schema） | 忽略 |
| `runtime.progress.agent_execution.started` | agent_execution | 执行开始 | 忽略 |
| `runtime.progress.route_selection.{started,completed}` | agent_execution | 路由选择 | 忽略 |
| `runtime.progress.route.selected.completed` | agent_execution | 路由确定 | 忽略 |
| `context.package` | task_context | 上下文打包 | 忽略 |
| `runtime.progress.action_observation.loop_started` | agent_execution | 工具循环开始 | 忽略 |
| `runtime.progress.action_planning.started` | agent_execution | LLM 规划开始 | 忽略 |
| `runtime.progress.action_planning.completed` | agent_execution | 规划完成 | 忽略 |
| `runtime.progress.action_observation.plan_ready` | agent_execution | 计划就绪 | 忽略 |
| `runtime.progress.action_observation.action_started` | agent_execution | 开始执行 action | 忽略 |
| `runtime.progress.action_execution.started` | agent_execution | 执行阶段开始 | 忽略 |
| `runtime.progress.actions.<action_id>.started` | agent_execution | 单 action 执行开始 | → **`tool`** 事件（name=action_id） |
| `runtime.progress.actions.<action_id>.success` | agent_execution | 单 action 成功 | 忽略（结果在下一步） |
| `runtime.progress.action_execution.completed` | agent_execution | 执行阶段完成 | 忽略 |
| `runtime.progress.action_observation.action_completed` | agent_execution | 单 action 完成 | 忽略 |
| `runtime.progress.action_loop_close.{started,completed}` | agent_execution | 循环收尾 | 忽略 |
| `runtime.progress.action_observation.loop_completed` | agent_execution | 循环结束 | 忽略 |
| **`actions.<action_id>`** | **action** | **action 结果**（action_call_id/action_id/status/success/data） | → **`tool_result`** 事件 |
| `runtime.progress.actions.<action_id>.completed` | agent_execution | 结果归档完成 | 忽略 |
| `$status` | model_request | 模型请求终态（status=success/failed + reason） | 失败时 → `error` |
| `error` | agent_execution | 执行失败（type/message） | → **`error`** + **`done(reason=error)`** |
| `model.delta`（推测，模型可用时） | model_request | 流式文本增量 | → **`chunk`** 事件（需模型可用时补测） |

**action 结果事件 payload（已实测）**：
```json
{
  "action_call_id": "act_call_xxx",
  "action_id": "get_demo_weather",
  "status": "success",
  "success": true,
  "source": "action",
  "data": {"data": {...}},   // 工具函数的原始返回
  "artifact_refs": []
}
```

**桥接实现要点**：
1. `tool` 事件：`path.startswith("runtime.progress.actions.")` 且 `path.endswith(".started")` → 发 `tool`，name 提取自 path 中间段
2. `tool_result` 事件：`source=="action"` 且 `path.startswith("actions.")` → 发 `tool_result`，summary 用 `data` 截断；`generate_trade_plan` 时从 `data` 提取 plan_preview（`_extract_plan_preview(json.dumps(data))` 复用现有逻辑）
3. `chunk` 事件：模型文本增量需补测 `model.delta` / `text` path（代理可用时）
4. 循环最大轮数：`set_action_loop(max_rounds=10)` 对应原手动循环 10 轮上限
5. 工具超时：`action.loop.timeout` 或 register_action 级 timeout（重工具 90-120s，需配置对齐）

> 注意：探查时 LLM 代理返回 502（上游 DeepSeek 连接故障），规划阶段用自定义 planning handler 绕过；`model.delta` 文本事件待代理恢复后补测。

### 2.6 不变量 / 边界

| 不变量 | 说明 |
|--------|------|
| **工具集不变** | 迁移后 LLM 可用的 38 个工具名称和参数完全一致 |
| **SSE 协议不变** | 前端 `chat.ts` 的事件解析逻辑不变（chunk/tool/tool_result/done） |
| **会话格式不变** | 消息存储结构兼容，tool_calls 历史可正确回放 |
| **超时保护不变** | 每个工具仍有独立超时控制（重工具 90-120s）；轨道 B 下用 `action.loop.timeout` 或 `register_action(timeout)` 对齐 |
| **交易计划确认卡不变** | `generate_trade_plan` 的 `plan_preview` 确定性下发逻辑不变 |

### 2.7 已知可疑行为

| 行为 | 状态 | 处理 |
|------|------|------|
| `search_tool.py` 使用 `asyncio.run()` 在同步函数中调用异步 Search | 有意（兼容同步注册） | 保持同步签名；如改异步需手动循环同步执行路径同步改造 |
| `chat_api.py` 的 `set_action_loop(enabled=False)` | 有意（避免数据源未连接时级联失败） | 轨道 B 改为 `enabled=True`，需验证数据源断连时行为 |
| 工具结果消息不注入历史上下文 | 有意（避免 tool_call 引用错配） | 轨道 B 用 `set_chat_history` 前过滤 |

---

## 3. 迁移阶段（v2 重新划分）

> v1 的三阶段（注册层→执行层→策略层）存在注册/执行绑定矛盾。
> v2 改为：**Phase 1 双轨并行**（新注册层 + 旧执行层并存），**Phase 2 原子切换**（执行层切 ActionRuntime + 安全策略）。

### Phase 1：双轨并行（低风险，注册层先行）

**目标**：工具模块改为函数列表导出 + `agent.action_func` 注册，同时保留 `ALL_ACTIONS` 兼容 dict 供手动循环使用。**不动 chat_api.py**。

**改动范围**：

| 文件 | 改动 |
|------|------|
| `client/tools/market_tools.py` | 函数签名改为 `Annotated` 注解 + 导出 `ACTIONS`；**保留 TOOLS dict**（双轨） |
| `client/tools/trade_tools.py` | 同上（7 个函数） |
| `client/tools/strategy_tools.py` | 同上（7 个函数） |
| `client/tools/search_tool.py` | 同上（1 个函数） |
| `client/tools/stock_file_tools.py` | 同上（3 个函数） |
| `client/tools/__init__.py` | 新增 `register_to_agent(agent)`；继续导出 `ALL_ACTIONS` |
| `client/app/agent.py` | 注册方式改为 `register_to_agent(agent)`（params 校验逻辑保留在函数内） |

**已验证要点**：
- `register_action(**act)` 继续可用（Agent composited ActionExtension，实测 `hasattr(agent,'register_action')==True`）
- 函数内部参数校验（`kwargs.get` → 具名参数）同步改造，测试覆盖

**验证方式**：
- `agent.action.get_action_info()` 返回 38 个工具（轨道 B 注册成功）
- `ALL_ACTIONS` 仍为 38 项标准 JSON Schema（轨道 A 回归）
- 现有测试全绿
- 对话功能手动循环完全不受影响

### Phase 2：原子切换（中风险，注册层 + 执行层同步切）

**目标**：`chat_api.py` 工具循环切到 ActionRuntime，启用 `set_action_loop(enabled=True)`，统一安全策略。**必须与 Phase 1 注册层联动**（装饰器 schema 与 OpenAI tools 参数不兼容，不能"只用一半"）。

**改动范围**：

| 文件 | 改动 |
|------|------|
| `client/app/chat_api.py` | 手动循环 → `agent.create_execution()` + `set_chat_history()` + `get_generator()` |
| `client/app/chat_api.py` | SSE 桥接层（`AgentExecutionStreamData` → 前端事件，见 §2.5） |
| `client/app/chat_api.py` | 交易计划确认卡：从 ActionRuntime 结果中解析 `plan_preview` |
| `client/app/agent.py` | `set_action_loop(enabled=True)`，数据源断连降级策略 |
| `client/tools/*.py` | 移除 `TOOLS` dict（双轨结束），`__init__.py` 移除 `ALL_ACTIONS` |
| `client/tools/trade_tools.py` | `register_action` 加 `approval_required=True`（下单/撤单） |

**验证方式**（全部通过才可移除轨道 A）：
- 对话 + 多轮工具调用正常（含 scan_strategy 2-3 轮复杂查询）
- SSE 四事件（chunk/tool/tool_result/done）正常
- 交易计划确认卡弹出
- 工具超时保护（90-120s 重工具）对齐
- LLM 502 退避重试正常
- 会话历史回放正常（含 tool_calls）
- 数据源断连时工具级联失败不再发生（原 set_action_loop(False) 的动机问题已验证解决）

---

## 4. 文件变更清单

### 新增文件

| 文件 | 说明 |
|------|------|
| `tests/test_action_registration.py` | 双轨注册验证（38 工具计数 + schema 完整性 + name 唯一性） |
| `tests/test_sse_bridge.py` | `AgentExecutionStreamData` → 前端事件映射测试（Phase 2） |

### 修改文件

| 文件 | 改动类型 | 改动量 |
|------|---------|--------|
| `client/tools/market_tools.py` | 重构 | 中（22 个函数签名改造 + 新增 ACTIONS） |
| `client/tools/trade_tools.py` | 重构 | 中（7 个函数签名改造 + 新增 ACTIONS） |
| `client/tools/strategy_tools.py` | 重构 | 中（7 个函数签名改造 + 新增 ACTIONS） |
| `client/tools/search_tool.py` | 重构 | 小（1 个函数签名改造 + 新增 ACTIONS） |
| `client/tools/stock_file_tools.py` | 重构 | 小（3 个函数签名改造 + 新增 ACTIONS） |
| `client/tools/__init__.py` | 重构 | 小（新增 `register_to_agent`，保留 `ALL_ACTIONS`） |
| `client/app/agent.py` | 改动 | 小（注册方式变更） |
| `client/app/chat_api.py` | 重构 | 大（Phase 2 执行循环重写） |

---

## 5. 验收标准

### Phase 1 验收

- [ ] `agent.action.get_action_info()` 返回 38 个工具（轨道 B）
- [ ] `ALL_ACTIONS` 仍为 38 项标准 JSON Schema（轨道 A）
- [ ] 每个工具在两种轨道下 name 完全一致（无冲突）
- [ ] `tests/test_action_registration.py` 全绿
- [ ] 现有测试全绿
- [ ] 对话功能手动循环完全不受影响（回归）

### Phase 2 验收

- [ ] 对话 + 多轮工具调用正常（含 scan_strategy 批量扫描）
- [ ] SSE 四事件（chunk/tool/tool_result/done）正常
- [ ] 工具面板正确展示调用过程
- [ ] 交易计划确认卡正常弹出
- [ ] 工具超时保护正常（重工具 90-120s）
- [ ] LLM 502 退避重试正常
- [ ] 会话历史回放正常（含 tool_calls）
- [ ] 数据源断连时无工具级联失败
- [ ] `place_order`/`cancel_order` 的 `approval_required=True` 生效
- [ ] `tests/test_sse_bridge.py` 全绿
- [ ] 前端 TypeScript 类型检查 + 现有前端测试全绿

---

## 6. 风险与前置依赖

### 前置依赖

- Agently 4.1.4.7（已安装，本文档所有 API 基于此版本实测）
- 现有 38 个工具的业务实现不变（仅签名与导出形态变化）

### 风险等级：中

| 风险 | 概率 | 影响 | 缓解措施 |
|------|------|------|---------|
| ActionRuntime 事件结构与 §2.5 映射不符 | 中 | 高 | 实现任务 #1 先探查实测事件；映射表以后端测试锁定 |
| `action_func` 元组 schema 有歧义导致 LLM 传参错误 | 中 | 高 | `Annotated` 描述写全（含单位/示例）；集成测试覆盖典型工具 |
| 数据源断连时 ActionRuntime 级联（原 set_action_loop(False) 动机） | 中 | 高 | Phase 2 专项验证：断连→单工具失败→LLM 收敛路径 |
| 函数签名改造引入参数解析回归 | 低 | 中 | 每个工具保留边界校验（如 1~500 限制）；既有参数用例测试 |
| `set_chat_history` 注入工具结果消息导致引用错配 | 低 | 中 | 与现状一致：过滤工具结果消息，只回放 user/assistant 文本 |

### 缓解措施

1. **实现任务 #1 前置**：Phase 1 完成后先写探查脚本（create_execution 假工具验证事件结构），确认 §2.5 映射再动 chat_api
2. **原子切换**：轨道 B 验收全过才删除轨道 A 代码；期间 git 分支隔离
3. **双轨测试**：`test_action_registration.py` 同时断言轨道 A/B 的 38 工具一致性
4. **监控日志**：ActionRuntime 执行日志与手动循环日志格式对齐，便于对比

---

## 7. 实现锚点（implemented 时填）

- 实现：
  - `client/tools/*.py` — `ACTIONS` 函数列表 + `Annotated` 签名
  - `client/tools/__init__.py::register_to_agent()` — 统一注册入口
  - `client/app/agent.py::get_agent()` — Agent 构造 + `_register_actions`
  - `client/app/chat_api.py::chat_stream()` — Phase 2 执行循环（ActionRuntime）
- 测试：`tests/test_action_registration.py`、`tests/test_sse_bridge.py`
- 文档：`spec/implemented (已实现)/10-01-AI工具集Agently原生Action迁移SPEC.md`

---

## 8. 兼容性影响

- **公共 import / API 路径**：
  - `client.tools.ALL_ACTIONS` Phase 1 保留（轨道 A 消费），Phase 2 移除
  - 新增 `client.tools.ACTIONS`（各模块）与 `client.tools.register_to_agent(agent)`
  - `agent.register_action()` 调用方式不变（Agent 层 API，已实测可用）
- **弃用**：
  - `TOOLS` dict 列表（各工具模块）→ Phase 2 移除，双轨期保留
  - `chat_api.py` 手动工具循环 → Phase 2 移除轨道 A
- **前端**：SSE 事件协议不变，无前端改动

---

## 9. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-12 | v1 初稿 | — |
| 2026-08-13 | v2 修订：实测修正 4 处 API 错误（use_actions 传模块崩溃/action_func 非标准 schema/无 messages()/装饰器作用域）；阶段重划为双轨并行 + 原子切换；新增 SSE 桥接映射与实现任务 #1 | — |
| 2026-08-13 | **Phase 1 完成**：5 工具模块签名改造（Annotated + ACTIONS 导出）、`register_to_agent`、agent.py 接入；`tests/test_action_registration.py` 13 用例；1097 通过（4 个预先存在失败：DB 表缺失/策略数量过期） | — |
| 2026-08-26 | **Phase 2 实现任务 #1 完成**：probe 探测 `AgentExecutionStreamData` 全事件 path（绕模型 planning handler）；更新 §2.5 实测映射表 | — |
| 2026-08-26 | **Phase 2 轨道 B 实现**：chat_api 新增 `_generate_action_runtime`/`_action_runtime_stream`（SSE 桥接 tool/tool_result/chunk/error/done + plan_preview），`CHAT_EXECUTION_TRACK` 环境变量开关（默认 manual）；e2e 探针验证（开关恢复/事件流/持久化）；`tests/test_sse_bridge.py` 5 用例 | — |