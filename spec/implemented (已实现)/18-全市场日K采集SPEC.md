# 18-全市场日K采集 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-08-11
- **负责人**：Claude Code + 用户

本页保留早期 QMT 采集迁移及真实日 K 质量规则。现行入库通过 [103 通达信导入](103-通达信本地文件导入与MySQL备源SPEC.md)，历史任务回查见 [98](98-数据采集完整性与中断恢复SPEC.md)。下述 HTTP 采集和 15:30 调度为历史实现。

## 1. 背景 / 目标

原 QMT 内嵌策略 `QMT_DAILY_KLINE_COLLECT`（qmt_collect/qmt_daily_kline_collect.py）每日 15:30 采集全市场日K写 `trade_stock_daily`，但**与 `CY_QMT_API.py`（HTTP 桥接服务）在 QMT 策略运行时中互相阻塞**（CY_QMT_API 常驻 tornado 占用策略线程，导致采集策略无法自动运行），日K自动采集经常悄悄停摆。

目标：用 **HTTP 桥接（QmtHttpSource）替代 QMT 内嵌策略**——采集在 Flask 服务侧通过 HTTP 调 CY_QMT_API 拉日K写库，与 CY_QMT_API 构成客户端-服务端关系，**不占用 QMT 策略线程**，彻底解决阻塞冲突，支持每日定时 + 手动触发 + 历史回补 + 中断。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 采集器 `client/services/kline_collector.py`

- `KlineCollector().collect_all(codes=None, cancel_event=None, progress_cb=None, backfill_start=None) -> dict`
  - 数据源：QmtHttpSource（HTTP 桥接，显式前复权 `dividend_type='front'`，与表注释一致）
  - 增量：有历史股票拉最近 `INCREMENT_COUNT=40` 根，本地按库中 `MAX(trade_date)` 过滤只写新增交易日
  - 全量：无历史（新股）拉 `FULL_COUNT=800` 根（约 3 年，对齐现有 2023 起数据）
  - **回补** `backfill_start`：过滤下限提到该日前一天，补回被删除/缺失的历史日期（已有日期幂等覆盖）
  - **中断** `cancel_event`：置位后当前批次完成即提前退出，返回 `cancelled: true`
  - **进度** `progress_cb`：每批完成上报
  - 换手率口径对齐 qmt_daily_kline_collect：`volume(手)×100 / 流通股本(股) × 100`（流通股本走 `/api/data/instrumentdetail` 批量）
  - 返回：`{"collected", "skipped", "failed", "cancelled", "elapsed_ms", "refused_rows", "placeholder_days"}`

### 2.1.1 **占位数据护栏（2026-09-24 新增，P0 数据正确性）**

背景：QMT 的 `get_market_data_ex` **只读终端本地缓存、不回流**（回源只有
`xtdata.download_history_data`，桥接暴露为 `/api/data/download_history`）；对**本地无缓存的日期**
它不报错，而是返回"占位数据"（四价相等、量额全 0）。日K批量快路径起初既没预下载、也不校验，
导致**占位行被当真实行情入库**。

**事故范围（2026-09-24 全库扫描，实测）**：2026-08-12 ~ 09-23 共 **18 个交易日**占位率 66%~86%
（每个坏日只有约 900~1,200 只有真实数据），即最近 1.5 个月的日K 大面积不可信——
连带盘后复盘涨跌幅全 `+0.00%`（`deviation` 态结构性无法产生）、看板覆盖率假绿（`6889/6889` `正常`）、
该区间的回测/形态雷达/AI 信号评审结论无效。实测根因与修复验证：对同一只股票先
`download_history` 再读，`volume` 由 0 → 467,324、`close` 由 9.13（占位）→ 8.71（真实）。

- **根因修复**：`get_batch_kline(..., repair_placeholder=True)` —— 采集路径必须先下载再读。
  检测到占位行的股票 → `download_history_batch` 补下载 → **重取一次**。
  桥接 `/api/data/batch_download_history` 在现网 QMT 终端返回 `ok:False（无法连接行情服务）`，
  故实现**批量返回成功 0 只时自动回退逐只并行下载**（`/api/data/download_history`，4 并发）。
- **补下载预算按"整轮"计**：`collect_all(repair_budget=300)` 创建**跨批次共享**的预算对象传给
  `get_batch_kline(repair_budget=...)`；否则上限会变成"每批 300 只"（137 批 → 数万次下载）。
  预算耗尽后由日级闸门拒写，宁可"显式拒写"也不要"静默写假数据"或"跑到天亮"。
- **纵深防御（日级闸门）** `client/services/kline_quality.py::split_refused_days`：
  单行判据 `volume<=0 且四价相等`（真实停牌股也是该形态，故单行不可直接丢）；
  按交易日分组，占位率 **> 20% 且样本 ≥ 10 行** → 判定"源端当日未就绪"，**该日整日拒写**，
  行数计入 `refused_rows`、日期进 `placeholder_days`，并打 `[WARN]` 日志提示补 QMT 数据后重采。
  正常交易日只有 ~0.2% 停牌占位，不会误杀。
- **回补是唯一能修坏行的手段**：占位行**日期已存在**，日常增量按 `trade_date > 库内最新` 过滤会把它们
  当"已采过"跳过（实测某轮：写 0 条 / 跳过 6889 只）→ 必须 `backfill_start` 提前过滤下限做幂等覆盖。
- **不再静默**：任务结果新增 `refused_rows` / `placeholder_days` / `repaired`，定时任务页历史与结果摘要可见。
- **手动入口支持回补**：`POST /api/local/market/kline/collect-all?backfill_start=YYYY-MM-DD`
  （此前只能改 Python 调用，能力有、入口没有）；非法/未来日期返回 400。
- **源端就绪探测**：`demo/check_kline_source.py`（只读抽样 200 只 × 区间，报告每交易日真实/占位比例，
  退出码 0/1 表示"可以回补/先补数据"）——修数据前必须先确认源端，否则回补只会把占位行再写一遍。

**实测修复（2026-09-24）**：用户在 QMT 终端补数据后，源端 08-12~09-22 全部 ≥99% 真实；
`collect_all(backfill_start=2026-08-12, repair_placeholder=False)` 用 **116 秒重写 206,670 行**，
日级闸门精确拦下唯一未就绪的 09-23（`refused_rows=6889`）；复扫后 08-05 以来 36 个交易日
**仅剩 09-23 一个坏日**。

### 2.2 写入目标 `trade_stock_daily`

- 幂等写入（`INSERT ... ON DUPLICATE KEY UPDATE`），字段：stock_code/trade_date/open/high/low/close/volume/amount/turnover_rate

### 2.3 定时 + 手动触发

- daemon：每日 15:30（`start_kline_collector`，server.py 挂载），触发写 `task_run_history`（spec 17 `record_daemon_run`）
- 手动：`POST /api/local/market/kline/collect-all`（market_api.py 后台线程）

## 3. 验收标准

- [x] 全市场增量采集写 `trade_stock_daily`，前复权 + 换手率口径正确
- [x] `backfill_start` 能回补被删除的历史日期（已有日期幂等覆盖不重复）
- [x] `cancel_event` 置位后提前退出返回 `cancelled: true`；`progress_cb` 每批上报
- [x] 与 CY_QMT_API 无阻塞冲突（客户端-服务端关系，不占 QMT 策略线程）
- [x] daemon 定时触发写入 `task_run_history`（spec 17 历史可见）
- [x] **占位数据不入库**：源端未就绪的交易日被日级闸门整日拒写（`refused_rows`/`placeholder_days` 可见），正常日少量停牌占位不误杀
- [x] **下载先于读取**：采集路径对占位股票补 `download_history` 后重取；批量路由不可用时自动回退逐只并行下载；补下载预算**按整轮**计（跨批次共享）
- [x] **回补可修坏行**：`backfill_start` 幂等覆盖"日期存在但内容是占位"的行；手动入口 `POST /kline/collect-all?backfill_start=` 可用（非法/未来日期 400）
- [x] **源端可探测**：`demo/check_kline_source.py` 抽样报告每交易日真实/占位比例并给出是否可回补的结论
- [x] 测试全绿 + 文档同步

## 4. 实现锚点

- 实现：`client/services/kline_collector.py`、`client/services/kline_quality.py`（占位行识别 + 日级闸门，纯函数）、`client/services/qmt_quote_api.py`（`get_batch_kline(repair_placeholder=..., repair_budget=...)`、`download_history_batch` 含逐只回退、`_fetch_batch_map`）、`client/app/market_api.py`（`/kline/collect-all` 支持 `backfill_start`）、`client/app/server.py`（daemon 挂载）
- 工具：`demo/check_kline_source.py`（源端就绪探测，只读抽样）
- 测试：`tests/test_kline_collector.py`（20 用例，含占位护栏 3 例 + 预算共享 1 例）、`tests/test_kline_quality.py`（15 用例）、`tests/test_regression.py`（+= 采集入口 3 例）
- 文档 / 示例：`CLAUDE.md`、`tests/README.md`

## 5. 兼容性影响

- QMT 内嵌 `QMT_DAILY_KLINE_COLLECT` 策略**停用**（不再需要，避免与 CY_QMT_API 冲突）；`trade_stock_daily` 表结构不变，历史数据兼容
- `market_api.py` 既有接口不变，新增 `/kline/collect-all`
- `collect_all` 返回新增两个键（`refused_rows` / `placeholder_days`），既有键语义不变

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-10 | 初版：HTTP 桥接日K采集器替代 QMT 内嵌策略（解决 CY_QMT_API 阻塞冲突）+ 每日 15:30 daemon + /kline/collect-all 手动触发 | - |
| 2026-08-10 | 增强：`backfill_start` 历史回补（补回删除/缺失日期）+ `cancel_event`/`progress_cb` 中断与进度 | - |
| 2026-08-11 | daemon 定时触发接入 `task_run_history`（spec 17），自动采集在定时任务中心可见 | - |
| 2026-09-24 | **占位数据 P0 修复**：查复盘"涨跌幅全 +0.00%"时发现 09-21/09-23 两天各 85% 的行是 QMT 占位数据（四价相等、量额全 0）被当真实行情入库；根因是日K批量路径缺 `download_history` 预下载（分钟路径早注明该坑）；新增 `kline_quality.py` 日级闸门（占位率 >20% 整日拒写）+ `get_batch_kline(repair_placeholder=True)` 定向补下载后重取（批量路由不可用时回退逐只 4 并发）+ 结果暴露 `refused_rows`/`placeholder_days`；回补 09-21~09-23 | - |
