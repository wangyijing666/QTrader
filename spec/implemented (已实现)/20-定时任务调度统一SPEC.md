# 20-定时任务调度统一SPEC

- **状态**：implemented
- **领域（feature-domain）**：system / scheduling
- **更新于**：2026-11-15
- **负责人**：QTrader

## 1. 背景 / 目标

当前定时采集全部是 `server.py main()` 里逐个启动的 `while True + time.sleep(60)` 守护线程（日K 15:30、财务 15:40、新闻 15:10、宏观 09:00、研报 08:00、日历 09:00、催化剂 周一 09:10），每个 collector 各自实现 `_collected_today() / _collected_this_week()` 的"错失窗口检查"。缺陷：

- 调度逻辑散落 7+ 文件，`server.py` 启动段冗长；
- 无 cron 表达、无 `misfire_grace_time` 补跑、无 `coalesce` 合并；
- 重启错过窗口的补跑逻辑各写各的，重复且易漏；
- 与 17-定时任务中心SPEC（任务注册表 + `/trigger` 手动触发 + `task_run_history`）并存但执行层各自为政。

目标：**统一调度执行层**——定时触发统一由 APScheduler 驱动，手动触发仍走 17 的任务注册表，两条路径共用同一执行入口。17 管"任务是什么、手动怎么触发、历史怎么记"，本 spec 管"到点由谁触发"。

## 2. 契约（对外行为，必须稳定的那部分）

- **输入 / 接口**：
  - 新增 `client/services/task_scheduler.py`：基于 `APScheduler BackgroundScheduler`（`requirements.txt` 增加 `APScheduler`）。
  - 暴露 `start_scheduler()`：启动时注册全部定时任务；`shutdown_scheduler()`：停止。
  - 定时任务 cron 表达统一集中定义（采集和报表 job 名与 Spec 17 注册表 key 一致）。全市场新闻仅手动触发，`kline_probe` 和 `kline` 已退役。晨报在交易日 08:45 自动生成及推送，复盘在交易日 15:50 启动，通达信导入覆盖达标后补跑推迟的复盘。
  - 全市场日 K 由 `tdx_import` 在北京时间 17:00 触发。核验交易日后检查本机日线，覆盖不足时启动通达信下载，核验通过后增量写入 MySQL。详见 spec 103 §4.1。
  - 行业日终轮动 `sector_rotation_daily` 在北京时间工作日 18:00、21:00 运行。服务启动后补核近 7 个自然日。定时和恢复任务仅计算已核验收盘日，同时接收通达信最近已验收但尚未处理的日期。按月历史补全通过数据中心手动触发。详见 [Spec 117](<../planned (待实现)/117-板块轮动与盘中跟踪SPEC.md>)。
  - 定时触发回调统一调 `task_registry.run_task(key)`（17 现有执行入口），`task_run_history` 记录逻辑不变。
  - 独立的盘中快讯 `watch_fast_news` 每两分钟触发一次，由采集函数校验交易日及精确交易时段。盘后 `watch_fast_news_backfill` 自 15:05 每五分钟处理一段当日已记录缺口，到 16:55 为止。两者互斥且各最多一个实例，不进入 17 采集任务清单或历史；失败记录到应用日志。快讯契约见 `09-02-新闻采集MySQL方案SPEC.md` §2.6。
- **输出 / 行为**：
  - 到点自动触发采集，`misfire_grace_time`（默认 60s）内补跑错失的触发，`coalesce=True` 合并积压触发。
  - SimScheduler 与缓存预热也纳入同一调度器（cron 表达：`sim` 用时刻窗口逻辑、`prewarm` 启动后 5s 一次）。
  - 心跳线程（60s 连接检查）**不纳入**任务调度，保持独立（见 06 体系）。
- **不变量 / 边界**：
  - 任务 key、`GET /api/local/tasks` 清单、`POST /api/local/tasks/<key>/trigger` 手动触发端点、`task_run_history` 字段——全部不变（17 契约锁住）。
  - 采集幂等（INSERT...ON DUPLICATE KEY UPDATE）不变，调度改为集中式不改变写库语义。
  - 一个任务同一时刻只跑一个实例（APScheduler 默认），避免并发重复采集。
- **已知可疑行为**：
  - 各 collector 现有的 `_collected_today()` 补跑检查属临时补丁，由 `misfire_grace_time + coalesce` 取代，实现时删除。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `client/services/task_scheduler.py` 用 APScheduler 集中注册 7 采集 + SimScheduler + 缓存预热，`server.py` 不再手写 `while sleep` 采集循环（心跳线程除外）。
- [x] 定时触发与手动触发共用 `task_registry.run_task`，`task_run_history` 记录 7 任务不缺失。
- [x] 独立快讯轮询按两分钟单实例注册；全市场 `news` 不注册自动调度，手动触发入口不变。
- [x] `tests/test_task_scheduler.py` 覆盖：
  - [x] cron 表达注册后按计划触发（用秒级间隔测试 job 执行）。
  - [x] `misfire_grace_time`：错失触发在宽限期内补跑。
  - [x] `coalesce=True`：积压的多次错失合并为一次执行。
  - [x] 同一任务并发不重复执行（单实例）。
- [x] 全量回归：现有采集测试、`task_run_history` 相关测试、`server.py` 启动流程测试全绿；**既有测试不得变红**。
- [x] 类型检查 + 测试全绿；文档（本 spec + `spec/README.md`）同步。

## 4. 实现锚点（implemented 时填）

- 实现：`client/services/task_scheduler.py::start_scheduler / shutdown_scheduler / get_scheduler / set_sim_scheduler`；改造 `client/app/server.py::main`（统一定时调度块）；`client/services/task_registry.py::run_task`（= trigger_task 契约别名）；删除 7 个 collector 的 `_loop`/`start_xxx_collector` 与 catalyst 补跑检查
- 测试：`tests/test_task_scheduler.py`（12 用例）；全量 848 用例全绿（1 个预存失败 `test_qmt_http_source_methods::TestGetOrders` 与本次无关）
- 文档：本 spec、`spec/README.md`、`tests/README.md`、`requirements.txt`（apscheduler==3.11.3）

## 5. 兼容性影响

- **公共 import / API 路径**：新增 `task_scheduler.py`；`task_registry` 的 `run_task` 签名保持不变；`/api/local/tasks` 相关端点不变。
- **弃用**：各 collector 的 `_collected_today()/_collected_this_week()` 错失检查随实现删除（由调度器 misfire 机制取代）。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-13 | 初稿（框架评审缺陷落地：定时任务手写 sleep 循环散布，与 17 任务注册表并存但执行层各自为政） | - |
| 2026-08-13 | **实现落地**：APScheduler 3.11.3 集中注册 7 采集 cron + 模拟盘 tick 60s + 缓存预热 date job；`run_task = trigger_task` 统一定时/手动触发（防重入 + task_run_history 历史 + misfire_grace_time=60/coalesce）；server.py 删除 7 个 `while sleep` 守护线程启动；删除 7 个 collector 的 `_loop`/`start_xxx_collector` 与 catalyst 本周已采补跑检查（financial/report 的 `_next_collect_seconds`/`_collect_round` 保留——测试引用）；12 用例 + 全量 848 全绿 | - |
