# 17-定时任务中心 SPEC

- **状态**：implemented
- **领域（feature-domain）**：system
- **更新于**：2026-11-18
- **负责人**：Claude Code + 用户

## 1. 背景 / 目标

后端已有多类**定时采集 daemon**（日K/财务/新闻/宏观/研报/财经日历/催化剂），但存在三个问题：

1. **无统一管理入口**：每个采集器独立 daemon（`kline_collector` / `financial_collector` / `news_collector` / `macro_collector` / `report_collector` / `calendar_collector` / `catalyst_collector`），定时规则散落在各模块，用户无法在一个地方看到"有哪些定时任务、各自何时跑"。
2. **手动触发端点分散**：`market_api.py` 里散落 `/kline/collect-all`、`/report/collect-all`、`/financial/collect-all`、`/macro/collect`、`/calendar/collect`、`/catalyst/collect` 等端点，没有统一入口，前端也无一键触发的页面。
3. **状态不可见**：任务是否在跑、上次运行结果如何，用户无从得知。

目标：统一任务注册、调度与历史。前端「数据中心」集中展示任务来源、运行计划、状态、日志和历史，并提供手动触发与协作式停止。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 后端统一任务注册表 `client/services/task_registry.py`

任务清单（注册表只读，key 稳定，供前后端共用）：

| key | 名称 | 定时规则 | 数据源依赖 | 触发函数（collect_fn） |
|-----|------|---------|-----------|----------------------|
| `tdx_import` | 通达信文件导入 | 交易日 17:00 | 本地通达信日线文件，覆盖不足时自动下载 | `TdxImportService().run()` |
| `tdx_file_check` | 通达信日线检测 | 仅手动触发 | 本地通达信日线文件，只读 | `read_kline_files()` |
| `financial` | 全市场财务采集 | 交易日周一 07:00 | QMT 共享内存 | `DataSourceManager().get_active().collect_all_financial()` |
| `news` | 新闻手动补采 | 数据中心选择全市场或单股文章、关注快讯缺口。历史范围随任务保存 | 东方财富个股资讯搜索、东方财富快讯 | `_fn_news()`、`news_collector._collect_round()`、`fast_news.backfill_watch_day()` |
| `macro` | 宏观经济数据采集 | 交易日 18:30 | 央行（社融）、AkShare（其余） | `MacroDataCollector().collect_all()` |
| `report` | 全市场研报采集 | 工作日 08:00 | AkShare（东财+同花顺） | `ReportDataCollector().collect_all()` |
| `calendar` | 财经日历采集 | 工作日 09:00 | AkShare（百度财经日历） | `CalendarCollector().collect_all()` |
| `catalyst` | 关键催化剂采集 | 每周一 09:10 | LLM 联网搜索 | `CatalystCollector().collect()` |
| `morning_brief` | 盘前晨报 | 交易日 08:45 | 本地 MySQL | `_fn_morning_brief` |
| `plan_review` | 盘后复盘 | 交易日 15:50，日 K 未就绪时推迟 | 本地 MySQL | `_fn_plan_review` |
| `sector_rotation_daily` | 行业日终轮动 | 北京时间工作日 18:00、21:00，启动补核及日 K 就绪触发 | 通达信日 K 与行业分类（MySQL） | `_fn_rotation_daily` |
| `sector_rotation_backfill` | 行业轮动历史补全 | 仅手动触发，接受可选 `month` | 本地日 K 与复权证据（MySQL） | `_fn_rotation_backfill` |

每个任务条目字段：`key`、`name`、`desc`、`schedule`（人类可读，如"每日 15:30"）、`source`（数据源依赖）、`collect_fn`（统一签名 `fn(ctx)`，返回结果 dict/int，失败抛异常）。

**执行上下文 `TaskContext`**（task_registry 内）：
- `cancel`：threading.Event，置位表示收到停止请求；`ctx.check_cancel()` 供采集器循环检查
- `log(msg)`：追加一条进度日志（带 `{ts, msg}`，超 200 条滚动丢弃最旧）；`ctx.snapshot()` 取快照
- `set_phase()` / `set_file_progress()` / `set_write_progress()`：同步日线当前阶段、文件处理数和最后写入阶段的已提交记录数。任务清单分别返回 `phase`、`file_progress` 和 `write_progress`；切换阶段清空两类计数，失败或中断保留实际终态，避免将文件完成误报为写库完成。
- `set_collection_progress()` 接收采集器发布的当前步骤、实际核对数、目标数和业务计数。日志仍按采集器原频率输出，实时帧单独存于执行上下文。目标未知时 `total=null`，队列中、失败或未核验的单位不计入 `done`。

内存状态表（进程内，服务重启清空）：`{key: {"running": bool, "last_started_at": str, "last_run_at": str, "last_result": dict|None, "last_error": str|None, "cancel_requested": bool, "cancelled": bool, "log": list}}`，由 `trigger_task` / `stop_task` 更新。**daemon 定时触发与手动触发均写入执行历史**（`record_daemon_run`），卡片/历史完整反映两类采集。

**执行历史持久化**（MySQL `task_run_history`，spec 17 新增）：每次触发（手动 `trigger_task` 或 daemon 定时 `record_daemon_run`）写入一条完整生命周期记录，**服务重启不丢**，供查看哪些采集失败/中断需要补救：
- `start_run(task_key, task_name)` → 插入 status=running 记录（started_at 触发开始时间）
- 通达信日线调度门控未通过时，直接写 `status=skipped` 终态，开始与结束时间为检查时间；结果含目标交易日与原因。已确认休市不写任务历史。
- 通达信手动日线导入与停止、运行日志和按日导入记录均在「数据中心 → 日 K」。
- `tdx_file_check` 须传已收盘交易日 `target_date`，复用后台线程、防重入、文件进度与停止事件；切换日期或页面不取消任务。目标日期与最后文件进度在结束后保留，成功、手动停止和异常分别写 `completed` / `cancelled` / `failed` 历史。该任务不参与库存及新鲜度统计，也不启动自动调度或采集失败推送。
- 行业日终轮动与历史补全共用防重入。补全默认检查近 30 个自然日，指定 `month` 时检查该自然月的已收盘交易日。进度按已核对日期计数，分别记录归档、旧记录、部分结果、待就绪及失败。详见 [Spec 117](<../planned (待实现)/117-板块轮动与盘中跟踪SPEC.md>)。
- `finish_run(run_id, status, result, error)` → 更新 finished_at（结束时间）与终态：`completed`（完成）/ `cancelled`（被停止中断）/ `failed`（执行失败）/ `postponed`（等待日K就绪）。
- `record_daemon_run(task_key, task_name, fn)` → daemon 定时采集入口封装（start → 执行 fn → finish；fn 返回含 cancelled 字段标记中断）
- 历史记录失败不阻断采集（吞异常），查询见 `GET /api/local/tasks/history`

### 2.2 后端 API `client/app/task_api.py`

- **`GET /api/local/tasks`** — 列出全部定时任务
  - 响应：`{"code": 200, "data": {"tasks": [任务条目含实时状态与最近日志]}}`
  - 任务条目：`{key, name, desc, schedule, source, running, last_run_at, last_result, last_error, cancel_requested, cancelled, log}`
  - `scope` 记录本轮指定的采集范围。`scope_options` 返回可选的宏观指标组或催化剂发布机构。
  - 历史展示：布尔 `result.skipped` 显示「已跳过」，数字 `skipped` 仅表示跳过标的数量；旧版宏观采集中的 `-1` 显示为子项失败。
  - `log` 为最近最多 50 条 `{ts, msg}`；未知任务 key 不出现；排序按注册表定义顺序
- **`GET /api/local/tasks/history`** — 查询执行历史
  - 参数：`key`（按任务过滤，可选）、`limit`（默认 50）
  - 已退役的 QMT 日 K 任务保留历史。默认查询排除其记录，指定 `key` 或使用 `include_retired=true` 可查。
  - 响应：`{"code": 200, "data": {"history": [{id, task_key, task_name, status, started_at, finished_at, result, error}]}}`
  - 按 id 倒序；`started_at`/`finished_at` 为字符串；`result` 为解析后的 dict
- **`GET /api/local/tasks/collection-status`** 返回七类采集的运行标志、停止请求、范围及最近一条已结束的 `last_attempt`。日 K 只取日线导入结果。总览轮询该接口和单独的库存接口。
- 上述状态接口和任务清单在执行期间返回 `collection_progress`，内容为 `phase`、`unit`、`done`、`total`、`current`、`batch`、`metrics`。任务终态及其实际计数以历史结果为准。
- **`POST /api/local/tasks/<key>/trigger`** — 手动触发某任务
  - 行为：校验 key 存在（否则 404）；同 key 已在运行时返回 200 + `{"triggered": false, "reason": "running"}`。创建 TaskContext 后在后台线程执行 collect_fn(ctx)，执行结果、异常和日志写入状态表及 task_run_history。
  - 定时调度触发时：`run_task(key)` → `trigger_task(key, manual=False)` → **自动检查交易日**，非交易日返回 `{"triggered": false, "reason": "not_trading_day"}`
  - 手动触发由 `trigger_task(key, manual=True)` 接收。盘后分钟任务须传 `start_date`，校验目标交易日已过收盘下载时间且日线覆盖达标。校验失败返回 400 与具体原因。其他任务支持在非交易日手动执行。
  - 手动采集可单独传入 `scope` 对象。财务、新闻、研报使用 `stock_code`，宏观使用 `indicator`，财经日历使用 `start_date` 和 `end_date`，催化剂使用 `source`。启动前校验。按范围执行的记录在 `result.scope` 中保留规范化参数，失败及停止也可查。省略 `scope` 时执行该任务原有范围。
  - 成功：`{"code": 200, "data": {"triggered": true, "key": "tdx_import"}}`
  - 非交易日（定时调度）：`{"code": 200, "data": {"triggered": false, "reason": "not_trading_day"}}`
  - 未知 key：`{"code": 404, "msg": "未知任务: <key>"}`
- **`POST /api/local/tasks/<key>/stop`** — 请求停止正在运行的任务
  - 行为：校验 key 存在（否则 404）；置位任务的 cancel 事件，采集器在下一批/下一只提前退出；运行中标志在退出后复位；未运行的任务返回 `{"stopped": false, "reason": "not_running"}`
  - 成功：`{"code": 200, "data": {"stopped": true, "key": "tdx_import"}}`

### 2.3 数据中心任务入口

- 七项数据任务在对应分类查看状态、来源、运行计划、执行日志与历史，可手动触发及请求停止。日 K 默认使用通达信日线，按日关联导入记录。无日志提示暂无；失败、推迟、跳过和部分失败保留真实原因。
- 数据中心撤销「其他任务」标签及其手动入口。旧 `?dataset=tasks` 地址打开默认的日 K 分类。盘前晨报、盘后复盘在各自页面查看，由后台按计划自动运行，晨报沿用既有飞书推送行为。
- 数据中心的「盘前晨报」「盘后复盘」标签按交易日展示晨报运行结果与复盘归档。缺档日的手动补做复用报表归档入口，可打开对应日期的报表详情。
- 报表的滚动补全由手动任务 `report_backfill` 串行处理。触发只接受 `scope.report_kind` 为 `brief` 或 `review`，范围由后台计算。任务状态通过 `GET /api/local/tasks/report_backfill` 读取，复用停止与运行历史。月历响应带同品种最近一次补全结果。
- `kline_probe` 和 `kline` 退出任务注册表，相应触发与停止接口返回 404。
- 原「定时任务」菜单、页面及专用组件移除。已保存的 `/cron` 地址跳转到数据中心总览。数据缺口提醒直达对应分类。
- 活动任务约 2.5 秒刷新状态及日志，空闲时约 15 秒检查；切换分类或离开页面后停止原轮询。采集记录和日志在面板内滚动；分类栏和页头保持在滚动区域外。窄屏和矮屏采用纵向布局。

### 2.4 不变量 / 边界

- 手动与定时触发使用同一个任务 key 防重入。登记运行状态后才写历史。新闻和财务的单股采集独立于全市场断点。
- **交易日检查**：定时调度触发时（`manual=False`），任务执行前自动判断 `is_trading_day()`，非交易日（周末、法定节假日）自动跳过；手动触发时（`manual=True`）跳过检查，支持任意时间执行；检查失败时默认执行任务，不阻塞调度。
- **维护任务**：`maintenance_only` 随任务清单返回。全市场新闻在数据中心「新闻」分类手动触发，非手动调用返回 `maintenance_only`，不启动任务或写入运行历史。
- 触发函数直接复用各 collector 的 `collect_all()` / `collect()`，**不复制采集逻辑**；采集器通过可选 `cancel_event` / `progress_cb` 参数接入中断与进度（默认 None，向后兼容）。
- 停止是**协作式中断**：置位 cancel 后采集器在下一批/下一只退出，已在执行中的单只/单批会自然完成；多线程采集（研报）会取消未开始的 future。
- 任务状态为进程内存态，服务重启后 `last_run_at` 等清空（展示为空，不报错）；**执行历史持久化在 MySQL 与内存状态解耦**，重启不丢，历史写入失败（MySQL 不可用）不阻断采集。
- **启动收敛孤儿记录**：上一个实例被强杀时正在跑的采集不会写终态，历史表会留下 `status='running'` 且 `finished_at IS NULL` 的孤儿行（前端据此永久显示"运行中"）；启动时调用 `reconcile_orphan_runs()` 统一置为 `cancelled` 并补 `finished_at`（幂等，须早于调度器启动以免误伤真实运行中的采集）。实测清理 20 条遗留记录。
- 未知任务 key 的触发/停止请求必须返回 404（不是静默成功）。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] 后端 `GET /api/local/tasks` 返回七项数据任务和两项报表任务，字段齐全（key/name/desc/schedule/source/状态/日志）。
- [x] `POST /api/local/tasks/tdx_import/trigger` 能触发通达信日线导入，已退役的 `kline_probe` 和 `kline` 的触发及停止接口返回 404。
- [x] 触发未知 key 返回 404；同 key 运行中二次触发返回 `triggered: false`
- [x] `POST /api/local/tasks/<key>/stop` 能请求停止运行中任务（collect_fn 收到 cancel 信号，状态标记 `cancelled: true`）；未运行任务返回 `stopped: false`
- [x] `tdx_file_check` 作为手动后台任务保留日期、文件进度和终态；跨请求继续执行，重复启动被拒绝，手动停止记录中断而非失败。页面跨日期和重新进入恢复状态，页头可手动停止。
- [x] 采集器 `collect_all` 支持 `cancel_event`（置位后提前退出返回 `cancelled: true`）与 `progress_cb`（每批上报）
- [x] 触发/停止任务后 `task_run_history` 持久化记录**开始时间 + 结束时间 + 终态**（completed/cancelled/failed）；`GET /api/local/tasks/history` 可查（含 result 解析、按 key 过滤、id 倒序）
- [x] 七项数据任务可从数据中心访问，旧 `/cron` 地址进入总览，旧「其他任务」地址打开日 K。
- [x] 启停、实时日志、历史及错误原因可查看；部分失败仍明确显示。
- [x] 常规、窄屏和矮屏可滚动记录，不带动分类栏；切换任务后停止原轮询。
- [x] 启动时收敛遗留 `running` 历史记录（`reconcile_orphan_runs`，pytest 3 用例：清 running / 不动终态 / 幂等）
- [x] 类型检查 + 测试全绿（后端 pytest + 前端 vitest）；行为不变的改动不得让既有测试变红
- [x] 文档 / 示例已同步（CLAUDE.md 进度表、tests/README.md、本 spec 状态）

## 4. 实现锚点（implemented 时填）

- 实现：`client/services/task_registry.py`（TaskContext + 注册表 + trigger/stop + 日志 + 历史写入）、`client/services/task_history_storage.py`（task_run_history 表读写 + `reconcile_orphan_runs` 启动收敛孤儿记录）、`client/app/task_api.py`（GET /api/local/tasks、GET /tasks/history、POST /tasks/<key>/trigger、POST /tasks/<key>/stop）、`client/app/server.py`（task_bp 注册 + 启动期孤儿记录收敛）、各采集器（kline/financial/news/report/macro/calendar/catalyst 的 `cancel_event`/`progress_cb` 支持）、`client/ui/src/pages/DataCenterPage.vue`、`client/ui/src/components/data-center/`、`client/ui/src/api/tasks.ts`、`client/ui/src/router/index.ts`（旧入口跳转）
- 测试：`tests/test_task_api.py`（13 用例，含 stop/日志/历史）、`tests/test_task_history_storage.py`（12 用例，含 `reconcile_orphan_runs` 3 用例）、`tests/test_kline_collector.py`（16 用例，含 cancel/progress/backfill）、前端 `client/ui/src/pages/__tests__/{DataCenterPage,DataCenterCatalog}.test.ts` 与 `client/ui/src/components/data-center/__tests__/taskFormat.test.ts`、`client/ui/src/api/tasks.test.ts`（5 用例）
- 文档 / 示例：`spec/README.md`、`CLAUDE.md`、`tests/README.md`、`Mysql/QTrader.sql`

## 5. 兼容性影响

- **公共 import / API 路径**：新增 `task_registry` / `task_api` / `task_history_storage` 模块，不影响既有模块；`market_api.py` 现有各 collect 端点**保留不动**（任务中心 trigger 内部复用同一 collect 函数，二者并存）。
- **弃用**：独立前端任务管理页由数据中心替代；后端调度和任务 API 保留。
- **v2 可选增强**：daemon 定时触发结果接入统一状态表/历史（各 collector `_collect_round` 上报）；定时规则可配置/启停。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-10 | 初稿：定时任务中心 spec（统一任务注册表 + GET /tasks + POST /tasks/<key>/trigger + 前端定时任务页） | - |
| 2026-08-10 | 落地迁入 implemented：task_registry + task_api + server 注册 + 前端 CronPage/路由/菜单，后端 7 用例 + 前端 3 用例全绿（pytest 692 / vitest 76） | - |
| 2026-08-10 | 增强：执行日志（TaskContext.log + tasks 返回最近 50 条）+ 中断（POST /tasks/<key>/stop，各采集器接入 cancel_event/progress_cb 协作式中断）；前端"停止"按钮 + 执行日志区 + 运行中每 2s 轮询实时刷新；后端 task_api 7→11、kline_collector 13→15、前端 tasks.test 3→4 | - |
| 2026-08-10 | 采集历史持久化：新增 MySQL `task_run_history`（start_run 记录开始时间 → finish_run 更新结束时间与终态 completed/cancelled/failed）+ `GET /api/local/tasks/history` 查询 + 前端公共面板"采集历史"标签（时间/状态/结果）；历史写入失败不阻断采集；后端 +7（task_history_storage 5 + task_api 2）、前端 +1（tasks.test 4→5） | - |
| 2026-08-11 | 历史展示增强：任务卡片新增"上次采集 开始~结束+耗时"、"结果中文标签"、"采集历史区（该任务最近 5 次记录，直接可见是否曾采集/中断/失败）"；task_registry 状态加 `last_started_at`（触发开始时间）随 /tasks 返回 | - |
| 2026-08-11 | **daemon 定时触发接入执行历史**：新增 `record_daemon_run`，7 个采集器定时守护线程（kline/financial/news/report/calendar/catalyst/macro）全部接入，每日自动采集也写 task_run_history（修复：卡片之前只显示手动触发，daemon 自动采集不可见） | - |
| 2026-08-22 | **工作日调度 + 交易日检查**：修改 CRON_JOBS 为工作日调度（mon-fri）；trigger_task 添加 manual 参数，手动触发时跳过交易日检查；任务执行前自动判断 is_trading_day()，非交易日自动跳过；手动触发 API 传入 manual=True，支持任意时间执行；更新 TASKS 的 schedule 描述为"工作日 XX:XX" | - |
| 2026-09-23 | **布局整改（方案 A 主从工作台）**：卡片矩阵（300px 卡片 + 卡内固定高历史滚动 + 底部 210px 日志面板，实测卡片区被压到 ~370px、按钮被挤出首屏）→ 左任务列表 + 右详情（日志/历史标签页）；看板收成汇总条 + 明细按需展开（行点击联动、note 直显、数据截至语义拆分、最旧成功采集）；状态语义分离（**部分失败/部分中断**，修复"失败 63 仍标成功"）；耗时毫秒人化 + 千分位 + 去时间戳断行 + `—` 占位；自适应轮询（运行 2.5s / 空闲 15s，历史按需）；新增 `taskFormat.ts` / `TaskListPanel` / `TaskDetailPanel` / `TaskStatusBadge`，前端 cron 相关 +61 用例；**启动收敛孤儿采集记录** `reconcile_orphan_runs`（实测清理 20 条遗留 `running` → `cancelled`）+ pytest 3 用例 | - |
