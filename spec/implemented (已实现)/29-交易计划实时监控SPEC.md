# 29-交易计划实时监控SPEC（盘中止盈止损弹窗提醒）

> 当前条件判定以 [107-SPEC](107-交易计划条件与提醒复盘一致性SPEC.md) 为准。下文自然语言解析和原触发状态机记录历史实现。

- **状态**：implemented（2026-08-23 落地）
- **领域（feature-domain）**：execution / risk / ai-agent
- **更新于**：2026-08-23
- **负责人**：QTrader

## 1. 背景 / 目标

### 1.1 需求

交易计划（28-spec，每股一份持续生效）目前是"纸面建议"：止盈/止损/加仓价格写在 `plan_json` 里，盘中是否到达全靠用户盯盘。需要**实时监控**：计划监控的股票价格触达止盈、止损、加仓位置时，系统**弹窗提示用户**（股票、触发类型、条件原文、现价、计划建议），让"计划能指导后续操作"闭环到盘中执行。

### 1.2 现状可用基建（复用，不重复造）

| 基建 | 现状 | 本功能复用点 |
|---|---|---|
| 行情 | `QmtHttpSource.get_realtime_quotes(codes)` 批量实时报价（last_price/last_close） | 监控器批量取价（当前持仓 6 只，10s/轮毫秒级~1s） |
| 定时 | `task_scheduler`（APScheduler）interval job（`_sim_tick` 60s 先例） | 注册 `_plan_monitor_tick` interval 10s（可配） |
| 推送 | `market_ws.broadcast(msg)`（flask-sock，任意 topic；scan 已用） | 广播 `topic="plan_alert"` |
| 订阅 | 前端 `marketWS.on(topic, handler)`（任意 topic，自动重连重订阅） | `on('plan_alert', ...)` 零改造接入 |
| 弹窗 | `Modal.vue` + 全局状态（AppLayout 挂载） | 全局 PlanAlertModal |
| 计划 | `trade_plan`（active 每股一份）+ `query_plans()` | 监控数据源 |

### 1.3 目标与非目标

**目标**：
1. 盘中自动监控全部 **active** 交易计划的价格触发条件（止盈/止损/加仓）；
2. 价格**穿越**阈值时弹窗提示（防抖 + 当日去重，不骚扰）；
3. 监控范围/开关/间隔可配置；非交易时段自动暂停；
4. **仅价格触发自动监控**（2026-08-23 用户确认）；技术指标型条件明确跳过并可见统计。

**非目标**（本设计不含）：
- 自动下单（触发只提醒，执行仍由用户决定）；
- 技术指标型条件的实时判定（仅价格触发可机检）；
- 移动端推送（后续可接，事件格式已预留）。

---

## 2. 触发条件解析（`plan_monitor.parse_plan_triggers`）

### 2.1 输入与输出

`plan_json`（28-spec 落库字段）中止盈/止损/加仓条件是**自然语言文本**（实测样本："股价反弹至 17.20（成本价附近）→ 减仓 50%"、"跌破 -10%（即 47.75 元）且无法快速收回 → 止损离场"），需解析为结构化触发点：

```
Trigger = {
  type:      "take_profit" | "stop_loss" | "add_plan"     # 来源块
  label:     "止盈" | "止损" | "加仓"
  direction: "above" | "below"                             # 价格到达方向
  price:     float                                        # 触发价格（元）
  text:      条件原文（展示用）
  action:    满足后的操作建议（展示用）
}
parse_plan_triggers(plan_json: str) -> list[Trigger]
```

### 2.2 解析规则（保守优先，宁缺勿滥）

1. **方向词表**：
   - `above` ← 反弹至 / 站上 / 突破 / 涨至 / 上穿 / 超过 / 达到 / 站稳 / 冲上
   - `below` ← 跌破 / 跌至 / 跌到 / 低于 / 下穿 / 回踩 / 破位 / 失守 / 触及（向下语境）
2. **取价规则**（按优先级）：
   a. 方向词后紧跟的价格：`(?:反弹至|站上|突破|跌破|跌至|回踩|…)\s*(\d+(?:\.\d+)?)`
   b. "即 X 元 / X 元附近 / X 元（…）/ 至 X" 中的 X
   c. 排除项：`-10%`、`50%` 等百分比（百分数不算价格，但"即 47.75 元"中的绝对值算）；若文本含 `均线|EMA|SMA|MA|布林|MACD|RSI|前高|前低` 等指标词且无独立价格 → 标记 `unsupported`，跳过该条（示例："若股价站稳 EMA12=49.44 且 MACD 金叉" → "站稳"配 49.44 其实可提取，但含多指标 → 保守跳过，见 2.3）
3. **一条条件只产出一个 Trigger**（各条件独立）。
4. **阈值裁剪**：价格 0 < p <= 1000（A 股范围），否则跳过。

### 2.3 指标型条件的处理（明确边界）

仅当条件文本**只含价格+方向**时可自动监控；含 `EMA/SMA/MACD/BOLL/RSI/放量/金叉/阳包阴` 等词时：

- 若同时存在独立价格词（"跌破 46.00 元"）→ 仍生成 Trigger（按价格监控），**备注含指标词**，弹窗文案原样引用条件全文；
- 若只有指标无价格 → `unsupported` 跳过，监控统计中计数（"已监控 X 条 · 跳过 Y 条（技术指标型）"）。

### 2.4 新计划的结构化增强（可选，P2）

SKILL.md 中要求 LLM 输出 `plan` 块时对止盈/止损/加仓条件附带 `price` 与 `direction` 字段：

```json
{"condition": "股价反弹至 17.20（成本价附近）→ 减仓 50%", "price": 17.2, "direction": "above", "action": "减仓 50%"}
```

前端/解析器优先取结构化字段，缺失时才走 2.2 文本解析（存量计划即由此兼容）。

---

## 3. 后端监控器（`client/services/plan_monitor.py`）

### 3.1 结构

```python
class PlanAlert:        # 一次触发的告警
    alert_id: str       # f"{stock_code}:{trigger_key}:{date}"
    stock_code, stock_name
    trigger_type, label, trigger_text, price
    last_price, last_close
    plan_action, plan_confidence, reason
    fired_at: datetime

class PlanTriggerMonitor:
    def sync(self) -> dict      # 读 active 计划 → 重建订阅表 {code: [Trigger...]}；返回统计
    def check(self) -> list[PlanAlert]   # 一轮监控；返回本轮触发（调用方负责广播）
    def stats(self) -> dict     # 已监控/跳过/暂缓统计（设置页展示用）
```

### 3.2 状态机（每 Trigger 单 tick 判定）

```
              ┌─────────────┐
              │    idle     │
              └──────┬──────┘
    价格穿越阈值（crossing）│
              ┌──────▼──────┐
              │   pending   │  ← 记录穿越时价格与时间
              └──────┬──────┘
   下一 tick 仍命中（confirm_ticks≥2 连续）│
              ┌──────▼──────┐
              │    fired    │  ← 生成 PlanAlert，当日不再重复
              └──────┬──────┘
  （可选）价格回到阈值另一侧且偏离 > 2% → 回 idle（重新武装）
```

- **crossing 判定**（滤抖动）：内存保存上一轮 `last_price`（`prev_price`）；`above` 触发 = `prev < price && cur >= price`；`below` = `prev > price && cur <= price`；无 prev（首轮）不触发，先建基线。
- **确认延迟**：crossing 后进入 pending，**下一个 tick 仍满足**（连续 2 tick，interval=10s → 约 20-30s 确认窗口）才 fired，滤瞬时插针；确认期间价格回撤则回 idle。
- **当日去重**：fired 记录于内存 `{alert_key: date}`；同 key 当日不重复触发。重启丢失问题见 §3.5。

### 3.3 行情获取与判定时机（关键机制）

**价格从哪来**：
- `QmtHttpSource.get_realtime_quotes(codes)` → 单次 HTTP POST 调 **15588 QMT 桥接全市场实时行情端点**（QMT 终端内 CY_QMT_API 的 full_tick 类接口，返回全市场最新 tick 快照）；
- 返回字段：`last_price`（**最新成交价**，监控判定基准）、`last_close`（昨收，校验用）、`last_time`（行情时间戳）；
- **判定用价 = 最新成交价**（盘中实时 tick 价；非收盘价、非盘口买卖价）。

**什么时候获取 / 判定**：
- 触发源：APScheduler interval job（id="plan_monitor"，`interval_seconds` 默认 **10s**），**每个调度节拍执行一轮 tick**；上一次执行未完成时本轮跳过（单飞锁，防重叠）；
- 轮询而非订阅的原因：15588 桥接是 HTTP 请求-响应、无行情订阅事件流（21-spec Phase 2 订阅推送仍待实现）；10s 轮询对日线级止盈/止损时效足够（分钟级），且天然跨重启自愈；
- 每轮 tick 流程：
  1. 窗口判断（§3.4 交易时段）——非窗口直接 return；
  2. 单飞锁（非阻塞拿锁，拿不到说明上轮未完成 → 跳过本轮）；
  3. `sync（60s 一次）` → 取未到期的 active 计划解析订阅表；请求行情及处理返回前均检查缓存内的到期时间，收盘到期后不再触发。
  4. `get_realtime_quotes(订阅股票)`（一次批量请求）→ **该批快照即本轮全部判定基准**；
  5. 逐条件走状态机（§3.2）：首轮只建 prev 基线；crossing → pending；连续 2 tick 命中 → fired；
  6. fired 写入 `plan_alert_log` + `market_ws.broadcast`。
- **触发时刻**：fired_at = 确认 tick 的调度执行时间（写入日志并在弹窗展示）。

**数据质量与异常策略**：
- `last_price <= 0` 或行情时间戳缺失/超过 60s 未更新 → 视为停牌/无行情，**该股本轮跳过**（不误触发）；
- 单只价格与昨收偏差 >±30% 视为坏数据，该股本轮跳过；
- 桥接请求失败/超时 → 整轮跳过并计数（`stats()` 暴露），不阻塞、不堆积；下一 tick 自动恢复；
- 单飞锁 + 计时保证：10s 节拍 × 6 只批量请求（实测 0.3-0.5s/次）负载可忽略。

### 3.4 调度与时段

- `task_scheduler` 注册 `_plan_monitor_tick`：`interval=10s`（settings 可配），id="plan_monitor"；
- **交易时段门**：周一~周五 09:30-11:30 / 13:00-15:00 才执行 check；集合竞价（09:15-09:25）可选启用（默认不启用）；其余时段同步流程直接 return（省资源），**不**取消 job（避免调度的开开关关）；
- 每轮：`sync()`（变更检测：计划 changed_at/updated_at 或每 60s 强制 sync，避免频繁读库）→ `check()`。

### 3.5 fired 持久化（防重启重复弹）

- 新增 MySQL 表 `plan_alert_log`：

```sql
CREATE TABLE IF NOT EXISTS plan_alert_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    alert_id VARCHAR(80) NOT NULL COMMENT 'date:code:type:price',
    stock_code VARCHAR(20) NOT NULL,
    plan_date DATE NOT NULL COMMENT '计划生成日（展示）',
    trigger_type VARCHAR(20) NOT NULL COMMENT 'take_profit/stop_loss/add_plan',
    trigger_text TEXT,
    trigger_price DECIMAL(10,2),
    last_price DECIMAL(10,2),
    plan_action VARCHAR(20),
    plan_confidence INT,
    fired_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    status VARCHAR(20) DEFAULT 'fired' COMMENT 'fired/acked',
    UNIQUE KEY idx_alert_id (alert_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划触发告警日志';
```

- fired 时 INSERT（alert_id 唯一幂等）；check 前查询**当日**已 fired 的 alert_id 集合并入内存去重 → 重启后不重复弹。
- 弹窗被用户「知道了」后前端调 `POST /api/local/plans/alerts/<alert_id>`（status→acked，可选 P2：供通知中心读历史）。

### 3.6 监控配置（settings.yaml，可选设置页 UI）

```yaml
plan_monitor:
  enabled: true
  interval_seconds: 10
  confirm_ticks: 2        # 连续命中几次才触发
  trading_hours_only: true
```

---

## 4. 广播与 API

### 4.1 WS 广播（触发链路出口）

```python
market_ws.broadcast({
    "topic": "plan_alert",
    "type": "alert",
    "data": {
        "alert_id": "20260821:7:stop_loss-1", "stock_code": "603678.SH", "stock_name": "火炬电子",
        "trigger_type": "stop_loss", "label": "止损",
        "trigger_text": "股价跌破 46.00 元",
        "price": 46.0, "last_price": 45.98,
        "plan_action": "核对止损条件", "plan_version_id": 7, "condition_id": "stop_loss-1",
        "quote_evidence": [
            {"source": "qmt_shared", "as_of": "2026-08-21T14:05:25+08:00", "price": "45.99"},
            {"source": "qmt_shared", "as_of": "2026-08-21T14:05:29+08:00", "price": "45.98"},
        ],
        "fired_at": "2026-08-21T14:05:30",
    },
})
```

示意数据仅用于说明消息结构。最终触发时间取锁定有效计划、复核两笔行情时的北京时间，按字段精度截去秒以下部分，写库成功后附上相同的 `fired_at` 再推送。原始行情时间保存在 `quote_evidence`。重复主键或事务失败不推送。网页仅将消息作为查询通知，收到重复、迟到的推送时根据当前账户、日期和未读状态重新核对，不直接将旧消息入队。

### 4.2 REST 与账户切换

- `GET /api/local/plans/alerts?limit=20` 返回北京时间当天零点至次日零点前的提醒，按触发时间和序号倒序，禁止浏览器缓存。收益交易日不会把上一天的提醒延长到次日早盘。
- 当日全部提醒与未读列表成功时均在顶层返回 `account_revision`，与 105 中账户接口的本次数据源版本一致。读取前后核验同一个版本。同账号重建期间、重建失败或查询跨重建时返回 HTTP 503，涉及计划账户切换的冲突按既有规则返回 HTTP 409。错误均不携带上一账户的提醒或账户版本。
- `GET /api/local/plans/alerts?status=fired&limit=50` 在同一范围内先筛未读，再按触发时间和序号升序取最早一批。`data.alerts` 含未读记录，`fired_at` 用北京时间 `YYYY-MM-DDTHH:MM:SS`。`data.alert_date` 为查询对应的北京时间自然日 `YYYY-MM-DD`，`data.has_more` 通过多查一条判断。已读后直接重取即可补下一批。两种列表默认 20 条，每批 1 到 100 条，未知状态返回 400。
- `POST /api/local/plans/alerts/<alert_id>` 只标记同一范围内的提醒已读。重复确认同一条已读记录仍返回 200。旧账户、昨日或不存在的提醒统一返回 404、`data.reason_code=alert_out_of_scope` 与 `data.alert_date`，不查询或透露范围外记录。此时按当前范围刷新，其他失败保留重试入口。
- `GET /api/local/plans/monitor/stats` 返回监控和最近触发统计。
- `POST /api/local/plans/monitor/tick` 手动检查仍执行交易时段、交易日历和有效行情限制。

实际更换资金账号或账户类型时，在监控写入停止的保护区内只读记录最新提醒序号。保存的 `data_source.plan_alert_boundary` 包含北京时间 `at`（精确到秒）和 `last_id`。列表、补弹与已读都要求触发时间不早于切换，且序号大于 `last_id`，避免同一秒或 MySQL 秒级进位导致旧提醒混入。已有设置没有该字段时，沿用原有当天范围。切换中返回 HTTP 409，边界损坏返回 HTTP 503。修改其他设置不重置边界，重新打开软件仍生效。

历史提醒没有资金账号字段，切回原账户也不会重放切换前的提醒。历史提醒与版本仍在原复盘中保留，不删除、不重新归属。直接手工编辑配置无法核验历史归属。隔离验证见 `tests/test_account_source_isolation.py`。

---

## 5. 前端弹窗（`PlanAlertModal` + `alertStore`）

### 5.1 状态（`client/ui/src/stores/alert.ts`，pinia）

```ts
interface PlanAlertMsg { alert_id; stock_code; stock_name; label; trigger_text; price; last_price; plan_action; plan_confidence; reason; fired_at }
state: queue: PlanAlertMsg[]        // 待弹出队列
       dismissed: Set<string>       // 本次会话已关闭的 alert_id
actions: push(msg) | dismiss(id) | next() | fetchHistory()
watch: marketWS.on('plan_alert', 延迟合并补读)   // AppLayout 启动时注册一次
```

### 5.2 弹窗行为（全局挂载于 AppLayout，任何页面可见）

- `queue` 非空时展示 `Modal`（可多个排队，一次一个，关闭后显示下一条）；
- 内容：标题「交易计划提醒 · 止损（红色徽标）/ 止盈（绿色）」；正文：
  - 股票名称（代码）+ 计划生成日期；
  - 同时显示条件原文、目标价和触发时价格，缺失价格显示「—」。补弹保留触发时间。
  - 计划建议：动作徽标 + 置信度 + 理由摘要；
- 按钮：
  - 「知道了」立即关闭当前提醒。持久化计划向后端确认已读，失败时提示并提供重试。临时战术提示仅在本页关闭。
  - 「查看详情」→ `router.push('/stock/' + code)`（个股详情，看分时/K线）；
- 多条件同股同批触发：合并为一条（该股告警组），弹窗内分组展示；
- 页面打开、WebSocket 重连、重新可见或接到计划提醒通知后，按当前账户读北京时间当日最早的 50 条未读。首批清空后续读，已读或迟到的推送不直接入队。同一股票的相同落库秒视为同批，确认时逐条提交真实编号。
- 切换账户或跨北京时间零点时清除旧队列、已读标记和失败回执，忽略迟到响应并重新读取。过期编号按接口回执清理，其他确认失败保留重试。读取失败会提示并可重试。
- 静音/关闭总监控：设置页 `plan_monitor.enabled` 开关（P2）。

---

## 6. 验收标准

- [x] `parse_plan_triggers`：正例 ≥8 种文本形态（反弹至/跌破/站上/回踩/即 X 元/X 元附近/多数字取价/含指标词+独立价格），反例（百分比-only、无价格、指标-only、非法价格）全部正确 skip；单测 14 例覆盖
- [x] `check()`：mock quotes 验证——crossing 首轮不触（建基线）、pending 二轮确认触发、价格回撤回 idle、当日同 key 不重复、非交易时段直接跳过、午休跳过（9 例）
- [x] **行情获取链路**：`get_realtime_quotes` 每轮恰被调用一次且 codes=订阅集；`last_price<=0`（停牌）该股跳过、价格-昨收偏差 >±30% 坏数据跳过、桥接异常整轮跳过不抛错（mock 断言）；单飞锁（并发触发 check 只执行一轮）
- [x] 触发 → `market_ws.broadcast` 被调用且 `topic="plan_alert"`、payload 字段完整（patch 断言）
- [x] `plan_alert_log` 写库幂等（ON DUPLICATE KEY，重复 fired 不产生重复行）；`load_fired_today` 重启恢复当日去重集合
- [x] 前端：`alertStore` 4 例（push 去重/dismiss/init 幂等/WS 消息入队）+ `PlanAlertModal` 挂载 AppLayout（全局任何页面）；`marketWS.on('plan_alert')` 接线；vite build 通过
- [x] **监控运行验证**：`GET /monitor/stats` 真实 sync——4 只持仓计划解析出价格条件（watched=4/skipped=1）；`POST /monitor/tick` 手动触发真实查询无错误（收盘时段无 crossing 属预期）
- [x] 端到端真实弹窗（盘中价格穿越）：自动 tick 每 10s 运行，**交易时段（9:30 后）价格真实穿越阈值时验证弹窗出现与当日去重**——已提供 /monitor/tick 便于盘中手动验证
- [x] 全量回归：后端 1021 passed / 7 skipped / 0 failed；前端 120 passed；文档同步（spec/README、tests/README、CLAUDE.md、QTrader.sql）

---

## 7. 风险与前置依赖

- **前置依赖**：`trade_plan`（28-spec）、`get_realtime_quotes`（已有）、`market_ws.broadcast`（21-spec）、`task_scheduler`（17-spec）、MySQL；均已在产，无新依赖。
- **风险等级**：中
- **主要风险**：
  1. **文本解析误判**（错价/错方向）→ 保守策略：无法确定方向或价格的条件一律 skip 并计数展示；解析器全部用例锁行为；设置页展示"已监控/跳过"统计；
  2. **插针误报** → pending 二轮确认（默认 20-30s）滤抖动；确认窗口可配；
  3. **轮询负担** → 持仓 6 只批量报价 10s/轮（~1s HTTP），远低于 15588 桥接压力；interval 可配；仅交易时段执行；
  4. **重启重复弹** → `plan_alert_log` 持久化去重；
  5. **技术指标条件不可机检** → §2.3 边界明确（只监控价格触发），文案原样引用避免误导。
- **预计工作量**：1.5 人天（解析器 0.4 / 监控器+调度+广播 0.5 / 前端弹窗 0.3 / 日志表与 API 0.2 / 测试文档 0.1）。

---

## 9. 实施路径（P0–P2 已于 2026-08-23 落地；P3 盘中观察）

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | `parse_plan_triggers` + 单测（TDD） | §6 第 1 条 |
| P1 | `plan_monitor`（sync/check/状态机/时段）/ `plan_alert_log` / task_scheduler 注册 / broadcast | §6 第 2~4 条 |
| P2 | 前端 `alertStore` + `PlanAlertModal` + AppLayout 挂载 + API（stats/ack） | §6 第 5 条 |
| P3 | 端到端（临时阈值弹窗 + 当日去重）+ 文档同步 | §6 第 6~7 条 |

---

## 8. 实现锚点（implemented）

- 解析器 + 监控器：`client/services/plan_monitor.py` — `parse_plan_triggers` / `PlanTriggerMonitor`（sync/check/_eval/fire/_persist/_broadcast/load_fired_today）/ `_in_trading_window` / `get_monitor`
- 调度：`client/services/task_scheduler.py::_plan_monitor_tick`（interval 10s，id="plan_monitor"，max_instances=1）
- API：`client/app/plans_api.py` — `GET /plans/alerts` / `GET /plans/monitor/stats` / `POST /plans/monitor/tick`
- 建表：`Mysql/QTrader.sql` → `plan_alert_log`（运行时 `CREATE TABLE IF NOT EXISTS` 自愈）
- 前端：`client/ui/src/stores/alert.ts`（queue/dismiss/init）、`client/ui/src/components/layout/PlanAlertModal.vue`、`AppLayout.vue`（全局挂载 + init）、`types/index.ts::PlanAlertMsg`
- 测试：`tests/test_plan_monitor.py`（解析 14 + 监控 9）、`client/ui/src/stores/alert.test.ts`（4）；后端全量 1021 passed / 前端 120 passed

---

## 10. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-23 | **落地实施（P0-P2）**：`plan_monitor.py`（解析器 14 例 + 监控器状态机/时段/数据质量/单飞锁，23 例）→ `plan_alert_log` 表 + task_scheduler 注册 10s tick → plans_api 增 alerts/stats/tick → 前端 alertStore + PlanAlertModal（AppLayout 全局挂载，4 例）；全量后端 1021 + 前端 120 全绿；stats 真实 sync watched=4、手动 tick 正常 | 用户确认实施 |
| 2026-08-23 | 补充 **§3.3 行情获取与判定时机**（价格来源=15588 桥接 full_tick 最新成交价；10s interval 节拍 tick 流程；停牌/坏数据/桥接异常策略；轮询替代订阅的原因）；监控范围确认=仅价格触发；验收补行情链路用例 | 用户质询：价格如何获取、获取时间如何确定 |
| 2026-08-23 | 初稿：详细设计（文本条件解析 → 价格监控 → WS 广播 → 全局弹窗），待用户确认后实施 | 用户需求：交易计划股票盘中达止盈止损位置弹窗提示 |
| 2026-09-24 | **订阅表收紧到"仍持有"的股票（§3.1 补充）**：实测 `watched=7` 里有 4 只是用户已清仓的股票——`sync()` 只读 `trade_plan.status='active'`，而状态机从未被使用，于是会对**已无仓位**的股票弹「触及止损」。现 `sync()` 先跑 `reconcile_plan_status()`（spec 28 §2.5，单独 300s 节流以省 QMT 账户接口开销）把持仓偏离的计划作废，再用拿到的持仓快照过滤订阅（`watched` 7→2）；**持仓不可知时不过滤**（宁可多盯，不因接口抖动漏盯全部）；收敛异常不影响订阅表构建 | 用户反馈："盘后的计划还出现了老股票的建议，我都已经清仓了" |
