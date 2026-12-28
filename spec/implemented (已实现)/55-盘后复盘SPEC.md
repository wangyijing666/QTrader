# 盘后复盘 SPEC

> 当前条件判定以 [107-SPEC](107-交易计划条件与提醒复盘一致性SPEC.md) 为准。计划复盘按当日有效版本使用实际价格证据；下文旧规则用于理解保留的历史归档。

- **状态**：implemented（**2026-09-24 被 `implemented (已实现)/61-盘后复盘三层重构SPEC.md` 重构**：本文档的 `plan_reviews` 机制与四态 verdict **保留**，但降级为"个股层的一个字段"；复盘的**第一、二层（大盘 + 板块）**由 61-SPEC Phase 1 补齐，**第三层（个股日K×分时）**由 61-SPEC Phase 2 补齐 —— Phase 2 直接调用 `plan_review.review_plan` 产出个股层的 `plan_verdict`，故本文档的解析与判定仍是**单一真源**，未被复制。原因见 61-SPEC §0：用户反馈"当前的计划复盘对我完全没有帮助"——本文档实际只是**计划合规审计**，回答不了"今天是市场拖累还是个股自身弱"）
- **重构后的阅读顺序**：`/review` 页 = ① 大盘与板块（61 Phase 1）→ ② 个股日K×分时（61 Phase 2）→ ③ 本文档的四态分布与明细 → ④ 历史趋势
- **领域（feature-domain）**：strategy / ai-agent
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §9（P1）

## 1. 背景 / 目标

`plan_reviews` 表**早已建好但 0 行**——交易计划生成后从不复盘：计划里的止盈/止损位当天有没有被触及？收益方向判得对不对？没触及但股票大涨大跌（计划没覆盖）算不算漏判？**没有任何沉淀**，AI 下次生成计划时也无从参考上次的判断质量。

参考项目有盘后复盘并入库。本 spec 落同一目标，并明确**不做**的事：**不用 LLM 评判**（结论必须可复现、可测试），只用规则化的价格路径 + 计划条件解析产出 `verdict`；LLM 只在**消费**复盘摘要（注入对话上下文）时参与。

## 2. 契约（对外行为，必须稳定的那部分）

按日归档与历史重算以 [112](112-盘前晨报与盘后复盘重构SPEC.md) 为准。旧的 `/run` 保留计划、市场和个股响应结构，作为预览。历史计划版本与条件核查继续使用 107。

### 2.1 服务 `client/services/plan_review.py`

```python
review_plan(plan: dict, bar: dict | None, now=None) -> dict
review_day(date=None, query_fn=None) -> dict
save_reviews(reviews, query_fn=None) -> int
recent_reviews(limit=20, query_fn=None) -> list[dict]
review_context_for_ai(limit=5, query_fn=None) -> str   # AI 上下文注入用
```

**`review_plan(plan, bar)`** 单条计划复盘：
- `plan` = `trade_plan` 行（含 `plan_json` 的止盈/止损/加仓条件、`action`、`confidence`）
- `bar` = 复盘日行情（`trade_stock_daily`：open/high/low/close + 前收用于算涨跌幅）；`None` → `verdict="no_data"`
- 条件解析**复用 `plan_monitor.parse_plan_triggers`**（单一真源，避免两套解析漂移）
- 逐条件判定：`above` 型 → `high >= price` 即当日触及；`below` 型 → `low <= price` 即触及
- **`verdict` 四态**：

| verdict | 条件 | 含义 |
|---|---|---|
| `triggered` | 当日价格触及**任一**计划条件 | 计划有效，应已（或应）执行 |
| `deviation` | 未触及，但 \|当日涨跌幅\| ≥ `DEVIATION_PCT`（默认 3%） | **计划未覆盖的大幅波动**——最该复盘的一类 |
| `not_triggered` | 未触及且波动小于阈值 | 计划与行情都平淡 |
| `no_data` | 无复盘日行情 | 数据缺口，需补采 |

- 输出 `{review_date, stock_code, stock_name, verdict, summary, reasons_json, suggested_action}`
  - `reasons_json`：`[{"type":"trigger_hit","label":"止损","detail":"最低 1495 触及止损 1500"}, …]`
  - `summary`：中文一句话（含方向、幅度、触及情况）
  - `suggested_action`：`执行计划` / `复核计划条件` / `维持观察` / `补采行情`

**`review_day(date)`**：取当日 `status='active'` 的计划（无则回落 `executed`），逐条复盘
→ `{"date", "reviewed", "by_verdict": {...}, "items": [...], "note"}`
- `date` 缺省 = `trade_stock_daily` 库内最新交易日
- **落库**：`save_reviews` 写 `plan_reviews`（`review_date + stock_code` 唯一语义：同日同股**先删后插**，保证幂等重跑）

**`review_context_for_ai(limit)`**：返回简短 Markdown 文本（供对话注入），形如：
```
【最近复盘】2026-09-23：触及 2 / 偏离 1 / 未触及 3
- 600519.SH 贵州茅台：触及止损 1500（最低 1495，-2.1%）→ 建议 执行计划
```
- 无数据 → 返回 `""`（注入方不得因空串报错）

### 2.2 第 9 个定时任务

`task_registry.TASKS` 新增 `plan_review`（工作日 **15:50**，晚于日K 15:30 与财务 15:40）+ `CRON_JOBS`；
`data_inventory.NON_COLLECTOR_TASKS` 增加 `plan_review`（它写的是**派生的复盘表**，不是采集的行情数据，不进新鲜度矩阵）。

### 2.3 API `client/app/review_api.py`

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/local/review/run?date=` | 生成并入库当日复盘 |
| GET | `/api/local/review/recent?limit=` | 最近复盘记录（交易计划页卡片行用） |
| GET | `/api/local/review/list?date=&verdict=&limit=` | 某日复盘明细（`date` 缺省取库内最新**复盘日**）；`verdict` 非法值 400 |
| GET | `/api/local/review/dates?limit=` | 有复盘的交易日 + 该日四态计数（日期切换 / 历史趋势） |

`list_reviews` 返回 `{date, items, by_verdict, total, filtered, verdict_filter}`——**`by_verdict`/`total` 恒为该日全量**，
`items`/`filtered` 才是筛后结果，避免"点筛选后计数跟着变小"的误导。

### 2.4 AI 上下文注入

`chat_api._build_system_prompt_with_skills()` 末尾**追加**复盘摘要块（`review_context_for_ai()`，异常兜底、空串不追加）。
目的：AI 生成新计划时能看到"上次的判断质量"。

### 2.5 前端入口（2026-09-24 补齐）

> 初版只有"摘要注入对话"，**前端零入口**（`grep review client/ui/src` 无命中）——用户看不到任何复盘内容，
> 属"后端做完 ≠ 功能实现"（§5 流程教训同款问题）。现补前端入口：

- `client/ui/src/api/reviews.ts`：`getRecentReviews(limit)` → `GET /api/local/review/recent`；`runReview(date?)` → `POST /api/local/review/run`
- `client/ui/src/components/plans/PlanReviewLine.vue`（+ `__tests__`）：一行展示 `最近复盘 | [verdict 徽标] | 复盘日 | summary | suggested_action`；
  verdict 徽标色与后端 `VERDICT_LABEL` 一一对应（触及/偏离/未触及/无数据），未知值退化为原文案，`review=null` 不渲染（不留空行）
- `PlansPage.vue`：「操作建议」卡内（风险之后、操作按钮之前）渲染 `<PlanReviewLine :review="currentReview" />`，
  `currentReview` 按 `stock_code` 与当前计划匹配 → 形成**"计划 → 次日复盘"闭环**；
  复盘加载失败静默降级（不影响计划主流程），并在 `onActivated` 与 AI 对话结束后一起刷新

### 2.6 前端独立页「盘后复盘」（2026-09-24 二次补齐）

> §2.5 的卡片行补完后用户仍反馈：**"盘后复盘在哪看的？为什么我只在定时任务里看到能触发，但看不见展示"**。
> 实测确认卡片行是好的（无头浏览器验证 `.review-line` 渲染正常），但入口存在三个结构性缺陷：
> ① 一次只显示**当前选中那一只**（4 只持仓里只有 3 只有复盘，切到第 4 只整行消失）；
> ② 藏在卡片底部、12px 灰字，视觉权重极低；
> ③ 「定时任务」页读的是 `task_run_history`（只有日志与条数），**根本不含复盘内容**——用户在那里永远看不到展示。
>
> 结论：卡片行**保留**（就地闭环），另加一个能"看全"的独立页面，并按用户要求与「盘前晨报」一起进侧边栏。

- **新页面 `client/ui/src/pages/ReviewPage.vue`（路由 `/review`，侧边栏「盘后复盘」）**：
  - 复盘日切换（`/review/dates`）+「立即复盘」（`POST /review/run`，回显四态汇总后自动刷新）
  - **四态计数 chip 可点击筛选**（触及/偏离/未触及/无数据；0 条也保留，维持四态语义完整），并显式声明"规则化、不调用 LLM"
  - 明细表：代码/名称/结论徽标/摘要/建议/入库时间
  - **历史趋势**：逐日四态堆叠条 + 总数，点击日期直接切换
  - 空态给出引导（"定时任务 15:50 自动执行，也可点『立即复盘』"）而非白屏
- **点击明细行 → `/plans?code=XXX`**：`PlansPage.onActivated` 读取 `route.query.code` 直接落到选中态，
  使"复盘 → 计划"闭环可点击（该股即使已不在持仓里也能选中——`currentPlan` 取自 `plans` 而非 `positions`）
- `client/ui/src/api/reviews.ts` 增 `getReviewList()` / `getReviewDates()`；`types` 增 `ReviewDay` / `ReviewDateStat`
- `AppLayout` 的 `<KeepAlive :include>` 增 `'BriefPage', 'ReviewPage'`（页面用 `onActivated` 加载，不在 include 内不会被视为缓存页）
- 测试：`ReviewPage.test.ts` 10 例（渲染/筛选/清除/跳转/切日/立即复盘/失败/趋势/空态/异常）+ `PlansPage.test.ts` 增 `?code=` 用例

### 2.7 复盘对象收敛到「仍持有」的股票（2026-09-24）

> 用户反馈：**"我发现盘后的计划居然还出现了老股票的建议，我都已经清仓了"**。
> 实测 `_load_plans` 只按 `trade_plan.status='active'` 取复盘对象，而库内 7 条 active 里
> **4 条已清仓、1 条加仓过**（`executed`/`cancelled` 各 0 —— 状态机从未被使用），
> 于是复盘页里一半是"空账"。根因与修法见 spec 28 §2.5。

三层收敛：

1. **先作废**：`review_day` 的上游（任务 `_fn_plan_review` 与 `POST /review/run` 端点）
   先调用 `reconcile_plan_status()`，把持仓已偏离的计划置 `cancelled` 并写 `status_reason`
2. **再过滤**：`review_day(holdings=...)` → `_load_plans(..., holdings=...)` 只保留
   `volume > 0` 的股票；`holdings=None`（持仓不可知）→ **不过滤**，保持旧行为（纵深防御，不因接口抖动清空复盘）
3. **清旧账**：`save_reviews` 按 `(review_date, stock_code)` 幂等，**计划作废后上一次跑留下的旧行会永久残留**
   （实测 5 行仍在页面上显示已清仓股票）→ 新增 `prune_reviews(day, keep_codes)`：
   **有复盘对象时该日即权威快照**（删掉不在本次集合里的行）；**一只都没复盘到时保守不动**
   （可能是持仓/计划接口异常，不该顺手抹掉历史）。返回值新增 `pruned` 计数

实测效果：`reviewed 7→2`、`saved=2`、`pruned=5`、`by_verdict {triggered:5,deviation:1,not_triggered:1} → {triggered:1,not_triggered:1}`，
复盘页只剩 `600756.SH 浪潮软件`、`002409.SZ 雅克科技` 两只仍持仓的股票。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `review_plan` 四态判定正确：触及止盈/止损、未触及、偏离（涨幅与跌幅两侧）、无数据
- [x] 条件判定用 **high/low** 而非收盘（above 型看 high、below 型看 low），有专门测试
- [x] **复用 `plan_monitor.parse_plan_triggers`**（源码断言：不重复实现解析）
- [x] `reasons_json` 结构完整且 `summary` 含方向与幅度
- [x] `review_day`：取 active 计划、按 verdict 分组计数、无计划时 `reviewed=0` 且不报错
- [x] `save_reviews` **幂等**：同一 `(review_date, stock_code)` 重复跑不产生重复行（先删后插）
- [x] `recent_reviews` 按时间倒序；`review_context_for_ai` 无数据返回 `""`
- [x] 定时任务：`TASKS` 含 `plan_review`（15:50）且 `NON_COLLECTOR_TASKS` 含之（不进新鲜度矩阵）
- [x] AI 注入：`_build_system_prompt_with_skills` 在有复盘时包含【最近复盘】，异常时不抛
- [x] API 两端点 200 + 结构
- [x] **API 四端点**（新增 `/list`、`/dates`）：结构正确、非法 `verdict` 返回 400、且都在 `create_app` 中注册
- [x] `list_reviews` 筛选后 `by_verdict`/`total` 仍为全量（不随筛选缩水）；空库/异常返回空结构不抛
- [x] `review_dates` 倒序 + 四态计数；空库/异常返回 `[]`
- [x] **独立页面**：`/review` 渲染四态计数、明细、历史趋势、空态引导；点明细行跳 `/plans?code=`；10 例页面测试
- [x] **侧边栏**：`盘前晨报`/`盘后复盘` 两项紧跟「交易计划」，点击分别跳 `/brief`、`/review`（Sidebar 测试断言）
- [x] 真实环境实测：对 7 条 active 计划跑通并入库，重复跑行数不增
- [x] **复盘对象只含仍持仓的股票（§2.7）**：`holdings` 过滤生效、`None` 时不过滤、`volume=0` 视为不持有（6 例）
- [x] **旧复盘行不残留**：有复盘对象时该日收敛为权威快照、空集合时保守不动、异常不阻断（5 例）
- [x] 复盘前先收敛计划：任务 `_fn_plan_review` 与 `POST /review/run` 均返回 `plans_cancelled`（3 例）
- [x] **前端入口**：交易计划页「操作建议」卡展示该股最近复盘（verdict 徽标 + 摘要 + 建议），5 例组件测试 + 2 例页面集成测试
- [x] **数据前置条件实测（2026-09-24）**：修复日K占位数据（spec 18 §2.1.1）后，7 条计划产出的 `by_verdict` 由
      `{triggered:3, not_triggered:4}`（涨跌幅全 +0.00%，`deviation` 结构性无法产生）变为
      `{triggered:5, deviation:1, not_triggered:1}`，涨跌幅恢复真实（-4.60% / -3.41% / -3.11% / …）
- [x] 文档已同步（spec 索引 + 报告 §9 状态）

## 4. 风险与前置依赖

- **前置依赖**：`trade_plan`（22/28）、`plan_monitor.parse_plan_triggers`（29）、`trade_stock_daily`（18）、`plan_reviews` 表（已存在，0 行）、`data_inventory`（47）、`chat_api`（48）
- **风险等级**：中
- **主要风险**：① 计划条件是**自然语言**，解析本就是近似 → 结论必须标注依据（`reasons_json` 原文 + 实际价），且 `verdict` 只描述"是否触及"，不评判策略优劣；② 幂等重跑写脏数据 → 先删后插 + 测试锁住；③ 注入上下文变长影响 prompt 体积（spec 48 刚优化过）→ 摘要**限 5 条 / 单行 60 字**
- **缓解措施**：查询函数可注入（纯函数化）；无数据/解析失败一律降级而非抛
- **预计工作量**：1.5 人天

## 5. 实现锚点

- 实现：`client/services/plan_review.py`（`review_plan` / `review_day` / `save_reviews` / `recent_reviews` / `review_context_for_ai`）
- 任务：`task_registry.py`（第 9 个任务 `plan_review` 15:50）+ `task_scheduler.CRON_JOBS` + `data_inventory.NON_COLLECTOR_TASKS`
- API：`client/app/review_api.py`（`POST /review/run`、`GET /review/recent`）+ `server.py`
- 注入：`client/app/chat_api.py::_append_review_context`（由 `_build_system_prompt_with_skills` 调用）
- 测试：`tests/test_plan_review.py`（31 例）+ `test_plan_monitor.py` 新增 2 例回归

### 实测证据（2026-09-23）

**真实数据**（7 条 active 计划）：复盘 7 条、**入库 7 行**（`plan_reviews` 此前 **0 行**）、
分布 `{triggered: 3, not_triggered: 4}`；**幂等**：重复跑 7 行 → 7 行。
AI 上下文摘要示例：
```
【最近复盘】2026-09-23：触及 3 / 未触及 4
- 002292.SZ 奥飞娱乐：触及 止盈、止盈（收 9.13，+0.00%） → 建议 执行计划
```

### 落地中发现并修复的**两个真实缺陷（都在 spec 29 价格触发监控里）**

**① 真实计划的条件**解析不出**（监控对真实计划是"盲"的）**：
实测 `trade_plan.plan_json` 是 `{take_profit: [{condition, action}], stop_loss: [...]}`，
措辞为「**反抽至**31.5-32.5」「**低开破**30.3」——而 `_ABOVE_WORDS/_BELOW_WORDS`
里**没有**这两个词 → `parse_plan_triggers` 返回 **0 个条件** →
**盘中价格触发监控（29-SPEC）对这些计划永远不会告警**。
已补充 `反抽至/反抽到/反弹到/涨到/拉至/冲至/上摸/上行至` 与 `低开破/开盘破/有效破/下破位`，
并补回归测试锁定真实措辞。语义含糊的「反抽不过32.5回落」**不强解**（避免误报）。

**② 高价股的触发条件被静默丢弃**：`MAX_PRICE` 原为 **1000.0** →
贵州茅台（约 1500 元）的「跌破 1500 止损」被判为"不合理数字"丢弃，**监控对高价股是哑的**。
已提到 **3000.0**（A 股历史最高约 2600 元），同时保留对 8888/15000 这类非价格数字的过滤（有测试）。

### 流程教训：**代码写了但没接线**（由端到端核对发现）

`client/app/review_api.py` 与 blueprint 都写好了、单文件测试全绿，但 `server.py::create_app()`
**漏了注册** → 真实服务上 `/api/local/review/*` 返回 404/405。原因：测试用的是自建 Flask app
（`register_blueprint` 自己调），真实装配从未被断言。
已补测试 `test_蓝图已在create_app注册`（断言 `create_app()` 的 `url_map` 含两个新端点），
把"写完 API 却忘记接线"这类错误变成 CI 可捕获的错误。

> 注：复盘里的"当日涨跌"来自 `trade_stock_daily`，因此**同样受 54-SPEC 发现的
> "09-22 与 09-23 收盘价重复"数据问题影响**（多条显示 +0.00%）。
> **2026-09-24 已定位并修复**：根因是 QMT 占位数据（四价相等、量额全 0）被当真实行情入库
> （日K批量路径缺 `download_history` 预下载），见 **spec 18 §2.1.1**；修复后同一批计划
> 的 `by_verdict` 由 `{triggered:3, not_triggered:4}` 变为 `{triggered:5, deviation:1, not_triggered:1}`，
> 涨跌幅恢复真实值（-4.60% / -3.41% / -3.11% …），`deviation` 态**首次可产生**。

- 实现：`client/services/plan_review.py`
- 任务：`task_registry.py`（第 9 个任务）+ `task_scheduler.CRON_JOBS` + `data_inventory.NON_COLLECTOR_TASKS`
- API：`client/app/review_api.py` + `server.py` 注册
- 注入：`client/app/chat_api.py::_build_system_prompt_with_skills`
- 前端：`client/ui/src/api/reviews.ts` + `client/ui/src/components/plans/PlanReviewLine.vue` + `PlansPage.vue`
- 测试：`tests/test_plan_review.py`、`client/ui/src/components/plans/__tests__/PlanReviewLine.test.ts`（5 例）、`client/ui/src/pages/__tests__/PlansPage.test.ts`（+2 例）

## 6. 兼容性影响

- **新增**：`client.services.plan_review`、`/api/local/review/*`（4 端点）、第 9 个定时任务、system prompt 追加块、交易计划页「最近复盘」行、侧边栏「盘后复盘」独立页 `/review`
- **不改动**：`plan_monitor`（只复用其解析）、`trade_plan` 状态机、spec 47 看板
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §9；明确"规则化 verdict、不用 LLM 评判"，并把计划条件解析复用为单一真源） | - |
| 2026-09-24 | **补前端入口**：此前只有 AI prompt 注入、前端零调用（用户看不到复盘）；新增 `api/reviews.ts` + `PlanReviewLine.vue`（verdict 徽标/摘要/建议），在「操作建议」卡内按 `stock_code` 贴回对应计划，形成"计划 → 次日复盘"闭环；+7 例前端测试。**顺带定位复盘全 +0.00% 的真因并修复**（日K占位数据，spec 18 §2.1.1），复盘 `by_verdict` 恢复真实分布且 `deviation` 态首次产生 | - |
| 2026-09-24 | **独立页（§2.6）**：用户复问"在哪看的/定时任务里只看到能触发看不见展示"→ 实测卡片行正常但入口过深、一次只见一只、定时任务页只存日志；新增 `/review` 页（日期切换 + 四态筛选 + 明细 + 历史趋势 + 立即复盘）与 `/api/local/review/list|dates`，明细行跳 `/plans?code=` 打通闭环；`PlanReviewLine` 卡片行保留 | - |
| 2026-09-24 | **复盘对象收敛到"仍持有"的股票（§2.7）**：用户反馈"盘后的计划居然还出现了老股票的建议，我都已经清仓了"——`_load_plans` 只按 `status='active'` 取对象，而 7 条 active 里 4 条已清仓、1 条加仓过（状态机从未被使用）。现 ① 复盘前先跑 `reconcile_plan_status()`（spec 28 §2.5）把偏离计划作废 ② `review_day(holdings=...)` / `_load_plans(..., holdings=...)` 加持仓过滤（`None`＝不可知则不过滤）③ 新增 `prune_reviews()`：`save_reviews` 是按 (date, code) 幂等的，作废计划的**旧行会永久残留**（实测 5 行），故有复盘对象时该日即为权威快照（空集合时保守不动）。实跑 `reviewed 7→2`、`pruned=5`、`by_verdict {triggered:5,deviation:1,not_triggered:1} → {triggered:1,not_triggered:1}` | 用户反馈："清仓或者加仓改计划应该自动作废才对，因为已经偏离实际了" |
| 2026-09-24 | **降级为复盘第三层（被 61-SPEC 重构）**：用户反馈"当前的计划复盘对我完全没有帮助"。诊断：本文档只回答"计划位有没有被碰到"，是**计划合规审计**而非行情复盘。61-SPEC 补第一层（大盘）+ 第二层（板块）与第三层（个股日K×分时）；本文档的 `review_plan` 被 Phase 2 直接复用为个股层的 `plan_verdict`（**仍是单一真源**），`plan_reviews` 表与四态明细/趋势页保留、视觉降到市场与个股之下 | 用户反馈："当前的计划复盘对我完全没有帮助"；`implemented (已实现)/61-盘后复盘三层重构SPEC.md` |
