# 盘前晨报 SPEC

- **状态**：implemented

当前晨报首屏、交易日截点和行情回算以 [112](112-盘前晨报与盘后复盘重构SPEC.md) 为准。新版与按行情截止日查询的旧入口均只使用公开资料，旧版持仓与计划段落仅记载历史行为。
- **领域（feature-domain）**：market-data / ai-agent
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §8（P1）

## 1. 背景 / 目标

开盘前没有任何"一页纸"：昨日市场怎么样、哪些行业最强、今天该盯哪些票、持仓计划的触发位在哪、数据有没有缺口——全靠用户自己翻页面拼。

参考项目有盘前晨报 + **行业中性化多因子**选股。本 spec 落同一目标，并对我方数据做取舍：

| 参考项目 | 我方现实（实测） | 本 spec 的选择 |
|---|---|---|
| 多因子含估值（PE/PB） | `trade_stock` **只有** code/name/exchange/industry；**无估值字段** | 用可得的 4 因子：**动量（20日收益）/ 低波动（20日波动，负向）/ 换手（turnover_rate）/ 质量（ROE）** |
| 因子标准化 | — | **行业内 z-score（行业中性化）**——避免晨报永远推最热的行业；行业样本 < 5 时退化为全市场 z |
| ROE 时点 | — | 取 `trade_stock_financial` 中该股**最新 report_date** 的 ROE；缺失则该因子置空并在结果里标 `coverage` |
| 推送渠道 | 自建 | 复用 `client/feishu/notify.broadcast_alert`（按日期去重，每天一条） |

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 服务 `client/services/morning_brief.py`

```python
market_overview(date=None, query_fn=None) -> dict
sector_strength(date=None, top_n=10, query_fn=None) -> dict
neutral_multifactor(date=None, top_n=20, industry_of=None, query_fn=None) -> dict
build_brief(date=None, query_fn=None) -> dict          # 汇总
push_brief(brief=None, date=None) -> dict              # 兼容旧调用，返回弃用原因
```

**`market_overview(date)`**：`date` 缺省=库内最新交易日
```json
{"date": "2026-09-23", "prev_date": "2026-09-22",
 "advancers": 3200, "decliners": 3100, "flat": 100, "total": 6400,
 "median_change_pct": 0.12, "mean_change_pct": 0.20, "up_ratio": 0.50,
 "total_amount_yi": 12345.6, "limit_up": null, "note": "..."}
```
- 涨跌家数按**当日收盘 vs 上一交易日收盘**（需要 `prev_date`，取不到则 `error`）
- `total_amount_yi` = 当日 `amount` 合计（元 → 亿元）

**`sector_strength(date, top_n)`**：
```json
{"date": "2026-09-23", "industries": [{"industry":"半导体","change_pct":3.21,"stocks":182,"up_ratio":0.71}],
 "top": [...], "bottom": [...], "count": 122}
```
- 行业 = `trade_stock.industry`；涨幅 = 行业内**等权平均**个股当日涨跌幅；样本 < 5 的行业剔除（`dropped`）

**`neutral_multifactor(date, top_n)`**：**行业中性化**多因子打分
```json
{"date": "2026-09-23", "factors": ["momentum","low_vol","turnover","roe"],
 "weights": {"momentum":0.3,"low_vol":0.2,"turnover":0.2,"roe":0.3},
 "picks": [{"stock_code","stock_name","industry","score",
            "z": {"momentum":1.8,"low_vol":0.4,"turnover":1.1,"roe":-0.2},
            "momentum_pct": 12.3, "volatility": 0.021, "turnover_rate": 3.4, "roe": 15.2}],
 "coverage": {"momentum":0.98,"low_vol":0.98,"turnover":0.95,"roe":0.62},
 "universe": 5100, "note": "..."}
```
- 因子定义：`momentum = close_t / close_{t-20} - 1`；`low_vol = -std(近20日收益率)`；`turnover = turnover_rate`；`roe` = 最新 report_date 的 ROE
- **行业内 z-score**：`z = (x - mean_行业) / std_行业`；行业样本 < 5 或 std=0 → 用全市场 z
- 缺失因子：该股该因子不参与合成（按已可得因子的权重**重新归一化**），并在 `coverage` 中体现
- 打分：`score = Σ w_i * z_i / Σ w_i`（仅计可得因子）；按 score 降序取 `top_n`
- **不构成投资建议**：输出 `disclaimer` + `note`

**`build_brief(date)`**：汇总 `{date, generated_at, overview, sectors, picks, freshness, plans}`
- `freshness`：**复用 spec 47 `build_inventory()`** 的 summary + stale 列表（提醒补采）
- `plans`：active `trade_plan` 数量 + 各股止盈/止损触发位（**复用 `plan_monitor` 的文本条件解析**）

旧 `push_brief` 调用返回 `pushed=0` 和飞书弃用原因。定时晨报在出刊时段内将可用正式稿冻结在本机，使用 `/brief` 阅读。

### 2.2 第 8 个定时任务

`task_registry.TASKS` 新增 `morning_brief`（工作日 **08:45**，早于 09:30 开盘）+ `task_scheduler` 对应 cron；手动触发同样支持。

任务以交易日历的上一交易日为报告日。报告日日K为空、覆盖未达日K质量阈值或前一交易日缺失时，任务记为「已推迟」，不生成或推送旧晨报，也不先收敛持仓计划。历史日期查询不受此限制。

### 2.3 API `client/app/brief_api.py`

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/local/brief/today?date=` | 生成/返回晨报 |
| POST | `/api/local/brief/push` | HTTP 410，飞书功能已弃用 |
| GET | `/api/local/brief/dates?limit=` | 库内最近交易日（倒序）——独立页面的日期选择器 |

### 2.4 前端

> **2026-09-24 已删除**：`client/ui/src/components/market/MorningBriefCard.vue`（含 8 例组件测试）从**行情页顶部**移除。
> 原因：用户反馈"行情页面和盘前盘后有功能或者显示冲突"——该卡片与 §2.5 的独立页 `/brief` 调用的是**同一个
> `getMorningBrief()` 接口、同一份内容**，两处重复渲染。按「重叠内容只在一处完整展示」删除卡片，
> `/brief` 成为**唯一入口**（侧边栏「盘前晨报」）；行情页保留一行口径说明（本页=盘中实时口径）。
> 需要恢复可从 git 历史取回（删除提交见 §7 变更记录）。

~~`client/ui/src/components/market/MorningBriefCard.vue` 挂在**行情页顶部**：日期 + 涨跌家数/中位涨幅/成交额 + 行业 Top3/Bottom3 + 多因子关注池前 5（含行业与分数）+ 数据缺口提示 + 推送按钮；空数据/失败态明确。~~

### 2.5 前端独立页「盘前晨报」（2026-09-24）

> 卡片版受版面限制，只显示 Top5/Bottom3 行业与前 5 只关注池——而后端 `build_brief` 返回的是
> **全量**（86 个行业、20 只关注池、因子覆盖率、计算窗口）。用户要求"把盘前和盘后都放在侧边栏里"，故新增独立页。

- **新页面 `client/ui/src/pages/BriefPage.vue`（路由 `/brief`，侧边栏「盘前晨报」）**：
  - 市场概览条（涨/跌/平、上涨占比、中位涨幅、成交额、覆盖只数）+ `data_warning` 异常显式提示
  - **行业强度全量双列**：涨幅 Top10 与跌幅 Bottom10（含只数与上涨占比）+ 被剔除的小样本行业计数
  - **多因子关注池全量**（不再截断 5 只）：分数/动量/波动/换手/ROE，行点击进个股详情；附**因子覆盖率**中文映射与计算窗口
  - 数据缺口（停滞/滞后任务）+ 生效中的持仓计划 + 固定 disclaimer
  - 交易日回溯（`/brief/dates`）+ 刷新
- `api/brief.ts` 补全后端实际返回但此前未声明的字段（`overview.covered/note`、`sectors.min_stocks`、`picks.volatility/window`）
- ~~行情页卡片**保留**（快速概览），页面用于"看全"~~ → **2026-09-24 改为删除卡片**：与独立页同一接口同一内容，两处渲染属重复（用户反馈"冲突"）；`/brief` 成为唯一入口
- 测试：`BriefPage.test.ts` 8 例（渲染/缺口/跳转/切日/推送/error/空态与异常/数据告警）

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `market_overview`：涨跌家数/中位涨幅/成交额正确（注入假数据手工对账）；无 `prev_date` → `error`
- [x] `sector_strength`：行业等权涨幅与手工计算一致；样本 < 5 剔除并记录；Top/Bottom 不重叠
- [x] `neutral_multifactor`：**行业内 z-score 正确**（构造两个行业，验证同行业内比较而非全市场）；缺失因子权重重新归一化；`coverage` 与真实可得率一致；行业样本不足退化全市场 z
- [x] `build_brief` 结构完整；复用 spec 47 的 `freshness`；`plans` 含 active 计划与触发位
- [x] `push_brief`：旧调用返回 0 与弃用原因
- [x] 定时任务：`TASKS` 含 `morning_brief`（08:45）且可被 `trigger_task` 调用
- [x] 查询端点可用；旧推送端点返回 HTTP 410
- [x] **API 三端点**：新增 `/dates`（最近交易日倒序）+ `create_app` 注册断言；`recent_trade_dates` 空库/异常返回 `[]`
- [x] **独立页面 `/brief`**：全量行业与全量关注池、因子覆盖率中文映射、日期回溯和刷新
- [x] **侧边栏入口**：`盘前晨报` 与 `盘后复盘` 紧跟「交易计划」（Sidebar 测试断言位置与路由）
- [x] 真实环境实测：晨报生成耗时 < 5s、行业数与全市场家数合理
- [x] 前端组件测试（渲染/空数据/失败/交互）+ `vue-tsc` + `vitest` 全绿
- [x] 文档已同步（spec 索引 + 报告 §8 状态）

## 4. 风险与前置依赖

- **前置依赖**：`trade_stock_daily` / `trade_stock` / `trade_stock_financial`、`data_inventory`（47）、`plan_monitor`（29）、`trade_plan`、`feishu.notify`、`task_registry`/`task_scheduler`
- **风险等级**：中
- **主要风险**：① 全市场因子计算的行数大（近 6900 只 × 21 日）→ 用**两日 + 21 日窗口**的必要列查询并限制字段，实测控制 < 5s；② ROE 覆盖率低（财务采集有滞后）→ `coverage` 显式暴露，不假装完整；③ 晨报被当成投资建议 → `disclaimer` + `note` 固定声明，多因子只称"关注池"
- **缓解措施**：查询函数可注入（纯函数化）+ 真实库冒烟
- **预计工作量**：2 人天

## 5. 实现锚点

- 实现：`client/services/morning_brief.py`（`market_overview` / `sector_strength` / `neutral_multifactor` / `build_brief` / `render_markdown` / `push_brief`）
- 任务：`task_registry.py`（第 8 个任务 `morning_brief` 工作日 08:45 + `_fn_morning_brief`）+ `task_scheduler.CRON_JOBS`
- API：`client/app/brief_api.py`（`GET /brief/today`、`POST /brief/push`）+ `server.py` 注册
- 前端：`client/ui/src/components/market/MorningBriefCard.vue`（行情页顶部）、`api/brief.ts`
- 测试：`tests/test_morning_brief.py`（24 例 + 2 真实库冒烟）、`MorningBriefCard.test.ts`（8 例）

### 实测证据（2026-09-23）

**真实数据**（`GET /api/local/brief/today`，**3.3s**）：

| 项 | 数值 |
|---|---|
| 市场 | 涨 359 / 跌 559 / 平 5951（共 6869）｜中位 0.0%｜成交额 3629.7 亿 |
| 行业 | 122 个（剔除 6 个样本不足）｜Top：照明设备Ⅱ +1.55%、汽车服务 +1.43% |
| 关注池 | universe 5203（**排除 1644 个无行业标的**）｜**跨 17 个行业**（前 8 只）｜窗口 08-26~09-23 共 21 根 |
| 因子覆盖 | momentum 100% / low_vol 100% / turnover 100% / ROE 99.5% |
| 缺口 / 计划 | 滞后 financial, macro, calendar｜生效中持仓计划 7 条 |

### 落地中发现并修掉的两个真问题

**① 性能：50.9s → 3.3s（15x）**。初版 `neutral_multifactor` 用
`SELECT … WHERE trade_date <= cur ORDER BY trade_date DESC` 取全部历史，实测对 480 万行表做了全表扫描。
改为**显式最近 21 个交易日窗口**（`DISTINCT trade_date … LIMIT 21` + 区间查询），扫描行数降到 ~14.5 万。

**② 数据质量：日K两日收盘价重复**。晨报如实算出「平 5951 / 共 6869（**86.6%**）」，
核实后确认 `trade_stock_daily` 的 09-22 与 09-23 有 5951 只收盘价**完全相同**
（抽样：000001/000007/000008/000009 相同，000002/000006 不同）→ **疑似日K采集把同一收盘价写进两个交易日**。
本 spec 的处理：不静默输出，`market_overview` 给出 `suspicious` + `data_warning`，
晨报 Markdown 与前端卡片都会显著提示"涨跌家数/中位涨幅不可信，请核对日K采集"。
**该数据问题本身待专项排查（不在本 spec 范围）。**

### 顺带修复的跨模块缺陷（告警阻塞状态翻转）

加第 8 个任务时，既有测试 `test_trigger_exception_records_error` 开始超时，定位到 `task_registry._run`：
失败路径**先发 CRITICAL 告警、后翻 `running`**，而告警首次会 import 飞书 SDK（实测 ~12s），
把后台线程卡住 → 前端一直显示"运行中"、等待型测试 3s 超时。
已把告警移到 `finally` 中状态翻转**之后**，并补回归测试「告警慢 1.5s 时状态仍须 1s 内翻转」。
修复后该组测试从 10~17s 降到 **2.9s**。

- 实现：`client/services/morning_brief.py`
- 任务：`client/services/task_registry.py`（第 8 个任务）+ `task_scheduler.py`
- API：`client/app/brief_api.py` + `server.py` 注册
- 前端：`client/ui/src/pages/BriefPage.vue`（**唯一入口**）、`api/brief.ts`；
  ~~`client/ui/src/components/market/MorningBriefCard.vue` + `MarketPage.vue`~~（2026-09-24 删除，见 §2.4）
- 测试：`tests/test_morning_brief.py`、`BriefPage.test.ts`；~~`MorningBriefCard.test.ts`（8 例，随组件删除）~~

## 6. 兼容性影响

- **新增**：`client.services.morning_brief`、`/api/local/brief/*`（3 端点）、侧边栏独立页 `/brief`、第 8 个定时任务
- **不改动**：spec 46 数据补充告警（晨报只是**再呈现**一次缺口，不替代告警）、spec 47 看板
- **弃用（2026-09-24）**：行情页内嵌晨报卡片 `MorningBriefCard.vue` 及其 8 例组件测试
  （与 `/brief` 同接口同内容、重复渲染；用户反馈"行情页与盘前盘后冲突"）

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §8；按我方字段现实把估值因子替换为动量/低波动/换手/ROE，并明确行业中性化与覆盖率声明） | - |
| 2026-09-24 | **独立页（§2.5）**：卡片版只显示 Top5/Bottom3 + 前 5 只关注池，后端全量数据看不全；新增 `/brief` 页（全量行业双列 + 全量关注池 + 因子覆盖 + 交易日回溯）与 `/api/local/brief/dates`，并补全 `api/brief.ts` 中缺失的返回字段声明（`covered`/`min_stocks`/`volatility`/`window`）；按用户要求与「盘后复盘」一起进侧边栏（紧跟「交易计划」） | - |
| 2026-09-24 | **删除行情页内嵌卡片（§2.4）**：用户反馈"行情页面和盘前盘后有功能或者显示冲突"——排查确认该卡片与 `/brief` 页调的是**同一个 `getMorningBrief()`**、同一份内容两处渲染。按「按时点分工 + 去重」删除卡片与 8 例测试，`/brief` 成唯一入口；行情页补一行口径说明（本页=盘中实时口径，另两页分别是日终/盘前口径）。行情页测试 +2 例（不再出现晨报字段、口径说明存在） | 用户反馈："我发现行情页面和盘前盘后有功能或者显示冲突了" |
| 2026-09-24 | **「生效中的持仓计划」真的只列持仓**：`_plan_lines` 此前只查 `trade_plan.status='active'`，从不看持仓——用户清仓后仍会出现在晨报里（与文案"持仓计划"不符）。现 `build_brief(holdings=...)` / `_plan_lines(holdings=...)` 接受持仓快照做过滤（`None`＝不可知则不过滤），晨报任务先跑 `reconcile_plan_status()`（spec 28 §2.5）再生成；实测计划行 7→2 | 用户反馈已清仓股票仍出现在计划中 |
