# 28-交易计划持续生效整改 SPEC

- **状态**：implemented（2026-08-23 落地）
- **领域（feature-domain）**：execution / ai-agent
- **更新于**：2026-12-21
- **负责人**：QTrader

> 当前存储补充：每股查询仍只返回最近一份记录；新版保存另外保留确认版本和有效区间，见 [107-SPEC](107-交易计划条件与提醒复盘一致性SPEC.md)。下文「不保留历史」描述原实现，旧数据不补造版本。自动作废只对本次核对所见的版本生效，`cancelled_count` 只统计实际作废（预演除外）。

## 1. 背景 / 目标

### 1.1 现状缺陷（用户反馈 + 实证）

当前 `trade_plan` 把"交易计划"按**当日快照**建模：

- 唯一键 `(plan_date, stock_code)`，生成/落库一律写 `plan_date = date.today()`；
- 查询 `GET /api/local/plans` 缺省也只查当天（2026-08-23 已修过一次：缺省改查最近一次有计划的日期，属缓解措施，未解决语义问题）。

**实证**：数据库中真实存在 2026-08-19（2 条）、08-20（3 条）、08-21（1 条）的计划；8-23 当天 0 条 → 页面"暂无交易计划"。

**用户诉求**：交易计划应当是**持续有效的操作指引**（如"反弹到 X 减仓、跌破 Y 止损"），生成一次后指导后续操作，而不是只在生成当天显示、隔天消失、被迫重新生成。

### 1.2 已确认的决策（2026-08-23 与用户确认）

| 决策点 | 结论 |
|---|---|
| 有效性模型（2026-11-13 更新） | **确认后第 5 个实际交易日 15:00（北京时间）到期**；更新、执行或作废可提前结束 |
| 历史版本 | **不保留**，新计划直接覆盖旧计划（覆盖不可恢复，用户已知情） |
| 实施范围 | 每股保留最近一份计划；确认、查询、提醒、晨报与复盘使用同一有效期规则 |

### 1.3 目标

1. 每股保存最近一份计划：确认后跨日有效，收盘到期后保留原内容；
2. 计划生命周期：`active → executed / cancelled / expired`，重新确认后覆盖并回到 `active`；
3. `plan_date` 记录生成日期；`confirmed_at` 记录实际确认时间，`expires_at` 是有效期截止时间；
4. 对外查询完全兼容旧参数（`plan_date` 改为"按生成日期过滤"，语义降级但可用）。

### 1.4 非目标

- 不做多版本历史留痕（用户确认不保留）；
- 不做触发条件自动执行/提醒（列入后续增强，见 §10）。

---

## 2. 概念模型与状态机

### 2.1 概念转变

```
旧模型：计划 = 当天快照（plan_date 决定可见性）
  ┌─────────────────────────────────────────────┐
  │  trade_plan (plan_date, stock_code) 唯一键   │
  │  生成日 D 写入 → 只 D 当天可见 → D+1 消失     │
  └─────────────────────────────────────────────┘

新模型：计划 = 每股一份"当前生效的操作指引"
  ┌─────────────────────────────────────────────┐
  │  trade_plan 每 stock_code 唯一一行（唯一键） │
  │  plan_date 仅记录"生成于"（展示用）          │
  │  status 决定生命周期：active/executed/cancelled/expired
  │  生成/更新 → 覆盖该行内容 + 回到 active      │
  └─────────────────────────────────────────────┘
```

### 2.2 状态机

```
                ┌─────────────┐
                │  (无计划)    │
                └──────┬──────┘
                       │ 生成/确认落库
                       ▼
                ┌─────────────┐
                │   active     │ ◄──────────┐
                │  （生效中）    │            │ 重新生成（任一状态下）
                └──┬───────┬──┘            │
      用户标记执行  │       │ 用户作废        │
                   ▼       ▼               │
           ┌──────────┐ ┌──────────┐       │
           │ executed │ │ cancelled│ ───────┘
           │（已执行）  │ │ （作废）   │
           └──────────┘ └──────────┘
```

规则（不变量）：

1. 每股最多一行（唯一键 `stock_code`）；
2. 当前生效 = `status='active'` 且当前时间严格早于 `expires_at`；
3. `executed` 已执行、`cancelled` 已作废、`expired` 已过期；均不算当前生效计划，保留数据库内容直到被覆盖；
4. **重新确认并落库 → 覆盖同一行，记录实际确认时间并重新计算期限，状态回到 `active`**；仅生成预览不影响旧计划。
5. 同日同股重复生成 = 覆盖同一行（防止任何"版本膨胀"）。
6. 到期时 `active → expired`；未确认新计划前，过期内容仅供回看。

### 2.3 计划有效期（2026-11-13 确认）

- 确认日不计入；从次日开始按实际交易日计数，第 5 个交易日北京时间 15:00 到期。交易日历覆盖不足则提示更新日历，不用工作日推算。预览确认卡的超时和已保存计划的到期互相独立。
- 旧库没有单独记录确认时间：仍生效的旧计划从原保存时间 `updated_at` 计算；已执行或已作废的旧记录用 `plan_date` 估算且保持原状态。迁移保留原内容和原时间戳。启动及收盘定时任务把到期的生效计划标为 `expired`。
- 查询、手动流转、持仓收敛、晨报、盘中监控和通达信计划标的过滤均检查有效期。复盘只选对应日收盘前已确认且该日曾生效的计划；到期当日可复盘，到期后的交易日不再使用。

### 2.5 持仓偏离 → 自动作废（2026-09-24 新增）

> **触发这条契约的真实事故**：用户反馈"盘后的计划居然还出现了老股票的建议，我都已经清仓了"。
> 实测 `trade_plan` 7 行 **全是 `active`（executed/cancelled 各 0）** —— 状态机只能靠用户手动点
> 「标记已执行 / 作废」，实际从未被使用。于是 4 只已清仓 + 1 只加仓过的股票，它们的"僵尸计划"
> 仍在被当作生效计划消费：**盘后复盘复盘了已清仓股票**、**盘中监控会对无仓位的股票弹「触及止损」**、
> **晨报把已清仓股票列进"生效中的持仓计划"**。

用户口径（原话）：**"清仓或者加仓改计划应该自动作废才对，因为已经偏离实际了"**。

契约：

| 项 | 规则 |
|---|---|
| 计划前提 | 生成计划时的持仓量 `trade_plan.volume` |
| 偏离判定 | **清仓**（当前无该股或 volume=0）/ **加仓** / **减仓**（当前 volume ≠ 计划 volume）——**任一方向都算偏离** |
| 不比对的字段 | **`avg_price` 刻意不参与判定**：成本价会被除权除息摊薄，用它判定会误杀有效计划 |
| 无基线 | `volume` 为空的旧数据 → **不判定**（宁可放过，不凭猜测作废） |
| 动作 | `active` → `cancelled`，并写 `status_reason = "系统自动作废：持仓已清空（计划 600 股 → 0 股）"`（≤200 字），与用户手动流转的 `"用户手动作废"` 可区分 |
| **失败安全** | QMT 账户和持仓均须核验。摘要缺少清单、`positions_ok` 不可用、QMT 未声明 `positions_verified=true`、清单与数量冲突、证券或股数无效时返回 `skipped=True`，不查询待作废计划，也不改动计划。已核实的空仓可按清仓处理。旧计划缺少 `volume` 时即使真实清仓也跳过。 |
| 一致性 | 盘中和盘后统一证券代码，按证券累加真实分项数量。生成新计划还需要唯一的持仓成本依据，分项成本无法确定时提示用户核对。 |
| 账户切换 | 当前表每股唯一，没有账户归属字段。通过设置页更换资金账号或账户类型时，若尚有有效计划、待确认预览或进行中的计划任务，按 104 和 109 阻止本次切换。保留原计划状态和历史记录，不推断其他账户的归属。 |
| 幂等 | `WHERE status='active'`，重复跑不产生额外影响 |

实现锚点：

- `trade_plan.reconcile_plan_status(summary, query_fn, write_fn, dry_run)` → `{checked, cancelled[], kept, cancelled_count, skipped, reason, holdings}`
- `trade_plan.load_holdings()` → `{code: volume}` / **`None`＝不可知**（`{}`＝真空仓）
- `trade_plan.ensure_plan_schema()`：幂等补齐 `status_reason`、`confirmed_at`、`expires_at` 及旧计划期限。
- 触发点包括启动自检、盘后定时复盘和盘中监控。监控每轮读取持仓，自动核对写入间隔 300 秒，手动同步可立即核对。手动历史复盘根据当时的版本区间查询，不用当前持仓改写历史。
- 前端：**不加任何"已作废计划"入口**（用户 2026-09-24 明确要求："已自动作废的计划不要出现在我个股的计划页面，删了我不想看见"）——作废审计留在库内 `status_reason` 与任务日志里，不进个股计划页；`PlanItem.status_reason` 类型保留（`GET /plans?status=cancelled` 的接口契约字段）
- 测试见 `tests/test_plan_reconcile.py`、`tests/test_account_source_isolation.py`。覆盖持仓异常、真实空仓、跨账户失效与过期边界。

---

## 3. 数据模型设计

### 3.1 目标表结构（对现有 `trade_plan` 的增量变更）

```sql
-- 现状（简）：无 status / 唯一键 (plan_date, stock_code)
-- 目标：每股唯一 + 状态 + 更新时间
ALTER TABLE trade_plan
    DROP INDEX idx_plan_date_code,            -- 删旧唯一键
    ADD UNIQUE KEY idx_plan_code (stock_code), -- 每股一行
    ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'active'
        COMMENT '计划状态: active生效中/executed已执行/cancelled已作废',
    ADD COLUMN updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '最近更新(生成/状态变更)时间';
-- 保留 plan_date 但语义改为「生成日期」（展示用，不参与有效性）
```

字段语义变化：

| 字段 | 旧语义 | 新语义 |
|---|---|---|
| `plan_date` | 有效性 = 当天 | **生成日期**（仅展示"生成于 X"） |
| `(plan_date, stock_code)` 唯一键 | 同日同股幂等 | 删除，改每股唯一 |
| `status` | 无 | 生命周期状态（见 §2.2） |
| `updated_at` | 无 | 最近一次生成/状态变更时间（排序与审计用） |

> 若不希望改表结构（保守选项），可在现有唯一键 `(plan_date, stock_code)` 上直接实现"每股一行"：`save_plan` 先 `DELETE FROM trade_plan WHERE stock_code=?` 再 INSERT，并加 `status` 列——**推荐方案仍是改唯一键**，天然防并发重复行。

### 3.2 存量数据迁移（一次性）

迁移目标：现有 6 行 → 每股 1 行（取该股**最新日期**的一行，内容保留），其余删除；`status='active'`。

```sql
-- 备份先行
CREATE TABLE trade_plan_backup_20260823 LIKE trade_plan;
INSERT INTO trade_plan_backup_20260823 SELECT * FROM trade_plan;

-- 每股保留最新日期行
DELETE t1 FROM trade_plan t1
JOIN trade_plan t2 ON t1.stock_code = t2.stock_code AND t1.plan_date < t2.plan_date;
-- （同股同日重复行按 id 取大者保留，SQL 同理）

ALTER TABLE trade_plan
    DROP INDEX idx_plan_date_code,
    ADD UNIQUE KEY idx_plan_code (stock_code),
    ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'active', ...
```

迁移校验：迁移后 `SELECT stock_code, COUNT(*) FROM trade_plan GROUP BY stock_code` 全部 = 1；抽查每股 plan_date = 该股原最大日期；`trade_plan_backup_20260823` 行数 = 原 6 行。

回滚：备份表存在，可 TRUNCATE + 还原。

---

## 4. 服务层契约（`client/services/trade_plan.py`）

### 4.1 `save_plan(row)` — 覆盖式落库

```
输入：row（含 stock_code/action/confidence/reason/risk/plan_json...，无 plan_date 也可）
行为：
  1. 保留预览生成日期 plan_date，记录实际 confirmed_at，按实际交易日计算 expires_at
  2. 打开事务：
     a. check 该 stock_code 是否已有行
     b. 有 → UPDATE 全部业务字段及期限 + status='active'
     c. 无 → INSERT（status='active'）
  3. commit
幂等：同股任意次生成 = 同一行覆盖，行数恒 ≤ 1
```

SQL 草案（推荐单条 upsert，pymysql 无原生 ON DUPLICATE 带条件覆盖时可用两条兼容写法；有唯一键 `(stock_code)` 后可直接 `INSERT ... ON DUPLICATE KEY UPDATE` 全字段覆盖）：

```sql
INSERT INTO trade_plan
  (plan_date, stock_code, stock_name, volume, avg_price, last_price,
   market_value, profit_ratio, position_ratio, market_env_label,
   action, confidence, reason, risk, strategy_signals_json,
   snapshot_json, plan_json, confirmed_at, expires_at, status)
VALUES (%s, ... , 'active')
ON DUPLICATE KEY UPDATE
  plan_date=VALUES(plan_date), stock_name=VALUES(stock_name),
  volume=VALUES(volume), avg_price=VALUES(avg_price),
  last_price=VALUES(last_price), market_value=VALUES(market_value),
  profit_ratio=VALUES(profit_ratio), position_ratio=VALUES(position_ratio),
  market_env_label=VALUES(market_env_label), action=VALUES(action),
  confidence=VALUES(confidence), reason=VALUES(reason), risk=VALUES(risk),
  strategy_signals_json=VALUES(strategy_signals_json),
  snapshot_json=VALUES(snapshot_json), plan_json=VALUES(plan_json),
  confirmed_at=VALUES(confirmed_at), expires_at=VALUES(expires_at),
  status='active', status_reason=NULL;
```

### 4.2 `query_plans(...)` — 新查询语义

| 参数 | 新行为 |
|---|---|
| （缺省）或 `status=active` | `status='active' AND expires_at > 当前北京时间` |
| `status=executed` / `cancelled` / `expired` / `all` | 按状态筛选或返回全部；到期即显示 `expired`，不必等定时落库 |
| `plan_date=YYYY-MM-DD` | 按**生成日期**过滤（兼容旧调用；语义从"当日计划"降级为"该日生成/更新的计划"） |
| `limit` | 保留，默认 50 |

```sql
-- 缺省
SELECT * FROM trade_plan WHERE status='active' AND expires_at > %s
 ORDER BY updated_at DESC, created_at DESC LIMIT %s;
-- 显式日期（兼容路径）
SELECT * FROM trade_plan WHERE plan_date=%s
 ORDER BY created_at DESC LIMIT %s;
```

### 4.3 `set_plan_status(stock_code, status, *, plan_version_id, plan_id=None)`

```
输入为股票代码、目标状态 executed 或 cancelled、用户所见版本号及可选记录编号。
在确认新版本所用的同一行锁下，核对版本及已提交的记录编号，仅允许结束未到期的 active 计划。
状态和对应版本有效区间同事务提交。成功返回 True，无生效记录返回 False，版本冲突抛 PlanVersionConflict。
```

用户手动“标记已执行 / 作废”和持仓偏离自动核对共享事务。自动核对的计划已被替换时，该次核对计入未应用，不作废当前版本。

---

## 5. API 契约（`client/app/plans_api.py`）

| 端点 | 方法 | 变更 |
|---|---|---|
| `GET /api/local/plans` | GET | 缺省返回当前生效计划，支持 `?status=`、`?plan_date=`、`?limit=`。顶层 `account_revision` 标识本次查询的账户数据源轮次 |
| `GET /api/local/plans/<code>/status` | GET | （可选）读单股状态 |
| `POST /api/local/plans/<code>/status` | POST | 传 `status`（executed 或 cancelled）、所见 `plan_version_id` 和可选 `plan_id`（计划行的 `id`），成功返回 `data.stock_code` 和 `data.status` |
| `POST /api/local/plans/generate` | POST | 行为不变（生成即覆盖落库），响应多返回 `status: "active"`、`plan_date` |
| `GET `/api/local/plans/stock-plan`、`POST .../stock-plan/delete` | - | 不动（.md 文件读取为独立能力） |

错误语义：

- 列表在查询前后核对账户源轮次。重建期间、重建失败或跨轮次返回 503，`data=null`。前端只拼接相同轮次的列表、持仓和提醒。该字段不证明历史记录的账户归属。
- 手动操作缺少 `plan_version_id`、版本已变化或提供的 `plan_id` 不符时返回 409，`data.reason_code=plan_version_conflict`。客户端须刷新并由用户重新选择，不得自动向新计划重放请求。
- 页面显示的持仓、计划和告警须与同一账户数据源版本一致。冲突时重新读取当前计划，用户核对新版本后方可再次操作。
- 旧数据仅在显式提交 `plan_version_id: null` 且原行号 `plan_id` 相符、库中版本仍为空时允许操作。缺行号同样返回版本冲突。新版本复用同一行号时仍阻止旧请求。
- 查无记录或所见版本已到期、已结束返回 404。非法状态、非正整数编号（含布尔值、字符串和浮点数）返回 400。
- `plan_date` 非法格式 → 400（沿用现有限制）。

---

## 6. 前端设计（`client/ui/src/pages/PlansPage.vue` + `api/plans.ts` + `types`）

### 6.1 数据加载

- 计划页查询 `status=all`，只展示当前标的的生效或过期计划，仍隐藏已作废与已执行计划；
- 新增 `updatePlanStatus(code, status)` API 封装 `POST /plans/<code>/status`；
- `PlanItem` 支持 `expired` 状态与 `expires_at`。

### 6.2 卡片渲染

- 状态徽标：`active` 为绿色「生效中」，`expired` 为灰色「已过期」；显示到期时间。
- 日期文案：`生效中 · 生成于 2026-08-21`（**不催更新**；可附注"行情变化后建议重新生成"）；
- 操作按钮（仅 active 显示）：
  - 「标记已执行」→ `updatePlanStatus(code, 'executed')` → 刷新；
  - 「作废计划」→ `updatePlanStatus(code, 'cancelled')`（二次确认）→ 刷新；
- 空态文案：`暂无生效计划，点击「生成交易计划」开始`；
- 过期计划只供回看，不展示流转按钮、价格距离与现行计划 K 线标注。

### 6.3 生成流程联动（不改 Workflow 确认门）

- `doGenerate` / AI 对话落库后的刷新逻辑不变（watch `chatStore.streaming` 结束后 `loadPlans()`）；
- 工作流确认门（23-SPEC）落库出口 `save_plan` 已经切换为覆盖式 → 确认后该股立即显示新 active 计划，旧内容被覆盖（符合"不保留历史"决策）。

---

## 7. AI 工具 / 工作流联动

| 调用方 | 现状 | 整改后 |
|---|---|---|
| `tools/trade_tools.py::write_trade_plan` | 自行构造 row 含 `plan_date=today`，调 `save_plan` | 去掉 `plan_date` 手工构造（服务层统一生成），其余不变 |
| `tools/trade_tools.py::generate_trade_plan`（预览） | 只预览不落库 | 不变 |
| `services/trade_plan.py::generate_plans` | 逐股 analyze → `save_plan` | 不变（save_plan 内部改为覆盖式） |
| `workflow/trade_plan_flow.py` | 确认门 → `store.save(row)` → `save_plan` | 不变（同上游） |
| 提示词 | 无状态概念 | 可选：在 prompt 中注明"这是对当前生效计划的更新" |

`get_trade_plan` 仅返回生效计划的正文。单股按代码查最近一份记录，返回 `plan_status`：`active` 返回正文；`not_found`（无保存记录）、`expired`、`executed`、`cancelled` 返回 `data: null`，其中 `expired` 同时返回到期时间。列表只查生效计划，空列表正常。读取到实际确认版本时，对话正文显示版本号，单股查询的工具 Span 也保留同一版本；无版本号的旧记录不补造。数据库读取失败返回 `plan_db_read_failed`；用户可见信息不包含 SQL 异常细节，服务日志保留异常。普通对话走 `plan_read`，不发起生成或确认。

---

## 8. 实现锚点（implemented）

- 迁移：`demo/migrate_trade_plan_status.py`（备份表 `trade_plan_backup_20260823` + 去重 + 改键加字段 + 校验，幂等可重跑）
- 服务层：`client/services/trade_plan.py::save_plan`（每股唯一覆盖式 upsert，status 恒回 active）/ `query_plans`（缺省 status='active'；`plan_date` 按生成日期过滤；`status` 过滤）/ `set_plan_status`（active→executed/cancelled）
- API：`client/app/plans_api.py` — `GET /plans`（status/plan_date 参数及账户源轮次）、`POST /plans/<code>/status`（200/400/404/409）
- 前端：`client/ui/src/api/plans.ts::updatePlanStatus`、`client/ui/src/pages/PlansPage.vue`（状态徽标 +「生效中 · 生成于 X」+ 标记已执行/作废按钮）、`client/ui/src/types/index.ts::PlanItem.status`
- 测试：`tests/test_trade_plan.py`（30 用例：save_plan 覆盖式含 status、query 三路径 + 非法 status、set_plan_status 三态、API 200/400/404）；全量回归 987 passed / 7 skipped / 0 failed
- AI 工具（2026-10-20 补）：`client/tools/trade_tools.py::get_trade_plan` — 读 `trade_plan` 表的 active 计划（按代码或全部），`plan_json` 解析为结构化字段（目标仓位/止盈/止损/加仓）。供 kris-risk 计划审阅使用，替代已废弃的 Markdown 文件路径（`deprecated (废弃)/22` 方案）；测试见 `tests/test_trade_plan_tool.py`
  - 单股按代码和唯一键读取一行，区分没有保存记录和已有计划结束；列表仍在数据库中过滤生效状态。普通对话、Trace 和工具明细统一识别空结果与故障。
  - 独立回归：`tests/test_trade_plan_chat_regression.py`，覆盖生效、无记录、已过期和数据库读取失败。到期边界在 SQL 流转前验证。该组用例不参加原四题评测或基线对比。
- 计划输入扩展（2026-10-20 补）：`client/services/trade_plan.py::_collect_fundamentals` — 把研报（评级分布/一致预期）、财务（最近 4 期）、近期新闻（含情绪）补进 `_build_plan_prompt`，计划不再只看技术面；任一来源失败静默降级，不阻断生成。四个调用入口（预览工具、REST 工作流、对话工作流、generate_plans）自动受益；测试见 `tests/test_plan_prompt_fundamentals.py`
- 对话入口（2026-10-20 补）：`client/app/supervisor.py::plan_request_code` + `_run_plan_flow` — 用户明确要求「生成交易计划」时短路到固定工作流（复用 `trade_plan_flow.collect_preview_data`），**不派角色、不并行拉数据**，避免计划与数据采集赛跑；确认后仍走对话的 `write_trade_plan` 落库。测试见 `tests/test_plan_workflow_route.py`
- 文档：本文档、spec/README.md、tests/README.md

---

## 9. 验收标准

- [x] 表结构：`trade_plan` 唯一键 = `(stock_code)`，含 `status`/`updated_at`；6 条存量迁移后每股 1 行、最新日期、`active`；备份表存在（`trade_plan_backup_20260823`，6 行）
- [x] `save_plan`：同股连续生成行数恒 1、内容为最后一次、`status='active'`（真实库实测：覆盖式重新生成后 id 不变、confidence 更新、回 active）
- [x] `query_plans()` 缺省返回全部 active，**跨日（plan_date=2026-08-21 等历史日期）仍可见**（真实库 3 条）
- [x] `query_plans("2026-08-20")` 兼容路径可用（按生成日期过滤，返回 2 条）
- [x] `set_plan_status` 按所见版本完成 active→executed、active→cancelled。并发替换后，旧页面既不能执行也不能作废新版本。历史无版本记录须核对原行号。隔离验证见 `tests/test_trade_plan.py`。
- [x] 状态流转：executed 后重新生成 → 同一行回 active、`plan_date=今天`（真实 API 全链路 8 项 ALL PASS）
- [x] 前端：状态徽标「生效中」+「生成于 X」+ 标记已执行/作废按钮；无 console 错误（无头浏览器验证）
- [x] 工作流确认门落库经同一 `save_plan` → 覆盖式语义自动生效
- [x] pytest：`test_trade_plan.py` 30 用例全绿（18→30：查询三路径 + 非法 status + set_plan_status 三态 + API 200/400/404 + save_plan status 断言）；全量回归无新增红
- [x] 文档同步：本文档状态 implemented、spec/README.md 索引更新、tests/README.md 变更日志

---

## 10. 后续增强（本整改不含，按需立项）

1. **持仓联动自动作废**：生成/加载时检测该股已无持仓 → 自动 `executed`（或提示作废）；
2. **触发条件提醒**：按 `plan_json` 中 take_profit/stop_loss/add_plan 的价格条件，行情到达时提醒"计划触发点临近/已触发"；
3. **计划模板**：允许用户固定部分条件（如止损永远 -8%），生成时由 LLM 遵循模板；
4. **批量操作**：多股计划一键全部标记已执行/作废。

---

## 11. 风险与前置依赖

- **前置依赖**：现有 `trade_plan` 表、`save_plan`/`query_plans`、`plans_api`、`PlansPage.vue`、`write_trade_plan`、`trade_plan_flow`；全部已存在，无新依赖。
- **风险等级**：中
- **主要风险**：
  1. **改唯一键需停写窗口**：ALTER TABLE 在建索引/改键期间 MySQL 会锁表；本项目为本地单服务，可接受，但迁移脚本需在服务停止时执行；
  2. **覆盖不可恢复**：用户确认不保留历史；实施后旧内容被覆盖即永久丢失（迁移脚本会先备份一次，作为最后防线）；
  3. **旧调用兼容**：`?plan_date=` 语义从"当日计划"变为"该日生成"，若存在依赖"当天计划"的外部调用需同步确认（当前仅 PlansPage 使用，无其他消费者）；
  4. **并发覆盖**：唯一键 `(stock_code)` 下，事务内 UPDATE 先行避免双插冲突（on duplicate key 处理兜底）。
- **缓解措施**：迁移前备份表 + 迁移后行数校验；`ON DUPLICATE KEY UPDATE` 兜底并发；全量回归 + 浏览器验证。
- **预计工作量**：1 人天（后端 0.4 / 迁移 0.2 / 前端 0.3 / 测试文档 0.1）。

---

## 12. 兼容性影响

- **公共 API**：`GET /api/local/plans` 缺省语义变化（当日→active），参数向后兼容；新增 `POST /plans/<code>/status`（纯新增）；
- **表**：`trade_plan` 唯一键与列变更，无其他表引用该键；2026-09-24 增量加列 `status_reason VARCHAR(200) NULL`（幂等自愈，旧行 NULL 不影响）；
- **AI 工具**：无签名变化；
- **弃用**：`plan_date` 作为"有效性"的语义废弃（字段保留为生成日期）；不保留历史版本为既定取舍，不做迁移路径；
- **行为变化（2026-09-24）**：`status='active'` 不再等价于"用户认可的计划"，而是"**与当前持仓一致**的计划"；清仓/加减仓后计划会被系统自动置为 `cancelled`（原因见 `status_reason`）。下游消费方（复盘/监控/晨报）因此不再需要各自判持仓。

---

## 13. 实施路径（P0–P3 已于 2026-08-23 全部完成）

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 迁移 | 备份表 → 清理重复行 → 改唯一键/加字段 → 校验（服务停止窗口） | §9 第 1 条 |
| P1 后端 | `save_plan` 覆盖式 / `query_plans` 新语义 / `set_plan_status` / plans_api 新端点 | §9 第 2~6 条；pytest 更新 |
| P2 前端 | plans.ts / types / PlansPage 徽标+按钮+文案 | §9 第 7~8 条；vite build + 浏览器验证 |
| P3 文档 | 本 spec → implemented、README 索引、tests/README | §9 最后一条 |

> 落地记录：迁移脚本 `demo/migrate_trade_plan_status.py`；后端单测 30 用例全绿；真实库/接口 8 项流转验证 ALL PASS；前端构建 + 无头浏览器验证通过。

---

## 14. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-23 | 初稿：详细设计（一直有效直到更新/执行/作废；不保留历史；查询缺省=active；状态机+迁移+API+前端+测试验收），用户确认后仅出文档，未实施 | 用户反馈：计划隔天消失，应为持续有效的操作指引 |
| 2026-08-23 | **落地实施（P0–P3）**：迁移脚本改键 (stock_code) + status/updated_at（备份表留档）；`save_plan` 覆盖式 upsert / `query_plans` 缺省 active / 新增 `set_plan_status` + `POST /plans/<code>/status`；前端状态徽标与操作按钮；测试 18→30 全绿；真实库 API 8 项验证 ALL PASS | 用户确认实施 |
| 2026-09-24 | **持仓偏离自动作废（§2.5 新增）**：用户反馈"盘后计划里出现了我已清仓的老股票"——实测 7 条 active 计划 **executed/cancelled 各 0**（状态机从未被使用），其中 4 条已清仓、1 条加仓后仍挂 active。新增 `reconcile_plan_status()`（清仓/加仓/减仓 → 自动置 cancelled 并写 `status_reason`；**持仓接口不可用时一条都不动**）+ 新增 `status_reason` 列 + 4 个触发点（启动 / 盘后复盘任务与端点 / 盘前晨报任务 / 盘中监控 300s 节流）+ 三处读取口径持仓过滤；**前端零入口**（作废计划不进个股计划页，见 §2.5） | 用户反馈："清仓或者加仓改计划应该自动作废才对，因为已经偏离实际了" |
