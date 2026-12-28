# AI Agent 系统实现计划 SPEC

- **状态**：implemented (Phase 1 + Phase 2)
- **领域**：ai-agent
- **更新于**：2026-08-05（spec 整理：迁入 implemented）
- **负责人**：QTrader

## 1. 背景 / 目标

本 spec 定义 AI Agent 系统 **Phase 1** 的具体实现计划。当前项目已完成底层基础设施（策略系统、交易执行、行情数据、风控持久化），Agent 层（Spec 04）仍为空白。目标是分 3 个 Phase 将 Agent 系统从无到有落地：

| Phase | 内容 | 产出 |
|-------|------|------|
| **Phase 1 — Agent 内核** | 工具集 + Skills + 会话管理 + Agent 构造器 | Agent 可启动、可对话 |
| **Phase 2 — 对话 API** | SSE 聊天端点 + 前端聊天页 + 消息流式响应 | 用户可在前端与 AI 对话 |
| **Phase 3 — 工作流** | 归档判官 + 盘后复盘 + 定时触发 | AI 自主沉淀知识和复盘 |

本文档为 **Phase 1** 的详细执行计划。

---

## 2. 架构总览

```
┌─────────────────────────────────────────────────────────────┐
│                  前端 (Vue 3) — Phase 2                       │
└────────────────────┬────────────────────────────────────────┘
                     │ SSE /api/agent/chat-stream
┌────────────────────▼────────────────────────────────────────┐
│              Flask Blueprint (chat_api.py) — Phase 2          │
└────────────────────┬────────────────────────────────────────┘
                     │
┌────────────────────▼────────────────────────────────────────┐
│              Agently Agent构造器 (agent.py)                   │
│  ┌───────────────┬───────────────┬──────────────────────┐   │
│  │ Skills 注入    │ Action 注册    │ Workspace 会话管理    │   │
│  │ (4个角色)      │ (13个工具)     │ (session_service)    │   │
│  └───────────────┴───────────────┴──────────────────────┘   │
└──────────────────────────────────────────────────────────────┘
```

---

## 3. Phase 1 实现进度总表

### 3.1 按步骤统计

| 步骤 | 文件数 | 函数/类数 | 完成度 |
|------|--------|-----------|--------|
| Step 1 — 工具集 | 6 文件 / 13 Action | 14 个函数 | ✅ 100% |
| Step 2 — Skills | 4 文件 | 4 个角色 SKILL | ✅ 100% |
| Step 3 — 会话管理 | 1 文件 | 1 类 + 9 方法 | ✅ 100% |
| Step 4 — Agent 构造器 | 1 文件 | 1 类 + 6 函数 | ✅ 100% |
| **Phase 1 总计** | **12 文件** | — | **✅ 100%** |

### 3.2 逐文件粒度进度

#### Step 1 — 工具集（13 个 Action）

| 文件 | Action / 函数 | 行数 | 输入参数 | 返回值 | 状态 | 备注 |
|------|--------------|------|----------|--------|------|------|
| **`market_tools.py`** | | | | | ✅ | |
| | `get_market_quote(code)` | 18 | `code: str` | `{last_price, change_pct, ...}` | ✅ | 调用 MarketService.get_realtime_quote |
| | `get_kline_data(code, period, count)` | 20 | `code: str, period: str, count: int` | `{dates, close, open, ...}` | ✅ | 支持 1d/W/M/Q/Y 周期 |
| **`stock_file_tools.py`** | | | | | ✅ | |
| | `list_stock_files(code)` | 21 | `code: str`（可选，不传则列所有个股） | `[{stock_code, files, total}]` | ✅ | 扫描 ~/.qtrader/projects/stocks/ |
| | `read_stock_file(code, filename)` | 15 | `code: str, filename: str` | `{content, file_path}` | ✅ | 读取个股骨架文件 |
| | `write_stock_file(code, filename, content)` | 19 | `code: str, filename: str, content: str` | `{success, file_path, size}` | ✅ | 自动创建缺失目录 |
| **`trade_tools.py`** | | | | | ✅ | |
| | `get_account_asset(none)` | 14 | 无 | `{total_asset, cash, market_value, ...}` | ✅ | 调用 TradeService.get_account_info |
| | `get_positions(none)` | 12 | 无 | `[{stock_code, stock_name, volume, ...}]` | ✅ | 调用 TradeService.get_positions |
| | `get_portfolio_summary(none)` | 18 | 无 | `{total_asset, position_ratio, holdings, ...}` | ✅ | 含持仓明细和盈亏统计 |
| | `place_order(stock_code, side, qty, price)` | 25 | `stock_code: str, side: buy/sell, qty: int, price: float` | `{order_id, stock_code, side, qty}` | ✅ | 限价/市价单，调用 TradeService.place_order |
| | `cancel_order(order_id)` | 10 | `order_id: str` | `{success: bool}` | ✅ | 调用 TradeService.cancel_order |
| **`search_tool.py`** | | | | | ✅ | |
| | `web_search(query, count)` | 27 | `query: str, count: int(默认5)` | `[{title, url, snippet}]` | ✅ | 使用 DuckDuckGo (httpx) |
| **`strategy_tools.py`** | | | | | ✅ | |
| | `get_strategy_list(none)` | 18 | 无 | `{data: [{key, name, description, ...}], total}` | ✅ | 调用 StrategyLoader.list_strategies |
| | `get_strategy_detail(key)` | 17 | `key: str` | `{data: {key, name, params, ...}}` | ✅ | 通过 StrategyLoader.get_meta |
| **`__init__.py`** | `_collect()` / `ALL_ACTIONS` | 49 | — | `list[dict]` | ✅ | 聚合 13 个 Action 并导出 |

#### Step 2 — Skills（4 个 AI 角色）

| 文件 | 角色名 | 职责 | 能力数 | 约束数 | 状态 | 备注 |
|------|--------|------|--------|--------|------|------|
| `charles-data/SKILL.md` | Charles — 数据官 | 行情/基本面/宏观数据 | 5 | 3 | ✅ | 标注了关联 Action（get_market_quote, get_kline_data, web_search） |
| `zoe-analysis/SKILL.md` | Zoe — 策略师 | 策略分析/回测/信号 | 4 | 3 | ✅ | 标注了关联 Action（get_strategy_list, get_kline_data） |
| `ethan-plans/SKILL.md` | Ethan — 交易策略师 | 交易计划/仓位管理 | 4 | 4 | ✅ | 标注了关联 Action（place_order, cancel_order, 文件工具） |
| `kris-risk/SKILL.md` | Kris — 风控官 | 风险评估/仓位约束 | 4 | 4 | ✅ | 标注了关联 Action（get_account_asset, get_positions） |

#### Step 3 — 会话管理

| 方法 | 签名 | 职责 | 状态 | 备注 |
|------|------|------|------|------|
| `__init__(user_id, mode)` | 构造函数 | 初始化会话存储路径 | ✅ | 路径: ~/.qtrader/users/{user_id}/{mode}/agents/sessions/ |
| `create_session(first_message)` | → `SessionSummary` | 创建新会话，自动生成标题 | ✅ | 12 位 hex ID，首条消息截取标题 |
| `get_session(session_id)` | → `SessionSummary \| None` | 获取会话摘要 | ✅ | 含消息数统计 |
| `list_sessions(limit)` | → `list[SessionSummary]` | 列出最近会话（降序） | ✅ | 按 updated_at 排序 |
| `delete_session(session_id)` | → `bool` | 删除会话 JSONL 文件 | ✅ | |
| `update_title(session_id, title)` | → `bool` | 更新会话标题 | ✅ | 限 30 字符 |
| `append_message(session_id, role, content, tool_calls)` | → `bool` | 追加消息到文件尾部 | ✅ | 自动更新 updated_at |
| `get_messages(session_id)` | → `list[Message]` | 读取全部消息（跳过 metadata） | ✅ | |
| `clear_messages(session_id)` | → `bool` | 清空消息，保留会话 | ✅ | 重写 metadata |

#### Step 4 — Agent 构造器

| 函数 | 职责 | 状态 | 备注 |
|------|------|------|------|
| `_load_skills()` | 扫描 prompts/skills/ 加载 SKILL.md | ✅ | 自动发现子目录 |
| `_build_system_prompt()` | 构建系统提示词（4 角色分工） | ✅ | 含行为准则和工具规范 |
| `_build_context_block()` | 构建运行时上下文（账户/持仓/风控） | ✅ | 失败时返回空字符串 |
| `get_agent()` | 创建/获取 Agent 单例（Skills + Action 注册） | ✅ | 线程安全，幂等 |
| `get_context_for_session()` | 获取会话上下文文本 | ✅ | 供 chat_api.py 调用 |
| `is_agent_ready()` | 检查 Agent 是否就绪 | ✅ | 返回 bool |
| `print_agent_summary()` | 打印启动摘要 | ✅ | Skills 目录 + Action 清单 |

### 3.3 配套修改（其他模块）

| 文件 | 修改内容 | 行数 | 状态 | 备注 |
|------|---------|------|------|------|
| `client/services/trade_service.py` | 新增 `place_order()` / `cancel_order()` 方法 | +32 | ✅ | 调用 XtQuantTrader.order_stock / cancel_order |
| `client/prompts/skills/.gitkeep` | 删除 | -1 | ✅ | 不再需要 |
| `spec/planned/04-AI智能体系统SPEC.md` | 更新状态标记 | — | ⬜ | 待本 spec 移入 implemented 时同步 |

### 3.4 验证结果

| 检查项 | 结果 | 证据 |
|--------|------|------|
| 13 个 Action 全部可注册 | ✅ | `len(ALL_ACTIONS)` = 13 |
| SessionService CRUD | ✅ | 创建/读写/列表/删除 全部通过 |
| 模块导入（agent.py） | ✅ | 导入无报错 |
| 既有测试（local_db） | ✅ | 6 passed, 0 failed |

### 3.5 Phase 2 完成状态

| Step | 内容 | 文件 | 完成度 |
|------|------|------|--------|
| Step 5 | SSE 流式聊天 API 端点 | `client/app/chat_api.py` | ✅ 6 个路由 + 工具循环 + 消息持久化 |
| Step 6 | 前端聊天组件 | `client/templates/layout.html` | ✅ SSE 流式/工具面板/会话列表/多轮对话 |
| Step 7 | Agent 状态 API | `client/app/server.py` | ✅ |
| Step 8 | Flask 注册 chat_bp | `client/app/server.py` | ✅ |

### 3.6 Phase 2 修复的 Bug

| Bug | 严重性 | 修复内容 |
|-----|--------|---------|
| 工具面板在结论后消失 | 功能缺陷 | finishStreaming 只移除光标，不替换 outerHTML |
| 工具展开后滚动跳转 | 体验 | toggleTools 移除 scrollTop，改用 classList |
| 第二轮回答写进第一轮气泡 | 功能缺陷 | finishStreaming 移除旧 id |
| 工具调用不保存到会话历史 | 数据丢失 | msg_start_idx 批量保存所有新消息 |
| _read_meta 无锁 | 线程安全 | 加 with self._lock |
| 工具执行无超时 | 健壮性 | ThreadPoolExecutor 15s timeout |
| 标题截断逻辑不一致 | 体验 | 统一用 stripped 判断 |

## 4. Phase 1 实现步骤

### Step 1 — 完善 Agent 工具集 (client/tools/)

将当前只有 2 个桩工具的 `tools/` 扩展为完整的 13 个 Agently Action。

#### 工具清单

| # | Action 名 | 功能 | 实现方式 | 状态 |
|---|-----------|------|----------|------|
| 1 | `get_server_info` | 获取服务器基本信息 | ✅ 已有 | ✅ 未改 |
| 2 | `ping` | 连通性测试 | ✅ 已有 | ✅ 未改 |
| 3 | `get_market_quote` | 获取实时行情 | 调用 market_service | ✅ 已实现 |
| 4 | `get_kline_data` | 获取 K 线数据 | 调用 market_service | ✅ 已实现 |
| 5 | `list_stock_files` | 列出个股文件 | 读取个股目录 | ✅ 已实现 |
| 6 | `read_stock_file` | 读取个股文件 | 读取个股文件 | ✅ 已实现 |
| 7 | `write_stock_file` | 写入个股文件 | 写入个股文件 | ✅ 已实现 |
| 8 | `get_account_asset` | 查询账户资产 | 调用 trade_service | ✅ 已实现 |
| 9 | `get_positions` | 查询持仓 | 调用 trade_service | ✅ 已实现 |
| 10 | `place_order` | AI 下单 | 调用 trade_service | ✅ 已实现 |
| 11 | `cancel_order` | AI 撤单 | 调用 trade_service | ✅ 已实现 |
| 12 | `web_search` | 联网搜索 | 外部 HTTP 请求 | ✅ 已实现 |
| 13 | `get_strategy_list` | 策略列表 | 调用 strategy_loader | ✅ 已实现 |

#### 文件结构

```
client/tools/
├── __init__.py          ← 聚合 ALL_ACTIONS，注册入口
├── market_tools.py      ← 行情类工具 (3,4)
├── stock_file_tools.py  ← 个股文件类工具 (5,6,7)
├── trade_tools.py       ← 交易类工具 (8,9,10,11)
├── search_tool.py       ← 搜索工具 (12)
└── strategy_tools.py    ← 策略类工具 (13)
```

#### Action 注册协议

每个工具模块导出一个 `TOOLS` 列表，每项为：

```python
{
    "name": str,          # Action 名称
    "desc": str,          # 功能描述（LLM 理解用）
    "kwargs": {           # JSON Schema 参数定义
        "type": "object",
        "properties": { ... }
    },
    "func": callable,     # 实现函数（接收 dict 返回 dict）
}
```

---

### Step 2 — AI 角色 Skills (client/prompts/skills/)

创建 4 个角色的 SKILL.md 文件，通过 Agently Skills 机制注入 Agent。

#### Skills 文件清单

```
client/prompts/skills/
├── charles-data/SKILL.md     ← 数据官 Charles — 行情/基本面/宏观数据
├── zoe-analysis/SKILL.md     ← 策略师 Zoe — 策略分析/回测/信号
├── ethan-plans/SKILL.md      ← 交易策略师 Ethan — 交易计划/仓位管理
└── kris-risk/SKILL.md        ← 风控官 Kris — 风险评估/仓位约束
```

#### Skills 内容约定

每个 SKILL.md 遵循 Agently Skill 格式：

```markdown
# 角色名: 标题

## 职责
<该角色的核心职责描述>

## 能力
- <能力 1>
- <能力 2>

## 约束
- <行为边界 1>
- <行为边界 2>

## 与 Action 的配合
- <指引 LLM 在什么场景下调用哪些 Action>
```

---

### Step 3 — 会话管理服务 (client/services/session_service.py)

管理 AI 对话会话的生命周期，基于 Agently Workspace。

#### 接口设计

```python
class SessionService:
    def create_session(self, user_id: str, mode: str) -> Session
    def get_session(self, session_id: str) -> Session | None
    def list_sessions(self, user_id: str, mode: str) -> list[SessionSummary]
    def delete_session(self, session_id: str) -> bool
    def append_message(self, session_id: str, role: str, content: str, tool_calls: list | None = None)
    def get_messages(self, session_id: str) -> list[Message]
    def auto_title(self, session_id: str, first_user_msg: str) -> str
```

#### 存储格式

```
~/.qtrader/users/<user_id>/<mode>/agents/sessions/<session_id>.jsonl

首行: {"key":"...", "title":"...", "created_at":"...", "updated_at":"..."}
后续: {"role":"user/assistant", "content":"...", "tool_calls":[...]}
```

---

### Step 4 — 完善 Agent 构造器 (client/app/agent.py)

将当前 `agent.py` 从"能初始化"升级为"真正可用"。

#### 改动内容

| # | 改动 | 说明 |
|---|------|------|
| 1 | Skills 注入 | 在 `agent.define()` 中加载 `prompts/skills/` 下的 4 个 SKILL.md |
| 2 | Action 注册增强 | 使用 Agently `agent.register_action()` 注册 13 个 Action |
| 3 | Workspace 绑定 | 支持按 session 切换 Workspace 上下文 |
| 4 | 上下文注入 | 自动注入持仓/资产/风控等运行时上下文 |
| 5 | 启动校验 | 启动时打印 Skills 和 Action 注册摘要 |

#### 构造流程

```
agent.py 初始化流程:
  1. 读取 settings.yaml（模型配置）
  2. agent = agently.Agent()
  3. agent.activate_model(provider)
  4. agent.define()
     a. set_agent_prompt("system", ...)
     b. set_skills([charles, zoe, ethan, kris])
  5. 注册所有 Action (13个)
  6. 返回 agent 单例
```

---

## 5. 文件修改清单

| 文件 | 操作 | 说明 |
|------|------|------|
| `client/tools/__init__.py` | 修改 | 聚合新工具的导出 |
| `client/tools/market_tools.py` | 新建 | 行情类 Action |
| `client/tools/stock_file_tools.py` | 新建 | 个股文件类 Action |
| `client/tools/trade_tools.py` | 新建 | 交易类 Action |
| `client/tools/search_tool.py` | 新建 | 搜索 Action |
| `client/tools/strategy_tools.py` | 新建 | 策略类 Action |
| `client/prompts/skills/charles-data/SKILL.md` | 新建 | 数据官角色 |
| `client/prompts/skills/zoe-analysis/SKILL.md` | 新建 | 策略师角色 |
| `client/prompts/skills/ethan-plans/SKILL.md` | 新建 | 交易策略师角色 |
| `client/prompts/skills/kris-risk/SKILL.md` | 新建 | 风控官角色 |
| `client/services/session_service.py` | 新建 | 会话管理 |
| `client/app/agent.py` | 修改 | 注入 Skills + Action + Workspace |
| `spec/planned (待实现)/04-AI智能体系统SPEC.md` | 修改 | 更新状态标记 |

---

## 6. 验收标准

- [x] Phase 1 Step 1: 13 个 Action 全部可注册，`agent.register_action` 无报错
- [x] Phase 1 Step 2: 4 个 SKILL.md 文件就位，内容完整
- [x] Phase 1 Step 3: 会话可创建/读写/列表/删除，数据持久化到 JSONL
- [x] Phase 1 Step 4: Agent 导入无报错，语法校验通过
- [x] 类型检查 + 测试全绿（test_local_db.py 6 passed）
- [x] Phase 1 Step 4: `GET /api/agent/status` 返回 `{"ready": true}`（依赖 Phase 2 端点）
- [x] Agent 实际对话验证（依赖 settings.yaml 中 LLM_API_KEY 配置）

---

## 7. 依赖关系

```
Step 1 (工具集) ── 无依赖，可先做
Step 2 (Skills) ── 无依赖，可与 Step 1 并行
Step 3 (会话)   ── 依赖 Step 1（会话 Action 需要工具支持）
Step 4 (Agent)  ── 依赖 Step 1 + Step 2 + Step 3
```

> 建议执行顺序：Step 1 + Step 2 并行 → Step 3 → Step 4

---

## 8. Phase 2 对话 API（已完成）

在 Phase 1 内核就绪后，推进对话 API 层，让用户可在前端与 AI 对话。

### 实现内容

| Step | 内容 | 文件 | 完成度 |
|------|------|------|--------|
| Step 5 | SSE 流式聊天 API 端点 | `client/app/chat_api.py` | ✅ 6 个路由 |
| Step 6 | 前端聊天组件集成（已存 layout.html 改造） | `client/templates/layout.html` | ✅ SSE 流式/会话列表面板/消息加载 |
| Step 7 | Agent 状态 API | `client/app/server.py` (已有) | ✅ |
| Step 8 | Flask 注册 chat_bp | `client/app/server.py` | ✅ |

### 聊天 API 路由清单

| 端点 | 方法 | 功能 |
|------|------|------|
| `/api/agent/chat-stream` | POST | SSE 流式对话（自动创建/续写会话） |
| `/api/agent/sessions` | GET | 列出最近会话 |
| `/api/agent/sessions` | POST | 创建新会话 |
| `/api/agent/sessions/<id>` | DELETE | 删除会话 |
| `/api/agent/sessions/<id>/title` | POST | 更新标题 |
| `/api/agent/sessions/<id>/messages` | GET | 获取会话消息列表 |

### SSE 协议

```
POST /api/agent/chat-stream
Body: {"message":"...", "session_id":"...", "role":"..."}

event: meta       → {"session_id": "...", "title": "...", "is_new": true/false}
event: tool       → {"name": "get_market_quote", "args": {"code":"..."}, "round": 1}
event: tool_result→ {"name": "get_market_quote", "summary": "{...}"}
event: chunk      → {"content": "部分响应文本"}
event: done       → {"reason": "stop"|"error"}
event: error      → {"message": "错误描述"}
```

## 9. 已修复问题记录

### 9.1 工具调用面板在结论输出后消失

**现象**：SSE 流中工具调用过程可以实时展示，但结论输出后工具面板消失。

**根因**：`finishStreaming` 用 `el.outerHTML = ...` 替换了整个 `streamingMsg` 元素，之前 `updateEl` 用 `buildSummary() + buildDetails() + text` 构建的内容被纯文本覆盖。

**修复**：
1. `finishStreaming` 只移除光标 `.cursor-blink`，不替换 outerHTML
2. 工具面板和正文放在同一个 `streamingMsg` 内，用 CSS 类 `.ai-tool-panel` 视觉分离

### 9.2 工具面板展开后滚动跳转到正文末端

**现象**：点击展开工具面板详情时，视图自动跳转到消息末尾。

**根因**：`toggleTools` 末尾有 `document.getElementById('aiMessages').scrollTop = scrollHeight`。

**修复**：删除该行，并用 `classList.toggle('collapsed')` + `textContent` 替代 `innerHTML.replace`，避免 DOM 重排。

### 9.3 第二轮对话回答写进第一轮气泡

**现象**：用户问第二个问题，回答却出现在第一个问题的气泡内。

**根因**：`finishStreaming` 结束后旧消息的 `id="streamingMsg"` 未移除，`showStreamingCursor` 创建的新 `#streamingMsg` 被旧 ID 覆盖。

**修复**：`finishStreaming` 结束时调用 `el.removeAttribute('id')`。

### 9.4 工具调用过程不保存到会话历史

**现象**：对话刷新后只看得到最终总结，看不到中间的工具调用过程。

**根因**：旧代码只 `svc.append_message(session_id, "assistant", final_text)`，丢弃了 assistant（含 tool_calls）和 tool 角色消息。

**修复**：
- 在工具循环前记录 `msg_start_idx = len(messages)`
- 循环后批量保存 `messages[msg_start_idx:]` 到会话历史
- Message 类新增 `tool_call_id` 字段支持 tool 角色消息

### 9.5 线程安全问题

| 问题 | 修复 |
|------|------|
| `_read_meta` 未加锁 | 添加 `with self._lock` |
| `_count_messages` 未加锁 | 添加 `with self._lock` |
| 标题截断逻辑不一致 | 统一用 strip 后字符串 `stripped` 做截断判断 |

### 9.6 工具执行无超时保护

**问题**：`act["func"](tool_args)` 直接同步调用，若阻塞则 SSE 流永久挂起。

**修复**：用 `ThreadPoolExecutor` + 15s `timeout` 包装工具执行。

---

## 10. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-16 | 初稿 — Phase 1 实现计划 |
| 2026-07-16 | Phase 1 实现完成：13 Action + 4 Skills + 会话服务 + Agent 构造器 |
| 2026-07-16 | Phase 2 实现完成：SSE 聊天 API + 前端聊天面板 + 会话管理 |
| 2026-07-16 | 发现并修复 session_service 死锁 (Lock→RLock)，修复 SSE 流式端点，打通 LLM 对话 |
| 2026-07-16 | 新增工具调用 SSE 事件 (tool/tool_result)，前端展示工具调用过程 |
| 2026-07-16 | 引入 marked CDN 渲染 Markdown |
| 2026-07-16 | 工具面板消失/滚动跳转/多轮对话错位/消息持久化/线程安全/超时保护 全部修复 |
| 2026-07-16 | spec 更新为"基础对话版"状态，标记后续优化项 |
| 2026-08-06 | 工具调用展示中文化——前端 `TOOL_LABELS`（chat.ts 模块级导出）覆盖全部 28 个 Action 中文标签（get_calendar_events→财经日历、get_catalyst_events→催化剂事件、get_macro_indicators→宏观指标 等原缺映射显示英文），实时流式/历史会话/完成面板三处统一显示中文；chat.test.ts 新增防漏配回归测试（新增工具漏配中文标签即失败） |
