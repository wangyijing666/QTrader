# AI Agent 系统 SPEC

- **状态**：implemented（2026-11-03 产品裁决：真实下单/撤单退役，只保留告警）
- **领域**：ai-agent
- **更新于**：2026-11-03
- **负责人**：QTrader

> **当前一句话**：对话执行统一走 supervisor，基础能力全部落地；**系统明确不执行真实下单/撤单**，
> 用户提出交易请求时只展示风险告警和券商客户端人工处理提示。
> Skills 云端 Backend 已裁决**移出本 spec**（见 §3.2.3）。

---

## 1. 背景与目标

AI Agent 系统是智能对话与决策辅助核心。当前架构：Agently v4 + TriggerFlow 编排，对话入口统一走 supervisor（主 agent 调度 4 个角色子 agent 并汇总）。

本 spec 记录该系统的**完成定义**：基础对话、会话管理、工具集、SSE 协议已全部落地；交易执行已明确移出产品范围，剩余验收项仅为「记忆归档」。

---

## 2. 架构实况（2026-10-19）

### 2.1 执行链路

```
浏览器 :5858
  └── Vue 前端
        └── POST /api/agent/chat-stream（SSE）
              └── chat_api.chat_stream
                    └── _generate_supervisor（唯一轨道，spec 97）
                          └── supervisor.run_supervisor
                                ├── 确定性关键词路由 → 4 角色之一或 direct
                                └── TriggerFlow 编排
                                      ├── charles-data / zoe-analysis / ethan-plans / kris-risk
                                      │     └── 各自独立 Agent 实例 + 按 SKILL tools: 隔离的工具集
                                      └── 汇总（流式）→ SSE
```

关键事实：

- **旧单 agent 轨道已退役**（提交 `401d425`）。`CHAT_EXECUTION_TRACK` 开关已废弃。
- 本地工具总数 **43**（`tests/test_action_registration.py::EXPECTED_TOOL_COUNT`）。委托与成交工具由宿主执行。`mcp.enabled=true` 时更多。
- TriggerFlow 已有两处生产使用：`client/workflow/trade_plan_flow.py`（交易计划）与 `client/app/supervisor.py`（对话编排）。**「TriggerFlow 工作流待实现」已不成立**。
- 工具调用有硬上限 `TOOL_CALL_HARD_LIMIT = 10` 与角色超时围栏。

### 2.2 SSE 协议（实际事件）

```
POST /api/agent/chat-stream
Body: {"message": "...", "session_id": "...", "role": "..."}

event: meta        → {"session_id", "title", "is_new"}
event: tool        → {"name", "args", "round"}
event: tool_result → {"name", "ok", "summary", "duration_ms", "plan_preview"?}
event: thinking    → {"content"}
event: chunk       → {"content"}
event: done        → {"reason", "stats": {"llm_calls", "tool_calls"}}
event: error       → {"message"}
```

`plan_preview` 是交易计划确认卡的载荷（`stores/chat.ts` 的 `plan_preview` 分支消费）；交易告警沿用一个独立可选载荷，见 §3.2.1。

### 2.3 组件清单

| 层 | 文件 |
|---|---|
| 聊天 API / SSE | `client/app/chat_api.py` |
| 编排 | `client/app/supervisor.py`、`client/app/role_agents.py` |
| Agent 构造 | `client/app/agent.py` |
| 会话持久化 | `client/app/chat_api.py`（`_SESSION_DIR` / `_ensure_sessions_loaded`，JSONL） |
| 工具注册 | `client/tools/__init__.py`（`ActionManager` + 角色工具池） |
| 交易计划流 | `client/workflow/trade_plan_flow.py` |
| 前端面板 | `client/ui/src/components/layout/AiChatPanel.vue` |
| 前端 Store | `client/ui/src/stores/chat.ts` |
| 前端 API | `client/ui/src/api/chat.ts` |

---

## 3. 功能状态

### 3.1 已实现

| 功能 | 锚点 | 备注 |
|---|---|---|
| 基础对话（SSE 流式） | `chat_api.chat_stream` → `_generate_supervisor` | 唯一轨道 |
| 多轮历史注入 | `supervisor._run_role_once` 的 `history` | 取最近 100 条 |
| 工具调用与透出 | `supervisor._parse_stream_item` | 认全四种结束 kind |
| 会话 CRUD（6 端点） | `chat_api` | JSONL 持久化，含 tool_calls |
| 对话历史前端 | `AiChatPanel.vue` + `stores/chat.ts` | 列表 / 切换 / 删除 / 重命名 |
| 股票提及解析 | `services/stock_mention.py` | 对话自动附加提及股票行情 |
| 交易计划确认卡 | `plan_preview` 载荷 + `stores/chat.ts` | 前端已闭环 |
| **交易告警** | `trade_tools.place_order` / `cancel_order` + `OrderProposalCard.vue` | 仅返回并展示告警，不执行交易；legacy 提案端点前端零调用 |
| 盘后复盘 | 55-SPEC | 工作日 15:50 `plan_review` |
| IM 渠道 | 40-SPEC（implemented） | `client/feishu/` |
| 多 Agent 编排 | 97-SPEC、106-SPEC（implemented） | Supervisor 编排普通对话子任务和内部显式角色调用 |

### 3.2 剩余工作的处置

#### 3.2.1 交易执行边界（2026-11-03 产品裁决）

**产品决策**：真实下单和撤单**不做**。交易请求只生成告警，最终由用户在券商客户端手动处理。

**契约**：

1. **AI 工具只告警**：`trade_tools.place_order` 校验参数后返回：

   ```json
   {"data": {"alert_type": "order", "status": "alert_only", "stock_code": "600519.SH",
             "stock_name": "贵州茅台", "side": "buy", "qty": 100, "price": 0},
    "note": "当前系统未接入实盘交易，已生成下单告警，不会提交订单"}
   ```

   `trade_tools.cancel_order` 返回 `alert_type=cancel`、`status=alert_only`、`order_id`；两者都不读取交易数据源、不创建提案、不调用真实交易接口。

2. **SSE 载荷透传**：`chat_api._generate_supervisor` 只对 `place_order` / `cancel_order` 附加可选字段 `order_proposal`。历史 pending 载荷仍可识别，但同样按只读告警展示。

3. **前端只读卡片**：`OrderProposalCard.vue` 展示方向、股票、数量、价格或订单号，只保留“我知道了”。不得出现“确认下单”“撤销提案”或任何交易接口调用。

4. **持仓页告警**：持仓卖出、今日委托撤单都打开统一告警弹窗，明确“本次操作不会提交”。

5. **接口退役**：legacy `/api/local/account/order-proposals/*` 确认/创建端点不再由前端调用；新的交易入口禁止接入这些端点。

**测试**：

- 后端：下单/撤单工具返回 `alert_only`，不触碰数据源
- SSE：下单/撤单告警载荷透传，失败结果不透传
- 前端：订单/撤单告警卡无执行按钮；持仓页卖出/撤单只弹告警

#### 3.2.2 归档判官（依赖 43-SPEC）

04 与 43 的关系：

- **43-SPEC 负责实现**：`archive_sessions` 修复、对话钩子、`memory_tools`、前端记忆页；
- **04 只保留接口关系**：`chat_api.chat_stream` 的生成器结束处提供归档触发点，受 `memory.auto_archive` 开关控制（默认关闭）。

因此 04 的完成**不等待** 43 的全部内容：触发点由 43 的实现方按 §3.5 契约接入，04 只需确保 `chat_stream` 的结构不阻碍该钩子（当前 `try/finally` 结构已满足）。

#### 3.2.3 Skills 云端 Backend（已裁决：移出本 spec）

原 spec 列为「低优先级待实现：生产环境从云端拉取 Skills」。**当前无任何相关代码、配置或独立 spec**，且本地 SKILL 加载（spec 48，已实现）已满足使用。

**裁决（2026-10-19）**：**移出本 spec**，记为「不做的增强项」。理由：无需求来源、无设计、无排期，挂在这里只会让 04 永远无法完成。若将来确有云端分发需求，另开独立 spec 定义接口、缓存与降级。

---

## 4. 验收标准

### 4.1 已满足

- [x] 对话入口统一走 supervisor（唯一轨道），旧单 agent 轨道已删除
- [x] SSE 七类事件（meta / tool / tool_result / thinking / chunk / done / error）契约稳定
- [x] 会话 CRUD 七端点可用，JSONL 持久化含 tool_calls
- [x] 本地工具集 43 个，角色与宿主工具分别授权
- [x] 股票提及解析与运行时上下文注入
- [x] 交易计划确认卡（`plan_preview`）前端闭环
- [x] 盘后复盘、IM 渠道、多 Agent 编排
- [x] 前端对话历史（列表 / 切换 / 删除 / 重命名）

### 4.2 已完成（2026-11-03 更新）

- [x] **下单工具只告警**：`place_order` 返回 `status=alert_only`，不访问交易数据源、不落提案
- [x] **撤单工具只告警**：`cancel_order` 返回 `status=alert_only`，不调用真实撤单
- [x] **SSE 透传**：下单/撤单告警进入 `tool_result.order_proposal`；失败结果不透传
- [x] **告警卡只读**：订单/撤单信息完整展示，只有“我知道了”，无确认下单/撤销按钮
- [x] **持仓页告警**：卖出与撤单按钮只打开“系统未接入实盘交易”弹窗
- [x] **前端 API 清理**：`api/account.ts` 不再暴露确认/撤销提案函数
- [x] 前后端相关测试与 `vue-tsc --noEmit` 通过
- [x] Skills 云端 Backend 已裁决：移出本 spec
- [x] `spec/README.md` 索引状态更新

### 4.3 不再计划

- [x] **真实资金链路**：按产品裁决移出范围，不做真实下单、撤单或成交验证

---

## 5. 风险与前置依赖

**风险等级**：低（不再包含真实资金操作）。

| # | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **用户误以为已下单** | 错过实际交易 | 工具与界面统一显示“不会提交订单/撤单，请在券商客户端手动处理” |
| R2 | **未来误接真实接口** | 资金风险 | 前端已删除确认/撤销 API；治理规范把“交易仅告警”设为硬约束 |
| R3 | **历史 pending 提案被当作可执行** | 重复资金操作 | 历史载荷只读展示，卡片不渲染任何执行按钮 |
| R4 | **载荷透传范围过宽** | 错误弹卡 | 仅在 `place_order` / `cancel_order` 且 `ok=true` 时附加 |

**前置依赖**：无。交易告警不依赖 `ai_order_mode`，该配置仅为历史兼容保留。

---

## 6. 实现锚点

**已实现**：

- `client/app/chat_api.py`：`chat_stream` / `_generate_supervisor` / 会话 CRUD 七端点
- `client/app/supervisor.py`：`run_supervisor` / `_run_role_once` / `_parse_stream_item`
- `client/app/role_agents.py`、`client/app/agent.py`
- `client/app/chat_api.py`（会话持久化）、`client/services/stock_mention.py`
- `client/tools/trade_tools.py`：下单/撤单请求只生成 `alert_only` 告警
- `client/app/account_api.py`：legacy 提案端点保留但前端不再调用
- `client/workflow/trade_plan_flow.py`
- 前端：`AiChatPanel.vue` / `stores/chat.ts` / `api/chat.ts` / `types/index.ts`

**交易告警卡（2026-11-03 收口）**：

- 后端：`trade_tools.place_order` / `cancel_order` 返回告警；`chat_api._extract_order_proposal` + `_generate_supervisor` 在 `tool_result` 分支附加 `order_proposal`
- 前端：`types/index.ts` 的 `OrderProposal`；`stores/chat.ts` 的 `orderProposal` 状态；`components/chat/OrderProposalCard.vue`；`AiChatPanel.vue` 渲染
- 页面：`HoldingsPage.vue` 与 `PositionTable.vue` 只展示交易未接入告警
- 测试：`tests/test_order_proposal_card.py`、`tests/test_regression.py`、`tests/test_tools_strategy_file_coverage.py`、`OrderProposalCard.test.ts`、`HoldingsPage.test.ts`

---

## 7. 兼容性影响

- **工具行为**：`place_order` / `cancel_order` 从执行交易改为返回 `alert_only` 告警；
- **公共 API**：`/api/agent/*` 路径不变；`tool_result` 的 `order_proposal` 字段继续兼容，但可能是历史 pending 或当前 alert_only 载荷；
- **前端**：`api/account.ts` 删除确认/撤销提案调用，交易告警卡无执行按钮；
- **弃用**：legacy 提案确认/撤销端点不再作为产品入口。

---

## 8. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-07-13 | 重写为 Agently 架构（替代 LangChain/LangGraph） |
| 2026-07-16 | Phase 1/2 落地：Action + Skills + 会话服务 + SSE + 前端面板 |
| 2026-07-21 | 对话历史记录完整实现（types / api / store / 弹窗 UI，后端 0 改动） |
| 2026-07-29 | 配置路径修正、传输层改 httpx、工具签名统一 `**kwargs`、chat_api 改由 ActionFlow 管理工具循环 |
| 2026-10-19 | **按项目实况重写**：执行链路更新为 supervisor 唯一轨道（spec 97）；删除已不成立的「TriggerFlow 待实现」「ActionLoop 弃用」「httpx 直连」「13 个 Action」等过时描述；明确剩余工作为「下单提案卡前端 UI」（§3.2.1）与「归档判官划归 43-SPEC」（§3.2.2）；Skills 云端 Backend 列为待裁决项（推荐移出） |
| 2026-10-19 | **下单提案卡前端落地**：`_extract_order_proposal` 从 `place_order` 的 pending 返回中提取载荷，经 `tool_result` 事件下发；新增 `OrderProposalCard.vue`（二次确认 / 请求中禁用 / 失败显示后端 msg / `readonly` 历史只读）；`stores/chat.ts` 新增 `orderProposal` 状态；`api/account.ts` 补三个提案接口。后端 8 条 + 前端 8 条测试。Skills 云端 Backend 裁决为移出。**资金链路 UI 闭环**，剩余仅真实环境观测 |
| 2026-11-03 | **交易执行退役**：按用户明确要求，真实下单/撤单不做；`place_order` / `cancel_order` 改为只返回 `alert_only` 告警，不读取交易数据源、不落提案；下单/撤单 SSE 载荷改为只读告警；持仓页卖出/撤单只弹提示；删除前端确认/撤销提案 API 与按钮。补充前后端回归测试并同步治理规范 |
