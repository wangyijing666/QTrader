# 数据补充告警 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / system
- **更新于**：2026-10-24
- **负责人**：QTrader

## 1. 背景 / 目标

采集类定时任务（日K/财务/新闻/宏观/研报/财经日历/催化剂）由 APScheduler 在工作日固定时刻驱动（spec 17/20）。
**软件关闭期间这些时刻不会执行，且没有任何补偿机制**：进程重启后调度器不会追溯跑过去的日子，
用户只能靠肉眼发现"日K只到几天前"，才会去「定时任务」页手动触发采集。

实测痛点（2026-09-23 复盘）：服务器 9/22~9/23 停机，重启后 `trade_stock_daily` 最新交易日停在
`2026-09-21`，`task_run_history` 最后一批采集也是 9/21，但界面无任何提示，数据静默缺失。

本契约要求：**进程启动时做一次数据完整性自检，发现缺口就在启动窗口/日志/前端弹窗告知用户，
引导其到「数据中心」手动补充**。本契约只做"发现 + 告知"，**不自动补采**（补采动作由用户显式触发，
避免启动即跑全市场重任务），也**不自动推送飞书告警**。

## 2. 契约（对外行为，必须稳定的那部分）

启动自检与通知订阅是跨页面状态。未读数量、通知列表和数据缺口通过 `getGlobal` 读取，普通切页不得取消。请求失败须保留明确的未核实状态，不得把异常解释为没有缺口或没有未读消息。

### 2.1 检测服务 `client/services/data_gap_alert.py`

- **输入 / 接口**
  - `detect_data_gaps(now=None, is_td=None, query_fn=None) -> dict`
    - `now`：`datetime`，缺省 `datetime.now()`（可注入，便于测试）
    - `is_td`：`(date) -> bool` 交易日判定，缺省 `trading_calendar.is_trading_day`
    - `query_fn`：`(sql, params) -> list[dict]`，缺省 DB 连接池；测试注入假实现
  - `startup_gap_report() -> dict`：启动期入口，内部 `detect_data_gaps()` + 日志 + stdout 打印，**永不抛异常**
- **输出 / 行为**（`detect_data_gaps` 返回结构，字段稳定）

  ```json
  {
    "checked_at": "2026-09-23 17:25:00",
    "expected_date": "2026-09-23",
    "has_gap": true,
    "gap_count": 2,
    "gaps": [
      {
        "task_key": "tdx_import",
        "task_name": "通达信文件导入",
        "kind": "kline",
        "last_date": "2026-09-21",
        "expected_date": "2026-09-23",
        "missing_days": ["2026-09-22", "2026-09-23"],
        "missing_count": 2,
        "message": "日K数据缺 2 个交易日（2026-09-22 ~ 2026-09-23），最后入库 2026-09-21",
        "suggest": "到「数据中心」导入本机通达信日线"
      }
    ],
    "message": "检测到 2 项数据待补充（软件关闭期间漏采），请到「数据中心」手动触发采集补全。"
  }
  ```

  `has_gap=false` 时 `gaps=[]`、`gap_count=0`、`message="数据完整"`。

- **每个任务的"应采集日"** 由该任务自己的调度时刻决定（`_expected_date_for`，使用与调度器共用的 `collection_schedule.TASK_SCHEDULE`）：
  - 当日已过该任务调度时刻 → 应采集日 = 当日（若是交易日）；未到 → 应采集日 = 往前最近交易日
  - `financial` 为每周一 07:00，`catalyst` 为每周一 09:10：应采集日 = 最近一个已到点的周一；该周一非交易日时不判缺口
  - 仅手动触发的全市场新闻无应采集日，不产生定时缺口
  - 通达信日K的应采集日同时作为顶层 `expected_date`（headline 日期）
- **缺口判据**
  - `tdx_import`：`SELECT MAX(trade_date) FROM trade_stock_daily` < 应采集日 → 日K缺口（`kind=kline`），
    `missing_days` = `(last, expected]` 区间内的交易日（用 `is_td` 过滤）
  - 其它任务比较最近一次整轮成功的开始日期与应采集日。只计入已结束、无失败的完整采集。指定范围的手动采集单独保留执行记录。
- **不变量 / 边界**
  - **从未采集过的数据源不告警**（`last_date is None` → 跳过）：新装环境/未启用任务不该被报成"缺全部历史"
  - **回看窗口上限 60 天**：停机很久时 `missing_days` 只列最近 60 天内的交易日，避免长列表
  - **只读检测**：不改任何业务表；DB 不可用时返回 `has_gap=false` + `error` 字段，**不阻断启动**
  - 非交易日启动（周末/节假日）不产生周末缺口（`is_td` 过滤）
  - 同一天重复调用结果幂等（无状态、无缓存）
- **已知可疑行为**：无

### 2.2 启动期告知

- `server.py main()` 在启动调度器/缓存维护之后调用 `startup_gap_report()`
- 有缺口：`logger.warning("[ALERT] ...")` 逐条输出 + 启动窗口 `print` 摘要（用户可见"去数据中心补充"）
- 无缺口：`logger.info("[ALERT] 数据完整性检查通过（应采集至 %s）")`
- 启动自检不调用 `alert_router.alert()`，飞书不会因为项目重启自动收到数据缺口告警
- 自检自身异常只记录，不影响服务启动

### 2.3 查询 API

- `GET /api/local/tasks/gaps` → `{"code":200,"data":<2.1 结构>}`
- 与既有 `/api/local/tasks`、`/api/local/tasks/history`、`/api/local/tasks/<key>/trigger` 并存，无路由冲突

### 2.4 前端告知（重启后首次打开）

- `AppLayout` 挂载时 `gapAlertStore.init()` → 拉 `/api/local/tasks/gaps`
- `has_gap=true` → 全局弹窗 `DataGapAlertModal`：标题「数据补充提醒」+ 缺口清单（任务名/最后日期/缺失天数/建议）
  + 日线缺口跳 `/data-center`，财务、新闻、宏观、研报、财经日历和催化剂分别跳数据中心对应分类，未知分类跳总览，另有「稍后处理」。研报核对近 7 天发布清单；财经日历回查过去 7 天的公布值并更新未来 30 天；催化剂核对已接入的发布机构排期。
- **只在项目重启后告知**：`dismiss` 写入 `sessionStorage`（键含 `expected_date`），
  同一浏览器会话内刷新不重复弹；关闭浏览器/次日再开（或服务重启后 `expected_date` 变化）会再次告知
- 拉取失败静默（不打扰用户，不影响主界面）

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `detect_data_gaps` 返回结构含 `has_gap/gap_count/gaps[]/expected_date/checked_at/message`
- [x] 日K最新交易日落后于应采集日 → 报 kline 缺口且 `missing_days` 为区间内交易日（跳过周末）
- [x] 定时数据源（如 `macro`）最近成功采集日落后 → 报对应 task 缺口
- [x] 全市场新闻只手动补采，即使最近成功记录落后，也不报告定时缺口。
- [x] 从未采集（`MAX(...) IS NULL`）不告警
- [x] 数据已补齐（`last_date == expected_date`）→ `has_gap=false`
- [x] 应采集日按各任务调度时刻回退（当日未到 17:00 时日K应采集日 = 上一交易日）
- [x] DB 异常 → `has_gap=false` + `error`，不抛异常；`startup_gap_report()` 永不抛
- [x] 启动自检发现缺口时只写日志/启动窗口并供前端查询，不自动推送飞书告警
- [x] `GET /api/local/tasks/gaps` 200 且字段齐全
- [x] 前端：store 拉取/去重/`sessionStorage` 抑制 + 弹窗渲染/空数据边界/「去补充」跳转，均有测试
- [x] 类型检查 + 测试全绿；行为不变的改动不得让既有测试变红
- [x] 文档 / 示例已同步

## 4. 风险与前置依赖（建议填写）

- **前置依赖**：`trading_calendar.is_trading_day`（交易日）、`db_pool.execute_query`（MySQL 连接池）、
  `task_registry.TASKS`（任务清单与名称）、`task_run_history` 表（spec 17）、`trade_stock_daily`（spec 18）
- **风险等级**：低
- **主要风险**：① 交易日历缓存缺失时退化为"周末判定"，节假日可能误报（缓解：仅影响提示文案，不触发任何写操作）；
  ② 任务历史表为空/被清理时漏报（缓解：宁可漏报不误报，符合"从未采集不告警"边界）
- **缓解措施**：检测全程只读 + 异常兜底返回 `has_gap=false`；检测逻辑纯函数化（注入 `now`/`is_td`/`query_fn`）便于单测
- **预计工作量**：0.5 人天

## 5. 实现锚点（implemented 时填）

- 实现：
  - `client/services/data_gap_alert.py::detect_data_gaps`
  - `client/services/data_gap_alert.py::startup_gap_report`
  - `client/services/data_gap_alert.py::_expected_date_for`
  - `client/app/task_api.py::tasks_gaps`（`GET /api/local/tasks/gaps`）
  - `client/app/server.py::main`（启动期调用 `startup_gap_report()`）
  - `client/ui/src/stores/gapAlert.ts`（Pinia store：拉取 + 会话级抑制）
  - `client/ui/src/components/layout/DataGapAlertModal.vue`（全局弹窗）
  - `client/ui/src/components/layout/AppLayout.vue`（挂载 + 初始化）
  - `client/ui/src/api/tasks.ts::getDataGaps`
- 测试：
  - `tests/test_data_gap_alert.py`（检测/边界/API/启动告知）
  - `client/ui/src/stores/gapAlert.test.ts`
  - `client/ui/src/components/layout/__tests__/DataGapAlertModal.test.ts`
  - `client/ui/src/api/tasks.test.ts`（`getDataGaps` 用例）
- 文档 / 示例：本 spec；`spec/README.md` 索引

## 6. 兼容性影响

- **公共 import / API 路径**：**新增**，无破坏性变更
  - 新增模块 `client.services.data_gap_alert`
  - 新增端点 `GET /api/local/tasks/gaps`（既有 tasks 端点行为不变）
  - 新增前端 `gapAlert` store / `DataGapAlertModal` 组件 / `getDataGaps` API
  - `server.py main()` 启动序列新增一步自检（失败不影响启动）
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿 + 落地（启动自检 / 查询 API / 前端弹窗 / 测试） | - |
| 2026-10-24 | 启动自检取消自动飞书告警；保留日志、启动窗口、前端弹窗与手动补采提示 | - |
