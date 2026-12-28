# 数据完整性看板 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / system
- **更新于**：2026-12-09
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §3（P0 第 2 项）

## 1. 背景 / 目标

spec 46 的「数据补充告警」只回答**布尔问题**（某采集数据是否落后于应采集日），它有三个说不清的盲区：

1. **缺多少、覆盖多少**：只有 `MAX(trade_date)` 一个标量，不知道表里有多少行、覆盖多少只标的、最新交易日覆盖几只（`6889/6889` 还是 `1200/6889`）；
2. **空空如也与落后是两种病**：`row_count=0` 会走 spec 46 的"从未采集→不告警"分支，**静默漏报**；
3. **任务写了成功但数据没变**：实测已发现该差异——`trade_calendar_catalyst` 的 `MAX(fetched_at)=2026-08-31`，而 `task_run_history` 里 catalyst 最近一次 `completed` 是 2026-09-21（**任务自称成功、数据侧却 3 周未动**）。spec 46 只看任务历史，因此**报不出这类问题**。

目标：新增**表元数据驱动的数据清单与新鲜度矩阵**，把"7 张采集表当前处于什么状态"一次算清并可视化，作为「数据中心」的库存总览（同时为后续 P1「系统健康检查」提供数据源）。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 元数据表 `client/services/data_inventory.py::TASK_DATA_META`

按 task_key 描述每张表的清单口径（**字段名与实际库结构一致，已实测核对**）：

| task_key | table | date_field | period_field | entity_field | fresh_mode | coverage | entity_count | ingest_field |
|---|---|---|---|---|---|---|---|---|
| `tdx_import` | `trade_stock_daily` | `trade_date` | — | `stock_code` | `trade_day` | ✅ | ❌（2.23s 全表扫描） | —（无索引，3.14s） |
| `news` | `trade_stock_news` | `published_at` | — | `stock_code` | `trade_day` | — | ✅ | —（无索引，0.75s） |
| `financial` | `trade_stock_financial` | `report_date` | — | `stock_code` | `run` | — | ✅ | `fetched_at` |
| `macro` | `macro_indicators` | —（`published_at` 实测全 NULL） | `period` | — | `run` | — | — | `fetched_at` |
| `report` | `trade_report_consensus` | `report_date` | — | `stock_code` | `run` | — | ✅ | `created_at` |
| `calendar` | `trade_calendar_event` | `event_date` | — | — | `run` | — | — | `updated_at` |
| `catalyst` | `trade_calendar_catalyst` | `event_date` | — | — | `run` | — | — | `fetched_at` |

- `fresh_mode` 语义：**数据侧日期不能代表新鲜度的表一律用 `run`**（财务是季度数据、宏观按月、日历/催化剂/研报含**未来日期**：实测 `report_date` 最大 2026-12-31、`event_date` 最大 2027-02-28）
- `entity_count`（全表去重标的数）与 `ingest_field`（数据侧最近写入时间）**均按表开关，且受真实查询代价约束**（见 §2.4）：大表上 `COUNT(DISTINCT)` 与无索引列的 `MAX()` 都是全表扫描
- 每个 task 另带 `note`（如"event_date 含未来事件，新鲜度按采集运行判定"）与 `coverage`（仅日频网格数据启用）
- 原始采集库存按上表的七项统计。`close_factors` 从日线和行业归档定时计算收盘因子快照，`factor_research` 手动提交离线因子检验，`industry_factor_replay` 手动按冻结输入复算并核验历史结果。三项归入 `NON_COLLECTOR_TASKS`，运行和结果通过各自的任务记录及因子入口查看。

### 2.2 检测入口

```python
build_inventory(now=None, is_td=None, query_fn=None) -> dict
```

- **只读**：全部 SQL 为 `SELECT`；表名/字段名来自 `TASK_DATA_META` 常量并经**标识符白名单校验**（`^[a-z_][a-z0-9_]*$`，非法即抛 `ValueError`）——**不做 f-string 直拼外部输入**
- 异常兜底：任一项查询失败 → 该项 `fresh="stale"` + `error`，**不抛异常**（看板不允许把页面打挂）
- 输出结构（字段稳定）：

```json
{
  "checked_at": "2026-09-23 17:52:00",
  "expected_date": "2026-09-23",
  "summary": {"total": 7, "fresh": 3, "warn": 1, "stale": 2, "idle": 0, "unknown": 1},
  "tasks": [{
    "task_key": "tdx_import", "task_name": "通达信文件导入",
    "table": "trade_stock_daily", "date_field": "trade_date",
    "entity_field": "stock_code", "fresh_mode": "trade_day",
    "row_count": 5632511, "row_count_estimated": true,
    "entity_count": 6889,
    "latest_date_rows": 6889, "latest_date_stocks": 6889,
    "data_min_date": "2026-09-01", "data_max_date": "2026-09-23",
    "data_max_period": null,
    "last_success_at": "2026-09-23 15:31:02",
    "expected_date": "2026-09-23",
    "fresh": "fresh", "lag_days": 0,
    "note": null, "error": null
  }]
}
```

### 2.3 新鲜度判定（**共用 spec 46 的日期口径**）

复用 `data_gap_alert.expected_date_for()` 与 `trading_days_between()`。应采集日来自与实际调度共用的时间表，财务按交易日周一 07:00 计算，周中不会因没有每日财务运行记录而判缺：

| 前置 | 判定 |
|---|---|
| 查询出错 | `stale`（`error` 带原因） |
| `row_count == 0` | `idle`（**区别于 stale**：空空如也） |
| `fresh_mode="trade_day"` | base=`data_max_date`（缺失→`idle`）；`lag_days` = `(base, expected]` 内**交易日数**；`0 → fresh`、`1~5 → warn`、`>5 → stale`；base≥expected 一律 fresh |
| `fresh_mode="run"` | base=最近整轮成功记录的开始日期（无记录→`unknown`）；`lag_days` = `expected - base` 的**日历天数**；`≤0 → fresh`、`≤7 → warn`、`>7 → stale` |
| `expected_date_for()` 返回 None（如周一任务遇节假日） | `unknown` |

- 全市场新闻仅手动补采；保留库存和最近成功时间，无应采集日，不计算落后天数。
- `last_success_at` 为运行范围完整且无失败的最近完成时间（`finished_at`）。按股票、指标、日期或机构的专项记录保留在任务历史中。跨午夜结束的任务按开始日期核算调度缺口。
- `lag_days` 语义按 `fresh_mode` 区分，**必须在字段文档与前端 tooltip 里写明**（交易日数 vs 日历天数）
- `summary` 计数按 `fresh` 值聚合，键固定为 `fresh/warn/stale/idle/unknown`

### 2.4 性能约束（**参考项目在此处会卡页面**）

参考项目对每张表跑 `COUNT(*)`（实测我方 5.6M 行表需 **2.44s**）。本契约要求（数字均为实测）：

| 指标来源 | 手段 | 实测代价 |
|---|---|---|
| `row_count` | **`information_schema.TABLES` 一次批量查询**（7 表），显式标注 `row_count_estimated: true`（InnoDB 估算，实测偏低 1%~14%） | **0.10s** |
| `last_success_at` | `task_run_history` 一次 `GROUP BY` 批量查询整轮成功的起止时间 | 0.002s（原查询基线） |
| `entity_count` + `data_min/max` + `period` | 每表 1 条合并查询；**`entity_count=false` 的表不跑 `COUNT(DISTINCT)`** | daily 0.001s / news 0.14s / financial 0.13s / report 0.05s |
| `latest_date_rows/stocks`（覆盖率） | 索引过滤 `WHERE {date} = (SELECT MAX({date}) …)` | **0.016s** |
| `last_ingest_at` | **只在 `fresh_mode="run"` 的表上查** | ≤0.07s（financial 0.069 / report 0.041 / calendar 0.010 / catalyst 0.002 / macro 0.003） |

**禁止项（性能红线，有测试锁定）**：

1. 不对 `trade_stock_daily`（5.6M 行）发 `COUNT(*)`、未加过滤的 `COUNT(DISTINCT)`（**实测 2.44s / 2.23s**）
2. 不对 `trade_stock_daily` / `trade_stock_news` 发 `MAX(created_at)`（**列无索引，实测 3.14s / 0.75s**）
3. 不加 TTL 缓存也能达标（见下），如需更快可参考 `scan_cache` 加短期缓存——**本 spec 不加**

**实测结果**：整体冷路径 **1.28s**（首查，buffer pool 未热）、**热路径 0.15s**；目标 < 1.5s ✅（优化前实测 5.25s，超标 3.5 倍）

### 2.5 API

- `GET /api/local/tasks/inventory` → `{"code":200,"data":<2.2 结构>}`
- 与既有 `/api/local/tasks`、`/tasks/history`、`/tasks/gaps` 并存，无路由冲突

### 2.6 前端总览

- 数据中心总览按数据分类展示实际数据日期、库存估算、采集状态和最近整轮成功。点击行直接进入分类。采集状态优先读取实时运行或停止请求，空闲时读取最近一次终态及范围。状态与库存各自请求，状态读取出错时有独立提示。
- 总览有运行任务时约每 2.5 秒刷新状态，空闲时约每 15 秒检查。发现采集结束或最近记录更新时重查库存。离开总览即停止轮询。
- 总览的活动采集行显示核对数及进度条。分类页在库存、月历和执行记录上方显示当前步骤、处理对象、核对进度和实际业务计数。未知目标时显示不定进度。
- 类型 `DataInventoryTask` / `DataInventory` 位于 `client/ui/src/types/index.ts`；前端通过 `getTaskInventory()` 获取库存。

- 「分时质量」分类读取主要指数及持仓样本的逐源结果，分别列出价格点、完整 OHLCV、最近分钟、缺口和补齐覆盖率。开盘前默认核对上一交易日。按深交所公告核验的完整临停分钟从应检数剔除，并标注分钟数。规则和真实样本见 [114](<../planned (待实现)/114-免费实时数据接入与时效校验SPEC.md>)。

- 「盘前晨报」与「盘后复盘」各有独立标签和可换月的交易日月历。 `GET /api/local/data-center/reports/{brief|review}/calendar?month=YYYY-MM` 按可信交易日历逐日对账。到期交易日即使没有运行或归档也显示未生成或未归档。休市、未来、盘前生成时段内尚未运行、盘后尚未收盘及未核验日期分别标记。显示本月应完成天数、实际完成天数与未完成天数。
- 库存矩阵按七类原始采集表统计。报表补全由晨报、复盘月历核对，板块日终收益、主力资金及历史补全由板块轮动月历核对日期、分组和覆盖。
- 晨报的已生成状态以任务历史中的同日报表日期为准。旧版晨报从任务执行日和历史结果识别，保留实际行情截止日。历史详情使用盘前行情回算。数据中心总览提供盘后复盘月历入口。已收盘交易日可打开同日复盘页，缺档时仍可查看已核验分项。选择缺档日可从数据中心补做，复用已有归档接口，日 K 未就绪时保留未归档状态并展示覆盖原因。
- 两个报表分类的「补全近 30 天」以北京时间运行日为末日，向前含当天共 30 个自然日，和月历当前显示的月份独立。盘前核对缺少历史行情快照的已到期交易日，包含只有正式或旧版运行摘要的日期。盘后核对缺少完整归档和旧版记录的已收盘交易日。后台展示当前日期、已处理天数、实际补全数和未完成原因，终态保留日期范围与逐日结果。停止或刷新后，下一轮重新核对实际归档。

### 2.7 数据中心：日 K 完整度月历

选日导入在 MySQL 覆盖达标后核对该日复盘。按月导入对本月每个已收盘且覆盖达标的日期执行同样核对，包括原本已经达标的日期。已有归档直接返回，缺失时生成当日首次归档。任务结果用 `review_archive`（单日）或 `review_archives`（逐日）记录结果，行情写入量只统计实际新增的日线。

- 「数据中心」为独立页面 `/data-center`，默认打开日 K：月历可换月，点选日期在同一页面查看有效标的数、覆盖率、基准及通达信日线导入记录。
- 「盘后分钟」单独显示自选试点标的最近五个已收盘交易日的 1 分钟及 5 分钟入库缺口。日期列表可跨月，选中的日 K 月历日期仍用于原有「补齐所选日」操作。缺口行可直接启动现有的单日通达信补录，任务结束后刷新库内覆盖。
- 月历标出北京时间的今天和最近交易日（已核验日历上不晚于今天的最近开市日，与是否有数据无关）。最近交易日可一键定位，跨月也适用；日历未核验时不推测。
- 「导入通达信日线」提交当前月历月份的 `mode=daily` 和 `gap_month=YYYY-MM`。后端用月历同口径检查已收盘交易日的 MySQL 覆盖，逐日补录无数据或未达标的交易日。本机通达信文件缺失或覆盖不足时自动下载，确认连续缺文件的交易日可合并下载。每个目标日核验文件后写入 MySQL，并按月历口径复核。运行中禁止重复提交，页头显示处理日期及阶段，结束后显示补录结果并刷新月历和所选日期的记录。
- `GET /api/local/data-center/kline/calendar?month=YYYY-MM` 返回指定自然月和全局 `latest_trade_date`（未核验时为 null）；不传月份时按北京时间取当月。用可信交易日历、日线表日期索引和既有有效日 K 判据逐日计数；此前五个开市日的有效标的数峰值为基准，95% 为达标门槛。
- 月历区分覆盖达标、部分缺数、无有效数据、待导入、休市、未来和无法判断。当天 17:00 前未达标先标待导入；休市和未来不算缺口；可信日历或基准缺失时给出提示，不拿当日已有行数当分母。
- `GET /api/local/data-center/kline/imports?date=YYYY-MM-DD` 按需查询通达信日线结果。定时和按月补录按目标交易日关联；旧批次按实际记录的日期范围关联并注明是批次。导入记录保留执行时间、结果、写入条数和原因；月历状态始终来自当前 MySQL 数据。
- 单日明细的「检测通达信日线」调用 `POST /api/local/tasks/tdx_file_check/trigger`，传入 `target_date=YYYY-MM-DD`，后台只读核验所选日的本机文件和写盘稳定性，不下载、不入库。同一时间只运行一次检测，通过任务清单接口轮询原检测日期、进度和结果。结果展示文件状态、有效 A 股数、上一交易日参考数及检测时间。点击「导入所选日 K」后，页面轮询导入任务的目标日期和执行阶段，显示文件检测、下载、下载后的文件核验、MySQL 写入及覆盖复核。
- 独立检测完成后，导入先快速比对全部文件的路径、大小与修改时间；同一目录、目标日及参照日未发生变化且原核验稳定时复用结果，并在执行日志说明。文件变化和下载完成后完整重验；独立检测按钮仍主动重新扫描，不以旧结果冒充新检测。
- 三个通达信操作按钮在悬浮或键盘聚焦时显示各自的说明。顶部补齐当前月历的 MySQL 缺口，检测只检查所选日的本机文件，所选日导入按需下载该日文件。鼠标停在禁用按钮上仍可查看说明，按 Esc 可关闭。查看说明不启动任何操作。
- 检测在日 K 页头持续显示检测日期、当前阶段及「已处理 / 总文件数」，未得到文件计数时使用不定进度。切换日期、月份、分类或离开页面不取消后台检测，重新进入日 K 时从服务器恢复当前状态，检测结果仅出现在相同日期的明细。页头「停止检测」调用 `POST /api/local/tasks/tdx_file_check/stop`，先提示正在停止，协作退出后明确显示「检测已停止」并保留检测日期和已处理数。完成和失败也保留原日期及真实结果或原因。检测运行时禁止重复检测和从本页启动日线导入，须先结束或停止检测。
- 导入在对应操作区域显示当前阶段，有文件计数时显示「已处理 / 总文件数」。最后写入日线、指数和日线校验记录时，通过 `write_progress` 展示「本阶段已写入 X / Y 条 · 百分比」，每批实际提交后推进，失败批次不计入。本机写盘稳定性检查、通达信下载和覆盖复核仍按真实阶段显示执行状态，不虚构百分比。导入在切换日期后仍可从页头查看原任务，重新进入页面恢复写入数量；完成或失败以服务器结果为准。
- 17:00 检查到通达信未运行等情况时，只在任务历史写终态「已跳过」和原因，不启动导入、不生成运行中的记录。旧历史没有留痕时显示「暂无导入记录」，不猜测原因。不要求补齐单只无源数据。

### 2.8 数据分类与财务采集

- 数据中心提供总览（`?dataset=overview`）以及日 K、财务、新闻、宏观、研报、财经日历、催化剂的分类视图。总览通过库存接口读取日期、库存条数和待补日期，通过采集状态接口读取运行状态。日 K 覆盖率在月历中核对。
- 财务及其余数据分类区分报告期、发布日期、指标月份、研报预测期和事件日期。最近成功采集、最近入库和数据日期各自展示。点开分类时只读取该项的最近采集记录，并展示任务的来源、计划、结果及已有原因。
- 「数据中心 → 财务」（`?dataset=financial`）可启动或停止全市场 QMT 缓存采集，运行时禁止重复启动，结束后刷新库存及历史。历史分别展示写入或更新的标的数、无可用财报的标的数、失败、报告期及整轮跳过原因。财务缺口提醒跳到该分类，财务采集计划不变。
- 「数据中心 → 宏观」（`?dataset=macro`）展示各指标实际日期和值，可启动、停止并查看统一任务记录，结束后刷新。
- 「数据中心 → 研报」（`?dataset=report`）手动触发和停止统一研报任务。库存区分最新评级发布日期、预测年度、盈利预测标的和净利润预测标的；任务记录展示来源发布量、处理标的、评级新增、预测更新及失败。缺口提醒跳到该分类，不按日 K 全市场标的判研报覆盖率。
- 「数据中心 → 新闻」（`?dataset=news`）复用全市场手动补采任务与历史，显示检查进度、待续跑、文章新增及失败。个股库存沿用估算行数及主归属标的数，`fast_news` 独立显示关注快讯库存和最近扫描日的已记录待补区间；扫描日期缺失或记录未能读取时，不按零缺口展示。
- 新闻续跑读取同班次的已提交断点，立即发布已核对数和目标数。每只显示当前证券代码和可用简称，完成核对并提交后推进。剩余数包含待处理和失败待重试的股票，本轮尝试、新增文章、失败和超时单列。
- 新闻页的「新闻补采」先展开范围选择，提交后才启动。个股文章可选单股或全市场、近期文章或发布日期区间，月历选中日预填起止日期。关注快讯按日期查询 `GET /api/local/data-center/news/watch-coverage?date=YYYY-MM-DD`，显示最后记录时点、可补和范围未核实段数、收尾缺口及原因。仅当已确认的缺口可补时允许提交。任务记录保留实际请求范围，快讯显示匹配条数、剩余及未核实段数。
- 新闻页的个股新闻月历按北京时间自然日（含周末、节假日）呈现库内实际收录情况。`GET /api/local/data-center/news/calendar?month=YYYY-MM` 支持换月，不传时查当月；点选日期显示原文篇数和去重关联标的数（含额外归属）。今天单独标记，未来日灰显；无记录只表示库内未收录，不判定来源当天无新闻或缺采。月历只读，补采结束或手动刷新后重新查询当前月份。
- 「数据中心 → 财经日历」（`?dataset=calendar`）手动启动、停止统一财经日历任务。显示事件范围、库存、最近入库，以及各轮核对窗口、无事件和未核对天数、处理条数、公布值条数及失败原因。行情页卡片保留查询，手动采集与缺口提醒统一跳转到该分类。
- 「数据中心 → 催化剂」（`?dataset=catalyst`）沿用同一采集与历史布局，左侧显示已核实库存及未来排期原文，右侧展示来源、运行计划、核对区间、来源结果和处理条数。旧模型记录不计入展示；缺口提醒链接到该分类。
- 新闻页的「市场财经动态」链接进入「市场观察」的财联社快讯。该来源沿用市场观察的独立归档，个股文章月历和关注快讯的补采各自统计。
- 分类详情可启动指定范围的采集。财务按股票读取 QMT 缓存，新闻按股票和所选发布日期核对个股文章，研报按股票刷新保留期内的评级和一致预期，宏观按指标组采集，财经日历按 1 至 38 个自然日核对，催化剂按已接入的发布机构核对未来 180 天。运行状态及历史记录保留实际范围。
- 财务按 QMT 批次显示核对标的和提交结果，宏观按指标组推进，研报按已处理标的推进并标明最近处理项，财经日历显示分页、逐日核验和写入阶段，催化剂按实际核对机构推进。
- 分类栏展示总览及七类数据，分类按需换行。分类栏与统一页头留在滚动区域外。宽屏左右内容分别滚动，日 K 导入记录、采集记录与执行日志使用面板内滚动。窄屏或矮屏改为纵向浏览，记录区保持可用的独立滚动高度。原「其他任务」地址打开默认的日 K 分类。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `TASK_DATA_META` 覆盖注册任务扣除 `NON_COLLECTOR_TASKS` 后的七项原始采集，排除项也须在任务注册表中存在。已建表的表名和字段名由测试核对。
- [x] 标识符白名单校验：非法表名/字段名抛 `ValueError`（有测试）
- [x] `trade_day` 口径按**交易日数**判 warn/stale（跳过周末），`run` 口径按**日历天数**
- [x] `row_count=0` → `idle`（不与 stale 混淆）；查询异常 → `stale` + `error`，函数**不抛异常**
- [x] `row_count_estimated=true` 且 `row_count` 来自 information_schema（有测试：查询里出现 `information_schema`，且**不出现** `COUNT(*)` 全表扫描）
- [x] `coverage=true` 的表返回 `latest_date_rows/latest_date_stocks`；未开启的表为 `None`
- [x] **覆盖率只算"有成交量"的标的**（`coverage_quality_field="volume"`）：占位行（QMT 无本地缓存时写入的四价相等、量额全 0 的假行）不得算作覆盖，否则 2026-09-23 这种 85% 占位的坏数据会显示 `6889/6889 正常`（假绿）；实测改为 `1046/6889` 一眼可见
- [x] **性能红线有测试锁定**：不对 `trade_stock_daily` 发未加过滤的 `COUNT(DISTINCT)`；不对 `trade_stock_daily`/`trade_stock_news` 发 `MAX(created_at)`；`ingest_field` 只出现在 `run` 模式表
- [x] `summary` 六项计数与 `tasks[].fresh` 一致
- [x] 只读：全部 SQL 以 `SELECT` 开头
- [x] **真实库实测冷路径 < 1.5s**（实测 1.28s）且 `kline` 判 `fresh`、与手工 SQL 一致
- [x] `GET /api/local/tasks/inventory` 200 且字段齐全；既有 tasks/gaps 端点不受影响
- [x] 前端组件验证数据总览联动、各分类库存与记录、空数据、请求失败及刷新
- [x] 类型检查 + 测试全绿（后端 60 例、`vue-tsc` exit 0、前端 48 文件/445 例）；`tests/test_data_gap_alert.py` 28 例未变红
- [x] 文档 / 示例已同步（spec 索引 + 报告 §3 状态）
- [x] 数据中心可换月及选日；覆盖率和通达信导入状态分别展示。休市、尚未到点及无法判断有独立状态。
- [x] 月历区分今天和最近交易日，可跨月定位。选择已收盘的交易日后，可从单日明细导入该日全市场日线，本机覆盖不足时自动下载。结束后刷新覆盖和对应记录。
- [x] 2026-11-24 本机验收按月补录。顶部按钮跳过已达标的 18、19 日，合并下载 20 日至 24 日的三个交易日，逐日写入 21,850 条日线，月历全部达标且可查对应导入记录。
- [x] 三个通达信按钮的说明能区分检测、增量入库和按日补下载；浏览器验证鼠标悬浮、键盘聚焦、Esc 关闭、禁用按钮悬浮及窄窗口定位，查看说明时未请求检测或导入接口。
- [x] 本机浏览器检测 2026-11-16 的文件时，进度更新至 13,160 / 13,160 个文件后显示核验结果。两个导入入口用受控任务响应验证阶段切换、文件计数、切换日期后的进度位置和完成提示。实际文件处理和写入由独立测试库的集成测试验证。
- [x] 2026-11-18 本机真实检测 11 月 17 日日线，切换日期、刷新页面、切到财务再返回后均继续显示原日期和文件进度；键盘停止后显示「检测已停止」及 12,700 / 13,160 个文件。宽屏与 640px 窄屏均可查看进度并停止，浏览器未捕获到 JavaScript 错误。完成、失败、重复启动及停止请求失败由组件与后台任务回归验证。
- [x] 2026-11-18 最终写入通过已提交批次上报真实记录数，组件验证零进度、空总数、百分比和文件单位隔离；页面及浏览器受控响应验证写入数量更新、切日与刷新恢复、1440px 和 640px 下可读、进入覆盖复核后清空写入百分比。后端通过 MySQL 测试库的其他连接确认提交可见性，写入失败不提前推进进度；相关后端 162 例、前端 914 例、E2E 7 例通过。
- [x] 调度跳过直接入历史，通达信未运行时不会创建导入任务；手动补录和定时跳过可同时查到。
- [x] 分类总览可定位单项；库存与任务历史分别显示，历史查询不触发采集；日 K 地址兼容。
- [x] 总览使用正在执行的全市场新闻任务验证运行态，财务最近整轮成功与历史完成时间一致。财经日历在测试库实采 2026-12-01，核对 1 天，入库 37 条事件，其中 26 条含公布值。组件回归覆盖部分失败、范围校验、结束后刷新及离开页面停止状态轮询。

## 4. 风险与前置依赖

- **前置依赖**：`task_registry.TASKS`（任务名）、`task_run_history`（最近成功）、`data_gap_alert.expected_date_for/trading_days_between`（spec 46）、`db_pool.execute_query`、`information_schema.TABLES`
- **风险等级**：低
- **主要风险**：① InnoDB `TABLE_ROWS` 是估算，用户可能误读 → **强制标注 `row_count_estimated`** 并在 UI 加"≈"前缀；② `entity_count` 在超大表上是 `COUNT(DISTINCT)`，若某表无合适索引会变慢 → 先用实测确认（`trade_stock_daily` 走 index skip scan ~0.1s），后续如有新表加入再评估；③ `catalyst` 等表的"任务成功但数据未更新"差异需要人工判断 → 看板只**呈现两侧事实**（`data_max_date` vs `last_success_at`）不下结论
- **缓解措施**：检测逻辑纯函数化（注入 `now` / `is_td` / `query_fn`）便于单测；异常逐项兜底；不写任何业务表
- **预计工作量**：1.5 人天

## 5. 实现锚点

- 实现：
  - `client/services/data_inventory.py::TASK_DATA_META`（7 表元数据）
  - `client/services/data_inventory.py::build_inventory`（清单 + 新鲜度矩阵）
  - `client/services/data_inventory.py::_identifier_guard`（标识符白名单）
  - `client/services/data_inventory.py::_classified`→`_classify`（六态判定）、`_table_facts` / `_coverage` / `_estimated_rows` / `_last_success_map`
  - `client/services/data_gap_alert.py`（新增公开别名 `expected_date_for` / `trading_days_between` / `latest_trading_day_on_or_before` / `task_name_of` / `default_is_trading_day`，行为不变）
  - `client/app/task_api.py::tasks_inventory`（`GET /api/local/tasks/inventory`）
  - `client/ui/src/api/tasks.ts::getTaskInventory`、`client/ui/src/types/index.ts`（`DataInventory` / `DataInventoryTask`）
  - `client/services/data_center.py`、`client/app/data_center_api.py`（日 K 覆盖与日线导入明细）
  - `client/ui/src/pages/DataCenterPage.vue`、`client/ui/src/components/data-center/`（分类预览、日 K 和新闻月历、执行记录）
  - `client/ui/src/components/data-center/ActionTooltip.vue`（日 K 操作按钮说明）
  - `client/ui/src/components/data-center/KlineOperationProgress.vue`（导入和检测进度）
- 测试：
  - `tests/test_data_inventory.py`（60 例：元数据/判定/结构/性能红线/异常兜底/API/真实库冒烟+耗时）
  - `client/ui/src/pages/__tests__/DataCenterCatalog.test.ts`（总览、新闻月历与任务分类）
  - `client/ui/src/api/tasks.test.ts`（`getTaskInventory` 用例）
  - `tests/test_data_center.py`、`tests/test_task_history_storage.py`、`tests/test_tdx_task_health.py`、`client/ui/src/pages/__tests__/DataCenterPage.test.ts`
- 实测证据（2026-09-23 生产库）：冷路径 **1.28s** / 热路径 **0.15s**（优化前 5.25s）；
  `kline` fresh（覆盖 **6889/6889**，数据到 2026-09-23）、`news/macro/financial/report/calendar` warn、
  `catalyst` fresh；浏览器实测「定时任务」页看板 7 行、汇总「正常 2 / 滞后 5」、刷新可用、0 pageerror
- 文档 / 示例：本 spec；`spec/README.md` 索引；调研报告 §3

## 6. 兼容性影响

- **公共 import / API 路径**：**新增**为主
  - 新增模块 `client.services.data_inventory`、端点 `GET /api/local/tasks/inventory`、前端组件/API/类型
  - `client/services/data_gap_alert.py` **仅追加**公开别名（`expected_date_for` / `trading_days_between` / `latest_trading_day_on_or_before`），既有私有名与行为完全不变 → spec 46 的 28 例测试不受影响
- **弃用**：无

## 7. 已知可疑行为（锁住现状，不在本 spec 修）

1. **「任务自称成功、数据侧却没更新」已实测存在**（这正是看板相对 spec 46 告警的增量价值）：
   | 任务 | 最近成功采集 | 数据侧最近写入 | 差异 |
   |---|---|---|---|
   | `financial` | 2026-09-21 15:40 | **2026-08-10 23:22** | 40 天（可能季度数据无新报告期而幂等跳过） |
   | `catalyst` | 2026-09-21 17:09 | **2026-08-31 09:12** | 21 天（可能无新催化剂事件） |
   看板**并列呈现两侧事实**，不判定谁对；是否需要"任务空转也要记一笔"另开 spec。
2. `macro_indicators.published_at` **全为 NULL**（表结构有此列但采集未写入）→ 本次用 `period`（`YYYY-MM`）作为展示口径。
3. `trade_report_consensus.report_date` 与 `trade_calendar_*.event_date` **含未来日期**（研报预测期 / 未来日历事件）→ 不可作为新鲜度依据，已在元数据里用 `fresh_mode="run"` 规避。
4. **索引缺口（本次实测发现，建议后续补）**：`trade_stock_daily.created_at`、`trade_stock_news.created_at` 无索引，`MAX()` 全表扫描 3.14s / 0.75s。当前通过"不给 trade_day 表采入库时间"绕开；若将来要做入库时效分析，应补索引而不是硬查。
5. `trade_stock_daily` 无 `trade_date` 前置的覆盖索引用于 `COUNT(DISTINCT stock_code)`（走全表 2.23s）——同上的绕开策略。

## 8. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自参考项目调研报告 §3 P0） | - |
| 2026-09-23 | 落地：元数据驱动清单 + 六态新鲜度 + API + 前端看板；按实测把 `entity_count`/`ingest_field` 改为按表开关（大表全扫 2.23s / 无索引列 3.14s），冷路径从 5.25s 降到 1.28s | - |
| 2026-09-23 | **前端随 spec 17 布局整改**：常驻表格 → 汇总条（+ 最旧成功采集）+ 明细按需展开（`v-show`，不占垂直空间）；`数据日期` → `数据截至` 并区分 交易日/业务日/**事件日（未来日期高亮，明确不参与新鲜度）**；「最近入库」降为副行提示（>60s 才显示）避免与「最近采集」重复；`note` 直显不再只藏 tooltip；行点击/回车 → 定位左栏任务（`@select`）；组件测试 11 → 17 例 | - |
| 2026-09-24 | **覆盖率口径修正（配合 spec 18 占位数据修复）**：`trade_stock_daily` 新增 `coverage_quality_field="volume"`，`latest_date_stocks` 只统计**有成交量**的标的、`latest_date_rows` 作为当日全量分母（看板显示 `1046/6889`）；元数据 `note` 说明口径。此前 85% 占位的坏数据被算作覆盖 → 看板报「正常」（假绿），是 spec 18 那次数据事故没被及时发现的直接原因 | - |
| 2026-11-14 | 独立数据中心首版：日 K 覆盖月历与日线导入结果；记录未启动原因，保留历史补录批次 | - |
