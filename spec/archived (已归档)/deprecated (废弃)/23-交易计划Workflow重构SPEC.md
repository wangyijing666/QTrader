# 23-交易计划 Workflow 重构 SPEC

- **状态**：deprecated（2026-11-26 已收敛至现行规格）

**归档原因**：交易计划的现行确认、条件和持久化边界已分别收敛到 [106](<../../implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>)、[107](<../../implemented (已实现)/107-交易计划条件与提醒复盘一致性SPEC.md>) 与 [109](<../../implemented (已实现)/109-交易计划确认持久化与故障恢复SPEC.md>)。以下为重构历史，旧路径、早期接线缺口和示例参数以其日期为准。

>
> **2026-11-12 更新**：Web 独立页面与对话共用正式 TriggerFlow 确认门；对话工具无法写入 MySQL 计划，旧 `/plans/generate` 返回 410。会话绑定、预览版本、编辑白名单及保存状态见 `106-SPEC`。本文其余未验收事项仍保留。
>
> **预览证据契约**：请求线程先验证持仓明细和日线快照，使用真实持仓数量/成本计算策略信号，复用快照中的大盘环境及本地财务、研报、近 30 个自然日新闻和分时资金估算。公网仅按证券代码检索巨潮资讯披露索引，匹配证券、近 30 个自然日和 PDF 路径，最多保留 5 条；公告索引供核查风险，不作为价位或已核实事件。采集状态区分有数据、未查到记录和不可用；公告调用在对话 Trace 中记录为 `query_plan_disclosures`。确认卡独立展示证据，用户确认后随 `snapshot_json.plan_evidence` 保存，编辑预览不能覆盖此字段。买卖条件按有证据才生成，可为空；仍由原 TriggerFlow 确认，计划有效期规则不变。
> ETF 单独显示「该标的类型未接入披露检索」，不发送股票公告请求，也不计为工具故障。计划预览的模型调用单独进入对话 Trace，并记录网关返回的实际 Token 用量；没有用量时不计为零。

> 普通对话与计划预览共用公告索引查询。计划模型只接收条数和日期，标题与原文链接保留在确认卡；Trace 记录查询状态、来源、条数、正文未核实标识与失败类型。
> 本地媒体只取近 30 个自然日内最多 5 条有效索引。模型只接收索引条数和规范日期，不接收标题、来源名称、正文、链接或情绪分类；确认卡展示标题、日期、来源和有效的 HTTP(S) 原文入口。研报只给模型固定评级分布与有限的 EPS 数值，财务只使用规范日期及有限数值。媒体、公告与机构观点不能用来推断买卖方向或价位。确认卡和已确认计划保留同一份服务端证据。对话 Span `collect_plan_fundamentals` 记录各本地来源状态和媒体索引条数；采集失败的来源与正常无数据分开，仍可核对预览使用的其他来源。
>
> **2026-10-21 历史复核（当时接线现状）**：后端契约完整，但**前端确认门未接线**——`client/ui/src/api/plans.ts` 的 `startPlanFlow` / `confirmPlanFlow` 全仓无调用方，`plans_api.py` 的 `GET /flow/eligibility` 未被前端使用。线上实际走的是 supervisor 的 `plan_start` 预览 + 对话内「确认写入」（`AiChatPanel.vue` 的确认卡，无「修改」表单、无 `continue_with`）。另 `POST /plans/generate` 仍直调 `trade_plan.generate_plans` 落库，绕过确认门。两条路线并存，收敛前不得视为已完成。
> 领域：trade-plan / orchestration（Agently TriggerFlow）
> 定位：重构交易计划模块——以 MySQL `trade_plan` 为主线 + 信号驱动 TriggerFlow 确定性编排 + **人工确认门（确认/修改/取消三态）**，替代 22-SPEC 描述的「AI 对话直写 Markdown 文件 + 前端正则解析」方案。
> 前置验证：`demo/tf_plan_demo.py` 已跑通最小闭环（确定性采集 → 生成预览 → pause_for 确认门 → 修改载荷 continue_with 恢复 → 落库），本 spec 的编排契约与验证一致。

---

## 1. 背景与重构动机

现状（22-SPEC implemented 版）存在四类结构性问题：

1. **架构冲突**：22-SPEC 正文描述的是「AI 对话经 `write_stock_file` 把交易计划写入 `~/.qtrader/projects/stocks/<code>/交易计划.md`」，而代码实际主链路是「后端逐股 LLM 分析 → MySQL `trade_plan` 表幂等落库」。两套并存，spec 无法作为实现契约。
2. **前端渲染脆弱**：`PlansPage.vue` 靠正则从 Markdown 提取操作建议/仓位/止盈止损，提取失败落到**硬编码演示文案**（如「ADX=50 趋势明确」「成本 35.64」）——违反「禁止编造数据」的最低要求。
3. **生成链路不稳定**：前端「生成」按钮发自然语言提示词，靠 LLM 在对话里临场选择工具并最终写文件——工具顺序不可控、10 轮 ActionLoop 易超时（历史已知痛点）。
4. **基建空白**：仓库 `client/workflow/` 为空，Agently TriggerFlow 零使用先例；且其记录持久化在 Windows 有目录 fsync 硬伤（见 §7）。

重构目标：把上述冲突收敛为一条**确定性、可测试、强确认**的闭环。

## 2. 决策记录

| # | 决策 | 结论 | 依据 |
|---|------|------|------|
| D1 | 主数据源 / 主渲染 | **MySQL `trade_plan`** 结构化为唯一主链路 | 符合项目 MySQL-only 纪律；表/API/测试已就绪 |
| D2 | Markdown 文件能力 | **收编为附属导出**：仅供 AI 对话中手动写作/知识沉淀，不参与主渲染 | 避免双轨混淆；`stock_file_tools` 白名单保留 |
| D3 | 生成入口 | **AI 对话 + 信号驱动 TriggerFlow 确定性编排**；工具调用顺序写死在信号图中 | 确定性 + 可测试 + 可控超时 |
| D4 | 落库时机 | **人工确认门（三态：确认/修改/取消）**，`pause_for` 暂停，确认载荷经 `continue_with` 传回 | 用户明确要求「不满意可修改再落库」 |
| D5 | 运行依赖注入 | 数据源 / LLM / 存储经 `runtime_resources` 注入，chunk 不捕获闭包 | 可单测、可替换、符合服务化规范 |
| D6 | 旧 `POST /plans/generate` | 废弃（或改造为触发 execution 返回 `execution_id`），不得无确认直接落库 | 绕开确认门即违反 D4 |

## 3. 目标架构

### 3.1 信号工作流图（契约核心）

```mermaid
graph LR
    START[start] --POSITIONS_READY--> LOAD_M[load_market]
    START --ABORT--> TERM[terminate]
    LOAD_M --MARKET_READY--> BUILD[build_preview]
    BUILD --PREVIEW_READY--> CONFIRM[request_confirm]
    CONFIRM --"pause_for(approval, resume_to={event:APPROVED})"--> PERSIST[persist]
    PERSIST --PERSISTED--> REPORT[report]
    PERSIST --CANCELLED--> RCANCEL[report_cancel]
```

> **实现要点**：`flow.to()` 注册的多个 chunk 在**同一根信号下并发触发**（非串行依赖），顺序依赖必须用 `flow.when("信号").to(chunk)` + chunk 内 `data.emit_nowait("信号", payload)` 建立。

### 3.2 系统总体架构

```mermaid
graph TB
    subgraph 前端
        UI[PlansPage.vue 结构化卡片]
        ConfirmUI[确认门 UI 确认/修改/取消]
    end
    subgraph AI对话
        Chat[chat_api SSE]
        Execution[TriggerFlow execution]
    end
    subgraph 工作流层 client/workflow/
        Collect[collect: positions+market+quote+kline]
        Preview[build_preview: LLM 结构化建议]
        Gate[request_confirm: pause_for]
        Persist[persist: save_plan MySQL]
    end
    subgraph 数据层
        MySQL[(MySQL trade_plan)]
        Files[Markdown 个股文件 附属]
    end

    UI --"帮我生成xxx的交易计划"--> Chat
    Chat --> Execution
    Execution --> Collect
    Collect --> Preview --> Gate
    Gate --确认/修改载荷(resume_to APPROVED)--> Persist
    Persist --保存--> MySQL
    Execution --SSE 进度 + pending interrupt--> Chat --> ConfirmUI
    ConfirmUI --continue_with--> Execution
    UI --GET /api/local/plans--> MySQL
    Chat --write_stock_file 可选--> Files
```

### 3.3 数据流（含确认门）

```mermaid
sequenceDiagram
    participant U as 用户
    participant F as PlansPage
    participant C as AI对话(SSE)
    participant E as TriggerFlow execution
    participant M as MySQL trade_plan

    U->>F: 点击「生成交易计划」
    F->>C: 发送提示词「帮我生成 600519.SH 的交易计划」
    C->>E: async_start({trigger, stock_code})
    E->>E: start→load_market（get_positions/get_market_env/get_market_quote/get_kline_data）
    E->>E: build_preview（LLM 结构化 JSON，不落库）
    E->>E: request_confirm → pause_for(payload=预览, resume_to={event:APPROVED})
    E-->>C: 流式推 pending interrupt（interrupt_id + preview）
    C-->>F: 展示预览 + 确认/修改/取消按钮
    alt 用户修改
        U->>F: 修改 action/confidence/止盈止损
        F->>C: continue_with(id, {status, preview_edited})
    else 用户确认原样
        F->>C: continue_with(id, {status, preview})
    else 用户取消
        F->>C: continue_with(id, {status: cancelled})
    end
    C->>E: 恢复执行 → persist（status!=cancelled 时 save_plan 落库）
    E-->>C: PERSISTED / CANCELLED 事件
    C-->>F: 流式完成消息
    F->>M: GET /api/local/plans?plan_date=今日
    M-->>F: 结构化 plans（含 plan_json）
    F->>F: 直接渲染卡片（无正则解析）
```

## 4. 工作流契约（Chunk 接口）

每个 chunk 为 `async def (data) -> None`，运行依赖经 `data.require_resource(...)` 获取，跨 chunk 数据经 `await data.async_set_state(key, val)` / `data.get_state(key)` 传递。

### 4.1 chunk 一览

| chunk | 触发信号 | 读取资源 | 读 state | 写 state | 输出（emit） |
|-------|---------|---------|---------|---------|-------------|
| `start` | 根信号（async_start 输入） | `positions` | - | `positions`，空时 `aborted` | `POSITIONS_READY{code}` / `ABORT{reason}` |
| `load_market` | `POSITIONS_READY`（payload=code） | `market` | `positions` | `market_bundle{code,env,quote,kline}` | `MARKET_READY{code}` |
| `build_preview` | `MARKET_READY` | `llm` | `positions`, `market_bundle` | `preview` | `PREVIEW_READY{code}` |
| `request_confirm` | `PREVIEW_READY` | - | `market_bundle`, `preview` | - | `pause_for`；恢复发出 `APPROVED` 事件 |
| `persist` | `APPROVED`（payload=确认载荷） | `store` | `market_bundle` | `saved_plan` / `cancelled` | `PERSISTED{plan}` / `CANCELLED{code}` |
| `report` / `report_cancel` | `PERSISTED` / `CANCELLED` | - | - | - | - |
| `terminate` | `ABORT` | - | - | `aborted` | - |

### 4.2 确认门协议

```python
async def request_confirm(data) -> None:
    preview = data.get_state("preview")
    await data.async_pause_for(
        type="approval",
        channel_id="trade-plan-confirm",
        payload={
            "stock_code": data.get_state("market_bundle")["code"],
            "preview": preview,
            "hint": "如不满意请携带修改后的 plan 恢复，再落库",
        },
        resume_to={"event": "APPROVED"},   # 恢复时以确认载荷作为 APPROVED 事件发出
        max_resumes=1,                      # 同一中断仅允许恢复一次，防并发覆盖
    )
```

### 4.3 确认载荷 schema（`persist.data.input`）

```json
{
  "status": "confirmed | cancelled",
  "preview": {...},            // 确认原样：原预览
  "preview_edited": {...}      // 修改后：覆盖 preview 的修订版（字段同 preview）
}
```

取消语义：`status=cancelled` 时 `persist` **不落库**，发 `CANCELLED` 结束流程。

### 4.4 预览 schema（`preview` / 确认载荷承载）

```json
{
  "action": "add | hold | reduce | stop_loss",
  "confidence": 0,
  "reason": "操作理由",
  "risk": "风险提示",
  "plan": {
    "target_weight": "目标占比",
    "take_profit": [{"condition": "止盈条件", "action": "操作"}],
    "stop_loss": [{"condition": "止损条件", "action": "操作"}],
    "add_plan": [{"type": "跌补|突破", "condition": "触发条件", "action": "操作"}]
  }
}
```

## 5. 数据结构与落库

### 5.1 `trade_plan` 表扩展

现有 `trade_plan`（`Mysql/QTrader.sql` 第 381 行起）已含 `action/confidence/reason/risk/strategy_signals_json/snapshot_json` 等。重构新增一列承载完整建议明细：

```sql
ALTER TABLE trade_plan
    ADD COLUMN plan_json JSON NULL COMMENT '完整建议明细(目标仓位/止盈止损/加仓)'
        AFTER snapshot_json;
```

落库复用 `client/services/trade_plan.py:save_plan` 的幂等 `INSERT ... ON DUPLICATE KEY UPDATE`（`plan_date+stock_code` 唯一键），新增 `plan_json` 字段写入。

### 5.2 持久化实现

```python
# client/services/trade_plan.py 增量修改
def save_plan(row: dict) -> None:
    # 现有 INSERT ... ON DUPLICATE 语句追加 plan_json 列
    ...
```

## 6. 前端改造（PlansPage.vue）

### 6.1 删除

- 正则解析链（`operationSuggestion/positionPlan/exitPlan/addPositionPlan/judgmentLogic` 等基于 `content.match` 的 computed）
- 硬编码演示文案兜底（「ADX=50 趋势明确」「3.7% 仓位」「成本 35.64」等）
- `initKlineChartWithMockData` 模拟数据兜底（K 线失败时直接提示错误，不造假）

### 6.2 新增

- 主数据源改 `getPlans()`（`GET /api/local/plans?plan_date=`，缺省时后端返回**最近一次有计划的日期**——计划按生成日存储，隔天打开仍可见、不必重新生成；显式传 `plan_date` 可查历史任意日期）+ 本地按 `selectedCode` 过滤，卡片数据来自 `plan_json` + 顶层字段，**不再读 md**
- 确认门 UI：`showConfirmButtons` 由「收到 pending interrupt 的 SSE 事件」控制出现；三按钮：
  - 确认：`continue_with(id, {status, preview})`
  - 修改：打开编辑表单（action 下拉 + confidence 滑块 + reason/risk 文本框 + 止盈止损可增删）→ 提交 `{status, preview_edited}`
  - 取消：`continue_with(id, {status: cancelled})`
  - 提交期间禁用按钮（`max_resumes=1`，防并发二次继续）
- 「生成」按钮：发自然语言提示词（保持），由 AI 对话触发 execution；进度经 SSE 流式回显（stage 节点名映射到中文进度文案）

### 6.3 附属导出（不参与主渲染）

- Markdown 文件 tab 保留，走 `read_stock_file/write_stock_file`（`stock_file_tools` 白名单 `交易计划.md`），仅 AI 对话手动触发、人工确认后写入——作为知识沉淀，与主渲染隔离。

## 7. 安全性与健壮性

### 计划采用策略的准入约束

本节已接入现行交易计划生成入口；不改变本 Spec 其他迁移任务的状态。研究 Skill 负责比较、解释和提出候选，Python / Backtrader 负责评估信号。研究结果不能自动成为计划证据。

- `client/settings.yaml` 的 `trade.plan_strategy_approvals` 默认为空映射。以策略 key 为键，每条记录含 `revision`、`review_ref`（人工审核记录标识）、`family`（信号族）。审核至少核对固定数据范围与复权、成本、独立样本外、成交数、回撤及失效条件；配置仅由维护者修改，应用不会自动批准。
- 在仓库根用 `.venv/Scripts/python.exe -c "from client.services.trade_plan import plan_strategy_revision; print(plan_strategy_revision('macd-cross'))"` 查询待审核指纹。指纹包含策略模块和本地策略基类、共享指标、信号执行器、回测引擎、周期及默认参数；第三方库和行情数据快照应记在审核记录中。审核后配置生效需重启；版本变化即停止采纳旧授权。
- 未审核版本不执行。采集结果区分已触发、未触发、数据不足、评估失败、版本不符；记录指纹、审核标识、信号族和最后一根参与评估的已完成 K 线。只有已触发的审核策略可作方向证据；同族信号不得按独立票数累计。没有可用信号时，预览明确标注原因，继续使用已取得的其他证据。
- 预览与确认保留策略证据，普通回测、扫描和策略研究入口不受准入限制。验收见 `tests/test_trade_plan.py`、`tests/test_plan_prompt_fundamentals.py`。

### 7.1 Windows 存储兼容补丁（Critical）

agently `LocalRecordStore` 对目录 `os.open`+`fsync`（`agently.core.storage.Identity.Catalog._fsync_directory`），**Windows 上必然 PermissionError**（Linux-only 特性，任何路径均触发，已在隔离测试证实）。正式接入统一处理：

```python
# 启动引导（client/app/server.py 或 workflow 模块导入处）
if sys.platform == "win32":
    import agently.core.storage.Identity.Catalog as _cat
    def _fsync_directory_win_safe(path) -> None:
        return None
    _cat._fsync_directory = _fsync_directory_win_safe
```

### 7.2 确认门并发与幂等（Critical）

- `max_resumes=1`：同一中断仅一次恢复，二次 `continue_with` 抛错。
- 前端提交期间禁用按钮；后端对已 `resumed` 的中断恢复返回明确错误。
- 取消状态不落库（见 §4.3）。

### 7.3 数据校验与不编造（Critical）

- 复用 `trade_plan._validate_result`（action 枚举 / confidence 0-100 / reason 非空）。
- 工具失败（空持仓、行情缺失、K 线不足）按信号图分支终止（`ABORT`/`terminate`），**禁止 LLM 编造或前端造假兜底**。
- LLM 返回非法 JSON / 校验失败：记录 `failed` 明细，流程不静默吞错。

### 7.4 超时与流式中断（High）

- execution 以 `create_execution(auto_close=False)` 持有句柄，`async_start` 不阻塞对话主线程。
- SSE 侧消费 `get_async_runtime_stream()`：业务进度事件 + `interrupt` 事件（确认门）+ `resume` 事件。
- 60s 未到确认门 → 前端提示并可取消/重试；execution 显式 `async_close()` 清理。

## 8. 迁移与兼容

| 现状 | 重构后 | 处置 |
|------|--------|------|
| 22-SPEC | 被本 spec 替代 | 22 移 `archived/deprecated`，标注 superseded by 23 |
| `PlansPage` 读 md + 正则 + 硬编码 | 读 `GET /api/local/plans` 结构化 | 前端重写 |
| `POST /plans/generate` 无确认落库 | 废弃 / 改造为触发 execution | 移除或改造 |
| `trade-plan` / `ethan-plans` SKILL（写 md 工作流） | 收编为附属导出说明 | 更新 SKILL 文本 |
| `client/workflow/`（空） | 新增 `trade_plan_flow.py`（本 spec） | 首个 TriggerFlow 落地 |
| `demo/tf_plan_demo.py` | 迁移为 `client/workflow/trade_plan_flow.py` 后测试对齐 | demo 保留作参考 |
| CLAUDE.md 进度表「交易计划」行 | 改述为「TriggerFlow 编排 + MySQL + 确认门」 | 更新 |

## 9. 实现任务清单

### Critical（必须，堵住确认门与数据源）

- [ ] 工作流模块 `client/workflow/trade_plan_flow.py`：按 §3.1 信号图实现 8 个 chunk，`runtime_resources` 注入 `positions/market/llm/store`
- [ ] 启动处加 Windows fsync 补丁（§7.1）
- [ ] `trade_plan.save_plan` 增加 `plan_json` 落库；`QTrader.sql` 建表脚本同步 `ALTER`
- [ ] 确认门三态（确认/修改/取消）走完：`persist` 取消不落库，修改载荷落 `preview_edited`
- [ ] 对话桥接：chat_api 识别「生成交易计划」意图 → 触发 execution → SSE 转发进度/中断/resume 事件
- [ ] 前端 `PlansPage.vue` 删除全部正则解析与硬编码兜底，改消费 `/api/local/plans` 结构化数据
- [ ] 前端确认门 UI（三按钮 + 修改表单 + 提交禁用）

### High（强烈建议）

- [ ] `POST /plans/generate` 废弃或改造为触发 execution（返回 `execution_id`）
- [ ] K 线图触发线价格取 `preview.plan` / 服务端计算，不允许前端自算造假
- [ ] SSE 60s 超时 + 显式 `async_close()` 清理
- [ ] 更新 `trade-plan` / `ethan-plans` SKILL 文本（附属导出定位）
- [ ] 工作流元数据导出 Mermaid/可视化（`flow.to_mermaid`），供 DevTools 对照

### Medium（优化）

- [ ] 批处理：`emit_nowait` 并行采集多持仓行情/K 线（参考 demo 的逐股串行，先单股后批量）
- [ ] 空持仓 / 未连接数据源时前端 `canGenerate` 置灰
- [ ] 依赖声明：`requirements.txt` 标注 agently 版本（当前安装版含 TriggerFlow）

## 10. 验收标准

- [ ] 用户在对话中「帮我生成 600519.SH 的交易计划」→ 信号图确定性执行数据采集与预览生成
- [ ] 到达确认门：SSE 推送 `pending interrupt`（含 preview），前端展示确认/修改/取消
- [ ] 确认原样：落库 `trade_plan`，前端刷新显示结构化卡片
- [ ] 修改后再落库：前端修改载荷经 `continue_with` 传回，落库为**修改后**数据
- [ ] 取消：不落库，前端回显已取消，无脏数据
- [ ] 空持仓：`ABORT` 分支提示「暂无持仓」，无后续动作
- [ ] `GET /api/local/plans` 返回含 `plan_json` 的结构化数据；前端**无正则提取、无硬编码兜底**
- [ ] Windows 下完整流程可运行（fsync 补丁生效），不产生 `PermissionError`
- [ ] 配套 pytest：确认门三态、取消不落库、空持仓分支、`_validate_result` 校验、Windows 补丁导入
- [ ] 相关文档（`tests/README.md`、CLAUDE.md 进度表、spec 索引）同步更新

## 11. 变更记录

| 日期 | 版本 | 变更内容 |
|------|------|---------|
| 2026-08-19 | 1.0 | 初稿：定稿 MySQL 主线 + 信号驱动 TriggerFlow + 三态人工确认门 + md 附属导出；契约与 `demo/tf_plan_demo.py` 验证结果对齐 |
| 2026-10-21 | 1.1 | 复核接线：后端（三态门/TTL/eligible/plan_json/SSE/Mermaid）已落地，前端确认门未接线；记录 supervisor `plan_start` 与 `plan_flow_api` 双路线并存、`/plans/generate` 绕过确认门 |
