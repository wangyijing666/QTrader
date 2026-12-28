# Supervisor 多 Agent 重构 SPEC

- **状态**：implemented（Phase 0/1/2/4/5 全部落地 —— 对话执行统一走 supervisor，旧单 agent 轨道已退役；2026-10-20 增补「意图模糊 → LLM 复核 → 澄清卡」与执行层熔断/再分配围栏）
- **领域（feature-domain）**：ai-agent
- **更新于**：2026-10-20
- **负责人**：QTrader

> **本文档取代** `implemented (已实现)/44-Agent协作与评测体系SPEC.md` §2.1（多 Agent 协作）。44-SPEC §2.2（Eval，已由 93-SPEC 细化）与 §2.3（Reflexion）不在本文范围内，保持原样。

> **2026-11-12**：普通对话的子任务执行与交易计划确认遵循 [106-SPEC](106-Agent子任务执行与计划确认SPEC.md)；下文的早期关键词路由和工具触发确认卡为历史方案。盘后复盘的显式角色编排继续沿用本文。

## 1. 背景 / 目标

当前 AI 层是**单 agent + 全量工具**：`chat_api.py` 把 31 个工具全部交给一个 agent，用 `select_skills()` 做**确定性关键词路由**把命中的技能全文注入 system prompt（`client/prompts/loader.py::select_skills`（当时实现））；`trade_plan_flow.py` 是 L2 固定管道。二者都不构成多 agent 协作。

本 spec 把 AI 层重构为 **Supervisor 模式**：主 agent 负责调度与结果汇总，子 agent 按角色分工执行。

**目标**：

1. 4 角色（`charles-data` / `zoe-analysis` / `ethan-plans` / `kris-risk`）成为**真正独立的 agent 实例**，各自持有独立 prompt、工具集、模型配置
2. 主 agent 通过 **TriggerFlow 编排**调度子 agent，并汇总结果产出最终回复
3. 路由走**关键词快路径**，模糊时才调一次 LLM 复核并支持意图澄清；不引入新依赖，Jev 作为条件触发候选记录在 §2.3
4. 覆盖全部 AI 入口：对话助手、交易计划、盘后复盘

**已经具备的地基**（本重构不重复造）：

- 4 角色 SKILL 及**角色-工具映射**已存在于 [client/prompts/skills/](../../client/prompts/skills/) frontmatter 的 `tools:` 字段，且 [提示词加载器](../../client/prompts/loader.py) 已解析
- 角色隔离原则已写入 [Agent开发规范SPEC.md](../governance%20(治理)/Agent开发规范SPEC.md) §三
- TriggerFlow 编排基建已用于 [client/workflow/trade_plan_flow.py](../../client/workflow/trade_plan_flow.py)
- 多模型路由基建已由 `91-多模型路由与主备降级SPEC.md` 提供

**缺失的是接线**：SKILL 有工具声明但工具仍全量下发；角色提示词存在但从未作为独立 agent 运行。

### 1.1 治理规范冲突与裁决（需同步修订）

[LLM应用选型规范SPEC.md](../governance%20(治理)/LLM应用选型规范SPEC.md) §二 硬性约束规定：

> **资金敏感链路**：交易计划、风控、下单提案等一律走 L2 固定管道 + 强制结构化输出（JSON Schema），**禁止 Agent 自主决定执行路径**。

本 spec 将模型自主调度（L3）扩展到全部入口，与该条**直接冲突**。用户已裁决：**同步修订治理规范**，把多 agent 路由从"禁止"改为"允许但必须有围栏"，并在 §三 升级触发条件中记录本次升级的具体证据。修订清单见 §2.7。

## 2. 契约

### 2.1 目标架构

```
用户请求
  └── Supervisor（主 agent：调度 + 汇总）
        ├── 路由决策层 ── 确定性关键词规则（默认）；Jev 为条件触发的候选（见 §2.3）
        └── TriggerFlow 编排
              ├── charles-data  (数据官   · 独立 agent · 独立模型 · 数据类工具)
              ├── zoe-analysis  (策略师   · 独立 agent · 独立模型 · 策略类工具)
              ├── ethan-plans   (交易策略师· 独立 agent · 独立模型 · 交易类工具)
              └── kris-risk     (风控官   · 独立 agent · 独立模型 · 风控类工具)
        └── 汇总 → SSE 流式输出
```

**子 agent 载体（两者结合）**：

- **TriggerFlow 承担角色间编排**——谁在何时跑、串行或并行、何时等待人工确认。每个角色是 flow 上的一个节点，各挂一个**独立 Agently agent 实例**（独立 prompt/settings/model），角色间靠值边传数据，不让 agent 互相对话。
- **`create_task` 承担角色内部子任务分解**——单个角色遇到自身复杂任务（如全面扫描 + 逐项验证）时，用框架内建 AgentTask 完成分解、取证、验证、返工、汇总。注意该机制**共享本角色 agent 身份**，不跨越角色边界。

**工具隔离**：每个子 agent 只装载其 SKILL `tools:` 字段声明的工具，不再全部下发。

### 2.2 Supervisor 调度契约

**输入**：用户消息 + 会话上下文
**输出**：SSE 流式回复（格式不变，见 §2.6 不变量）

主 agent 每次决策必须产出**结构化调度计划**，不得以自由文本表达调度意图：

| 字段 | 类型 | 语义 | 必需 |
|------|------|------|------|
| `route` | enum（4 个角色名 + `direct`） | 本次请求由哪个角色执行；`direct` 表示无需子 agent | 是 |
| `reason` | string（≤200 字符） | 分派理由，用于观测与复盘 | 是 |
| `confidence` | float 0–1 | 路由置信度；低于阈值触发回落 | 是 |
| `requires_confirmation` | bool | 是否涉及资金操作，需人工确认门 | 是 |

**不变量**：

- 单次请求的**子 agent 执行轮次上限**由配置给出（默认 ≤3），超限即终止并如实告知用户
- 主 agent **只调度与汇总，不直接执行工具**；执行职责全部下沉到子 agent
- 子 agent 输出一律结构化（`{"data": ..., "note": ...}`，遵循 Agent开发规范 §2.4），汇总层不做自由文本正则解析
- 任一子 agent 失败，如实上报错误，不得静默吞掉或返回模拟数据兜底

### 2.3 路由决策层

**快路径：确定性关键词路由**

复用现有 `select_skills()` 的评分算法（keywords 3 分/命中、name 4 分/命中，见 `select_skills()`（当时实现）），映射到子 agent 分派。**无外部调用、行为可被 pytest 锁死**。

既有 4 角色 SKILL 的 `keywords` 字段合计逾百词，且角色间是**粗粒度语义类别区分**（数据/策略/交易/风控），属于关键词规则的擅长区间。

**2026-10-20 升级：模糊时 LLM 复核 + 意图澄清**

触发依据（满足 §2.3 原「引入触发条件」第 1、2 条）：

- 误判样本：`market行情如何，我的持仓表现如何，后续我怎么操作比较好` 同时命中 charles-data 与 ethan-plans，ethan 无任何行情工具，其回答里的「我这边没有指数行情接口」被当作系统结论呈现给用户；
- 该误判无法靠补 keywords 修复——问题本身跨域，关键词能识别「跨域」却无法判断「该不该先澄清」。

实现契约（`client/services/intent_recognizer.py`）：

| 条件 | 行为 |
|---|---|
| 关键词命中单一角色且置信度 ≥ 0.4 | **快路径**，不调模型（绝大多数请求走这里） |
| 无命中 / 多角色命中 / 置信度 < 0.4 | 调一次 LLM 复核（超时 8s） |
| LLM 给出合法路由 | 采用（角色数仍受 `max_steps` 围栏约束） |
| LLM 判定意图模糊且给出 2~4 个候选 | 发 `clarify` SSE 事件，**不派角色、不汇总** |
| LLM 超时 / 空响应 / 脏 JSON / 角色名非法 | **回落关键词路由**，记 warning，行为被测试锁住 |

澄清交互：前端渲染 clarify 卡（问题 + 候选按钮），点选后候选的 `command` 作为新用户消息重发；输入框始终可用，用户可直接打字自由作答。澄清轮不产生助手正文消息。

**交易计划固定工作流（2026-10-20 补）**

用户消息命中「生成/制定 + 交易计划/操作计划」时（确定性规则 `plan_request_code`，排除「查看/是什么/确认写入/取消生成」）：

- **不路由角色、不并行拉数据**，直接调用 `client/workflow/trade_plan_flow.py::collect_preview_data`；
- 该函数按固定顺序采集持仓 / 快照 / 策略信号 / 大盘环境，并由 `_build_plan_prompt` 补充研报 / 财务 / 近期新闻；
- 预览经 SSE `tool_result.plan_preview` 下发确认卡，确认后仍走对话的 `write_trade_plan` 落库。

原因（实测）：原路径由 ethan-plans 作为子 agent 调 `generate_trade_plan`，与其他角色并行——29 秒时计划已生成，而 charles 的研报/财务/新闻仍在跑，材料全部浪费，计划只吃到 ethan 自己的数据。

**候选（当前不引入，条件触发）：Jev**

调查结论如下，备将来触发时取用，**本轮不安装、不排期**：

- 官方文档：`https://docs.typesafe.ai`（TypeSafe AI 的 System One 模型，2026-09-15 发布），有 Pydantic AI 与 LiteLLM 集成页可佐证其真实存在
- 端点：`POST https://api.typesafe.ai/v1/systemone`
- Python SDK：`typesafe-sdk`（需 Python 3.10+），`from typesafe_sdk import Choice, Noul, Score, TypeSafeClient`
- 模型标识：`jev-latest`（正式引入时须锁定具体版本，如 `jev-1.13.0`）
- 认证：环境变量 `TYPESAFE_API_KEY`
- 原语与潜在用途：`Choice`（返回 `choice`/`probabilities`/`confidence`）→ 可替代关键词规则做 §2.2 的 `route`；`Noul`（0–1 概率）→ 资金敏感门控；`Score` → 复杂度评分，对接 91-SPEC 模型档位

**引入触发条件（须全部满足，否则不引入）**：

1. 攒到**具体、可复现的误判样本**——同一类表达被确定性路由稳定分派到错误角色，样本可举实例
2. 这些误判**无法通过补充 keywords 修复**（能补关键词就不算需要模型）
3. 满足 `LLM应用选型规范SPEC.md` §三"证据驱动升级"的要求，并在 spec 中记录该证据

**安全边界（将来引入时同样适用，硬性）**：

> Jev **只提议，不授权**。一切权限判定、资金操作准入、身份校验必须由确定性宿主代码完成，其输出只作为路由建议输入。

**若将来引入，回落策略不得省略**：Jev 超时、格式异常、限流或服务不可用时回落至确定性关键词路由，回落必须记录事件日志且行为被测试锁住。`typesafe-sdk` 属新增依赖，届时按 CLAUDE.md §3.4 需用户确认后安装。

### 2.4 围栏（L3 必备，治理规范 §五 要求）

- **轮次上限**：子 agent 调用轮次有界（默认 ≤3）
- **工具额度**：单角色单次执行的**不同工具数**上限 10；同一工具重试不占新额度（2026-10-20 修正：原按事件数计数，5 个工具 + 几次重试即误伤正常执行）
- **失败熔断**：同一工具失败 3 次即中止该角色。失败判定含三类——框架标记失败、抛异常、返回体带非空 `error` 键（业务失败对 Agently 仍是 success）
- **日 K 走势**：明确的行情走势请求可由数据官关键词快路径处理；同时要求技术指标、策略或回测时，保留策略师候选。
- **熔断收尾**：中止后禁用工具，把已采集的工具结果与原问题一起交给模型强制作答，**不得产出 0 字**（原实现直接丢弃，导致用户只看到其他角色的「我没有某接口」）
- **再分配**：角色失败或空产出时最多重跑 1 轮（总轮次 ≤2），只重跑失败角色；成功角色不重复消耗
- **汇总围栏**：汇总阶段关闭 action loop，只整合已有材料，不再调工具
- **超时**：单次子 agent 执行设超时，超时终止并如实告知
- **资金确认门**：下单/撤单等资金敏感操作必须走"下单提案卡"确认 UI，**禁止 AI 直连执行**（Agent开发规范 §一.5）——此为既有约束，重构不得破坏
- **角色权限**：子 agent 工具集按 SKILL `tools:` 字段隔离，不得越角色调用
- **成本围栏**：Supervisor 单次请求的模型调用次数与 token 消耗需可观测（对接 92-SPEC 指标看板）

### 2.5 分阶段实施路线

全部入口重构爆炸半径大，必须分阶段，每阶段可独立验收与回退。

| 阶段 | 内容 | 退出条件 |
|------|------|---------|
| **Phase 0** 可行性验证 ✅ | 在 `demo/` 验证 4 角色独立 agent 实例可在 TriggerFlow 上编排并正确传值 | **已完成 2026-10-18**：实例隔离 / 编排传值 / chunk 内真实 LLM 调用三项全 PASS，结论与六条框架行为见 `docs/2026-10-18-Supervisor多Agent-Phase0可行性验证.md` |
| **Phase 1** 角色 agent 化 ✅ | 4 个角色各自成为独立 agent 实例，工具集按 SKILL `tools:` 隔离；此阶段**不引入 supervisor**，先用现有入口分别驱动单个角色验证 | **已完成 2026-10-18**：`client/app/role_agents.py` + `tests/test_role_agents.py`（10 用例）。工具集直接来自 SKILL 声明（代码不硬编码）；过程中补齐 5 个孤儿工具的归属、修正 2 处关键词冲突 |
| **Phase 2** Supervisor 调度 ✅ | 主 agent 接入 TriggerFlow，实现 §2.2 调度契约 + 汇总层；路由用 §2.3 的确定性关键词规则 | **已完成 2026-10-18**：`client/app/supervisor.py` + `tests/test_supervisor.py`（31 用例，覆盖路由/契约字段/轮次与超时围栏/多角色编排/汇总/失败上报/action loop 守卫）。对话入口已接入为 **`supervisor` 轨道**（`CHAT_EXECUTION_TRACK=supervisor`），**默认不启用**以保零回归。**端到端已实测**（Flask test client 走完整 HTTP/SSE：`茅台现在多少钱` → 路由 charles-data → 自调 `get_market_quote` → 445 字真实行情回答），见 `docs/2026-10-18-Supervisor多Agent-Phase0可行性验证.md` §8 |
| **Phase 3**（条件触发，当前不排期）路由层升级 | 仅当 §2.3 三项触发条件全部成立时，评估以 Jev 替换关键词路由 | 触发条件成立且有证据落档；届时另行立项或在本文追加 |
| **Phase 4** 全入口切换 ✅ | 交易计划、盘后复盘等剩余入口迁移到 supervisor 架构；**并决定对话入口是否切换默认轨道** | **已完成 2026-10-19**：对话入口切为**唯一轨道**；补齐 supervisor 原有缺口（工具返回透传 + `plan_preview` 确认卡、多轮历史、工具调用持久化、运行时上下文注入、真流式汇总、stats）；交易计划经对话工具路径透传 `plan_preview`（前端零改动）；盘后复盘叙述改走完整 supervisor 编排（`force_roles` 全角色 + 汇总硬约束），失败回落单次受约束调用 |
| **Phase 5** 退役与规范同步 ✅ | 移除旧单 agent 路径；同步修订治理规范（§2.7） | **已完成 2026-10-19**：删除 `action_runtime` / `manual` 两条旧轨道及其资源变量（[client/app/chat_api.py](../../client/app/chat_api.py) 1978 → 940 行）；`CHAT_EXECUTION_TRACK` 开关废弃；治理规范修订完成（§2.7） |

> Phase 3 保留编号但不排期：编号不与进度挂钩，避免将来触发时重排其余阶段。实际交付路径为 0 → 1 → 2 → 4 → 5。

### 2.6 不变量（重构不得改动）

- SSE 流式输出契约与现有端点路径（`/api/agent/chat-stream` 等）
- 会话持久化格式（JSONL，`session_service.py`）
- 工具返回结构 `{"data": ..., "note": ...}` 与既有工具的**计数契约**（静态 40 个，基线见 `tests/test_action_registration.py::EXPECTED_TOOL_COUNT`；`mcp.enabled=true` 时 41+）、前端 `ALL_TOOL_NAMES`
- 下单提案卡确认 UI 流程（资金操作必须人工确认）
- 工具注册协议与 `TOOLS` 导出结构（Agent开发规范 §2.1）

### 2.7 治理规范同步修订清单

Phase 5 必须完成，否则架构与规则长期相悖（前 5 项已于 2026-10-18 完成，后 2 项待 Phase 4 后收尾）：

- [x] `LLM应用选型规范SPEC.md` §二 硬性约束：资金敏感链路改为"允许但必须有围栏"，并列出围栏清单
- [x] `LLM应用选型规范SPEC.md` §三 升级触发条件：新增「本项目的升级记录」，记录 L2→L3 的证据与对冲设计
- [x] `LLM应用选型规范SPEC.md` §四 判例表：新增 Supervisor 多 Agent 条目
- [x] `Agent开发规范SPEC.md` §三：角色隔离条款已存在，无需改动（本轮未修改该文件）
- [x] `44-Agent协作与评测体系SPEC.md` §2.1：已标记被本 spec 取代
- [x] `spec/README.md`：索引已更新
- [x] `LLM应用选型规范SPEC.md` §五 验收清单：已按最终形态复核（2026-10-19）

## 3. 验收标准

- [x] Phase 0 验证跑通，框架结论落 `docs/`
- [x] 4 个角色均为独立 agent 实例，各自工具集与 SKILL `tools:` 声明一致；越权工具调用被拒绝并有测试锁定
- [x] Supervisor 端到端跑通：用户请求 → 路由 → 子 agent 执行 → 汇总 → SSE 输出
- [x] 调度计划为 §2.2 定义的结构化字段，无自由文本解析
- [x] 轮次上限、超时、资金确认门三项围栏各有特征测试锁定
- [x] 确定性路由的角色映射与评分有特征测试锁定；路由误判样本可记录（供 §2.3 触发条件评估）
- [x] 本轮**不新增任何依赖**（不安装 `typesafe-sdk`，无外部路由调用）
- [x] 对话、交易计划、盘后复盘三个入口全部走新架构
- [x] 行为不变的改动未让既有测试变红：全量 `pytest tests/` 的失败项**全部落在既有基线**（MCP 环境 12 条 + 数据依赖 12 条），无新增
- [x] `vue-tsc --noEmit && vitest run`：**本轮前端零改动**（`plan_preview` 透传沿用既有前端契约），无需重跑
- [x] §2.7 治理规范同步修订清单全部勾选
- [x] `spec/README.md` 索引已更新

## 4. 风险与前置依赖

- **前置依赖**：`91-多模型路由与主备降级SPEC.md`（角色分模型）、`92-Agent延迟分位与Token成本看板SPEC.md`（成本观测）、`43-Agent记忆系统与RAG-SPEC.md`（角色记忆）。**本轮不引入新增依赖**
- **风险等级**：高
- **主要风险**：

  1. **L3 的错误复合性**——治理规范原文指出：Agent 多轮循环后结论错了很难归因，对资金敏感场景权重高于普通应用。本重构把这个风险从对话场景扩展到交易链路
  2. **爆炸半径**——全部入口重构，回归面广
  3. **成本与延迟增长**——多 agent 协作的模型调用次数显著高于单 agent，交互式场景可能不可接受
  4. **路由准确率未经验证**——多 agent 架构下 4 角色的分派主要依赖关键词规则，其实际准确率尚无数据；若不足，按 §2.3 触发条件评估升级而非直接引入外部模型
  5. **与既有实测结论的一致性**——2026-09-19 的 A/B 实测曾证明"全量工具更差"，确定性关键词路由是当时验证过的结论；本重构改变架构，需重新验证而非假定更优

- **缓解措施**：

  1. 资金敏感操作**无论如何**经人工确认门，L3 只影响"谁来准备方案"，不影响"谁来批准执行"
  2. 分阶段实施，每阶段可独立回退
  3. 不在同一阶段同时改架构与路由——Phase 2 只动架构，路由维持现有确定性算法，使问题可归因
  4. Phase 2 起记录路由误判样本，为 §2.3 的引入判断积累证据（而非凭感觉升级）

- **预计工作量**：Phase 0 约 1-2 天；Phase 1-2 约 5 天；Phase 4 约 4 天；Phase 5 约 2 天。合计约 12-13 人天，分阶段交付（Phase 3 不排期，未计入）

## 5. 实现锚点

- **实现**
  - 编排：`client/app/supervisor.py`（`build_supervisor_flow` / `run_supervisor` / `RouteDecision` / `_run_role_once` / `_force_conclude` / `_roles_to_reassign` / `_summarize_with_agent`）
  - 意图识别：`client/services/intent_recognizer.py`（`should_recognize` / `recognize_intent` / `CLARIFY_MAX_OPTIONS`）
  - 角色工厂：`client/app/role_agents.py`（`build_role_agent` / `get_role_agent` / `ROLE_SKILLS`）
  - 对话入口：`client/app/chat_api.py::_generate_supervisor`（**唯一轨道**，转发 `clarify` 事件）
  - 前端澄清卡：`client/ui/src/components/chat/ClarifyCard.vue` + `stores/chat.ts::clarifyRequest`
  - 盘后复盘叙述：`client/services/market_review.py::_default_narrate_llm`（走 supervisor 编排，失败回落单次调用）
- **测试**
  - `tests/test_supervisor.py`（路由 / 调度契约 / 围栏 / 编排 / 流式 / 工具额度 / 熔断收尾 / 再分配 / 澄清）
  - `tests/test_intent_recognizer.py`（快路径 / 模糊判定 / 非法角色 / 各类失败回落）
  - `tests/test_role_agents.py`（角色实例与工具隔离）
  - `tests/test_chat_track_dispatch.py`（统一路径 + 旧轨道符号确已删除）
  - `client/ui/src/components/chat/__tests__/ClarifyCard.test.ts`、`client/ui/src/stores/chat.test.ts`（交互与事件消费）
- **文档 / 示例**
  - `docs/2026-10-18-Supervisor多Agent-Phase0可行性验证.md`（Phase 0 框架结论）
  - `docs/2026-10-19-Supervisor多Agent-Phase4-5落地.md`（Phase 4/5 落地记录）

## 6. 兼容性影响

- **公共 import / API 路径**：外部 REST 端点路径不变；`client/app/agent.py` 的 `get_agent()` 等被 chat_api 依赖的接口需保持可用或提供迁移路径
- **前端**：`ALL_TOOL_NAMES` 计数契约不变（工具总数不变，只是分配方式变化）；若新增 agent 状态展示，需配套组件测试
- **弃用**：Phase 5 删除旧单 agent 路径与手工工具循环轨道（`CHAT_EXECUTION_TRACK=manual`），迁移路径为统一走 supervisor 架构

## 7. 待确认项

**已决（2026-10-20）**：

1. **路由升级为「关键词快路径 + 模糊时 LLM 复核」**：单角色高置信度仍不调模型；无命中 / 多角色 / 低置信度才调一次 LLM（超时 8s，失败回落关键词）。
2. **意图模糊时出澄清卡**：LLM 给出 2~4 个候选方向，前端渲染为可点选卡片，点选即重发；输入框保持可用。澄清轮不派角色、不产出正文。
3. **工具失败 3 次屏蔽**（本次实现选择「熔断 + 收尾」而非动态移除工具：Agently 无 `remove_action`，无法从已构造实例摘除）。
4. **材料不充分时最多再分配 1 次**，只重跑失败/空产出的角色。

**已决（2026-10-19）**：

1. **Phase 4 入口迁移顺序**：对话 → 交易计划 → 盘后复盘，三者本轮全部完成
2. **角色数量**：沿用现有 4 角色，暂不新增（如"复盘官"）

**已决（2026-10-18）**：**本轮不引入 Jev**，路由维持确定性关键词规则。判断依据见 §2.3——4 角色属粗粒度语义类别区分，是关键词规则的擅长区间；治理规范 §三 要求引入复杂度须有"具体的、已发生的失败模式"买单，而关键词路由尚未在多 agent 架构下运行，无此证据；引入会新增外部依赖与每次请求的额外一跳。Jev 保留为**条件触发候选**，触发条件见 §2.3。

## 8. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-18 | 初稿：Supervisor 多 Agent 重构（取代 44-SPEC §2.1） | — |
| 2026-10-18 | 裁决**本轮不引入 Jev**：路由维持确定性关键词规则，Jev 降为 §2.3 条件触发候选；Phase 3 改为不排期；工作量 16 → 12-13 人天；不新增依赖 | — |
| 2026-10-18 | **Phase 0 完成**：实例隔离 / 编排传值 / chunk 内真实 LLM 调用三项验证全 PASS，未改动任何 `client/` 生产代码；结论见 `docs/2026-10-18-Supervisor多Agent-Phase0可行性验证.md` | — |
| 2026-10-18 | **Phase 1+2 完成**：新增 `client/app/role_agents.py`（角色 agent 工厂，工具按 SKILL `tools:` 隔离）与 `client/app/supervisor.py`（路由 + TriggerFlow 编排 + 汇总）；chat_api 新增 `supervisor` 轨道（默认关闭）；补齐 5 个孤儿工具归属、修正 2 处关键词冲突；测试 `tests/test_role_agents.py`(10) + `tests/test_supervisor.py`(31)。过程中修正 Phase 0 记录的 TriggerFlow 生命周期结论（`async_start` 永不收敛，须 `auto_close=False` + `async_close()`） | — |
| 2026-10-21 | **角色专属 MCP 工具的上下文去重**：`supervisor._ROLE_ONLY_TOOL_PREFIXES` 登记 `mcp_stockdata_`，主 agent 不再注册这批资金流工具（工具定义 20,623 → 18,706 字符）；数据官 SKILL 显式声明其中 4 个常用项，其余 2 个不分配。静态注册校验与角色装载一致性断言对 `mcp_` 前缀豁免——其可达性取决于 `mcp.enabled` 与 server 可达性，不属静态契约。新增 `TestMcpToolAssignment`（4 条）与 `TestRoleOnlyToolFilter`（1 条） | 用户请求 |
| 2026-10-18 | **端到端实测通过**：Flask test client 走完整 HTTP/SSE（`茅台现在多少钱` → charles-data → 自调工具 → 445 字真实行情）。**发现并修复**：角色 agent 默认关 action loop 会导致需要工具的问题静默返回空串 | — |
| 2026-10-18 | **治理规范同步修订完成**（§2.7 前 5 项 + README 索引）；**Phase 4 暂缓**（资金敏感链路改造需用户决策）；Phase 5 旧路径退役待 Phase 4 后 | — |
| 2026-10-19 | **直答超时 120s → 60s**（新增独立常量 `DIRECT_ANSWER_TIMEOUT_SECONDS`，**不改** `SUMMARY_TIMEOUT_SECONDS`）：用户实测「主 agent 直答卡两分钟才给结论」。复盘日志确认：直答带 action loop 时会反复调工具，模型搜不到满意答案就不肯停，直到撞满 120s 上限才输出「查不到」。**两处超时分开**是因为 `SUMMARY_TIMEOUT_SECONDS` 上方注释已写明「宁可多等，也不要给出误导性的半成品」——直接下调会伤及正常汇总。实测端到端 **124s → 62.5s**；剩余「模型不收敛」属 prompt 约束问题，未在本轮处理 | 用户实测反馈 |
| 2026-10-18 | **用户实测反馈修复两处**：① **子 agent 工具调用不可见**——`_run_role_once` 原只用 `async_get_text()`，角色内部调了哪些工具全部藏住，违反 Agent开发规范 §一.6「工具调用过程必须落 SSE 面板」；改为消费 `get_async_generator(type="instant")` 并透出 `tool_start`/`tool_result`。② **`direct` 路由空回答**——§2.2 规定 direct = 主 agent 直接回答，此前漏实现；新增 `_answer_directly()`。测试 41 → **51** | — |
| 2026-10-18 | **角色对用户透明化**（用户反馈"回答不应出现角色信息"）：① system prompt 明令禁止出现"角色/分析师/数据官/两方/汇总/调度"等内部结构字样；② 汇总 payload **不再标注来源角色**（原「【charles-data 的结论】」会让模型复述"两方数据一致"），改为无标签并列；③ SSE **不再发调度/角色卡片**，工具卡片 label 只用工具名（原「数据官 Charles · 实时行情」）；④ 过滤框架内部工具（`read_action_artifact` 等不在 ActionManager 中的）。实测多角色问题：卡片 `['实时行情','K线数据','信号评审','策略回测',…]`，回答零泄漏词 | — |
| 2026-10-18 | **日志排查与三项修复**：① 角色失败**不再二次调用模型直答**（原实现会把"角色失败"和"无角色匹配"混为一谈，让用户等两轮）；② **多角色改并行**（角色间无数据依赖）——实测 206s → **122.9s**；③ 新增角色执行诊断日志（耗时/工具/产出字数），本次定位全靠它。`action.loop_failed` 为超时取消的副产物，已尝试 `async_cancel` 未能消除。**根因在数据源层**（`get_kline_data` 走 MySQL 兜底 + artifact 转存、zoe 过度调用 `backtest_strategy`），建议单独立项，见 `docs/…Phase0可行性验证.md` §8.3/§8.4 | — |
| 2026-10-19 | **Phase 4 完成：对话执行统一到 supervisor**。先补齐 supervisor 原缺失的对话能力（否则直接切默认是功能倒退）：① **工具返回内容透传**——`_parse_stream_item` 原先丢弃 `record.result`，致 `tool_result.summary` 恒空、**交易计划确认卡不出现**；现带出 `result_text`/`kwargs`/`duration_ms`，并对 `generate_trade_plan` 复用 `_extract_plan_preview` 下发 `plan_preview`（另：原先只认 `action_completed` 一种工具结束 kind，QMT 不可用时工具走 `action_failed`，卡片会永远停在「执行中」—— 已认全四种 kind）；② **多轮历史**注入各角色与汇总；③ **工具调用持久化**（刷新恢复工具面板）；④ **运行时上下文注入**（操作者身份 / 账户持仓 / 提及股票行情，改走 `execution.info()` 通道）；⑤ **真流式汇总**（消费 instant 流，delta 经 `summary_delta` 逐块下发；框架若不逐 token 发则退化为整段，不劣于批式）；⑥ `done` 事件补 `stats`。盘后复盘叙述改走完整 supervisor 编排（新增 `force_roles` / `summary_instruction` 参数），失败回落单次受约束调用 | 用户实测反馈 |
| 2026-10-19 | **Phase 5 完成：退役旧轨道**。删除 `action_runtime` / `manual` 两条轨道及其资源变量（`chat_api.py` 1978 → 940 行），`CHAT_EXECUTION_TRACK` 开关废弃；`get_agent()`、`_extract_plan_preview` 等因被 supervisor 及多模块共用而**保留**；删 `tests/test_chat_usage_null.py`、`tests/test_stream_text_generation.py` 与两个旧轨道 demo 探针；`tests/test_action_runtime_contract.py` **保留**（它锁的是 `agent.py` 协议与全局 prompt 规则，非旧轨道本身）。全量 `pytest tests/` 失败项全部落在既有基线，无新增 | 用户决策「彻底删除旧轨道」 |
| 2026-10-19 | **遗留问题三项落地**（用户选定方案）：① **模型不收敛** → prompt 止损约束（`system_prompt.yaml` 规则 6 + `SUPERVISOR_SYSTEM_PROMPT`）+ 工具层硬上限 `TOOL_CALL_HARD_LIMIT = 10`（达上限即中止并 `async_cancel`）；顺带修复 `_answer_directly` 复用 `_run_role_once` —— 直答路径的工具调用此前**完全不上 SSE 面板**；② **定时复盘成本** → 先测量（`run_supervisor` 记录角色数 / 是否汇总 / 总耗时），跑一周再决定是否降级；③ **无运行时回退** → 新增 `run_direct_fallback`，supervisor 整体失败时自动降级为主 agent 直答，并打 WARNING 避免静默掩盖 | 用户决策 |
