# 系统健康检查 SPEC

- **状态**：implemented
- **领域（feature-domain）**：system
- **更新于**：2026-12-04
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §11（P1）

## 1. 背景 / 目标

我方目前只有**两个单点**健康信息：

- `GET /api/local/account/health` → 只有 QMT 连接心跳（`{connected, last_check, source}`）
- `GET /metrics` → Prometheus 指标（供监控系统抓取，人不可读）

**没有"组件体检面板"**：MySQL 是否可连、调度器是否在跑、采集数据是否新鲜、LLM 是否配置、飞书通道是否就绪、告警是否在积压、日志能否写——这些散落在各处，出问题时只能逐个猜。

参考项目用 `GET /health → [{item, value, status}]`（`status ∈ OK/WARN/ERROR`）一屏说清。本 spec 落同一契约，并补上体检结论**写日志**。启动体检只记录状态，不自动推送飞书；用户手动体检时仍可经 spec 50 告警路由推送。

## 2. 契约（对外行为，必须稳定的那部分）

设置页的体检项依据卡片可用宽度排版，窄窗口将结果与详情分行，保留标签、状态和完整说明。

### 2.1 服务 `client/services/system_health.py`

```python
check_health(probes=None, now=None) -> dict
startup_health_report() -> dict      # 启动期：体检 + 日志，不自动告警，永不抛
notify_health_errors(report) -> list[str]  # 手动体检：推送 error 项，返回异常项名称
```

**输出结构**：
```json
{"checked_at": "2026-09-23 20:10:00",
 "overall": "warn",
 "summary": {"ok": 6, "warn": 2, "error": 0, "unknown": 0},
 "items": [{"item": "mysql", "label": "MySQL", "status": "ok",
            "value": "1ms", "detail": null}]}
```

- `status ∈ ok | warn | error | unknown`；`overall` = 最差等级（`error > warn > unknown > ok`）
- **每个探测点独立兜底**：抛异常 → 该项 `status="error"`、`detail` 带原因；**整体不抛**
- `probes` 可注入（测试用）：`{name: callable() -> dict}`；缺省用内置探测表

**内置探测点（9 项）**：

| item | 判据 | ok / warn / error |
|---|---|---|
| `mysql` | 连接池 `SELECT 1` | 通 → ok（value=延迟 ms）；异常 → error |
| `qmt` | `QmtHttpClient.check_connection()` | 通 → ok；否则 error |
| `datasource` | `DataSourceManager().active` | 非 stub → ok；stub → error |
| `scheduler` | `task_scheduler.get_scheduler()` | 运行中 → ok（value=任务数 + 下次触发）；未启动 → error |
| `data` | **复用 spec 47 `build_inventory()`** | stale=0 → ok；warn>0 → warn；stale>0 → error |
| `alerts` | **复用 spec 50 `get_stats()`** | failed=0 且 pending 空 → ok；pending>0 → warn；failed>0 → error |
| `llm` | `agent.is_agent_ready()` | ready → ok；否则 warn（可能只是未配 Key） |
| `logs` | `logging_setup.get_log_path()` 存在且可写；体积 < max_bytes | 正常 → ok；接近上限（≥80%）→ warn；不可写 → error |
| `ws` | `market_ws` 已注册（`register_ws` 调用过） | 已注册 → ok；否则 warn |

### 2.2 启动期告知

`startup_health_report()`：
- 体检 → 日志（`[HEALTH]` 前缀，每项一行 + overall 摘要）
- 任意 overall 均只写日志并返回结果，**不调用 `alert_router.alert()`**
- **永不抛异常**（启动链路不允许被体检打断）

`server.py::main()` 在启动序列中调用；飞书已弃用，体检只汇总在用组件。

### 2.3 API `client/app/system_api.py`（prefix `/api/local/system`）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/health` | 体检结果（`{code:200, data: 2.1 结构}`） |
| POST | `/health/notify` | 立即体检，并由 `notify_health_errors()` 把 `error` 项经告警路由推送；返回 `{checked, overall, notified}` |

### 2.4 前端

- `client/ui/src/components/settings/SystemHealthCard.vue`：挂在「设置」页
  - 顶部 overall 徽标 + 检查时间 + 刷新按钮
  - 逐项列表：item label / value / status 徽标（ok 绿 / warn 橙 / error 红 / unknown 灰）+ detail
  - 空数据、请求失败、有 error 项三态文案明确；不崩溃
- `client/ui/src/api/system.ts::getSystemHealth()`；类型 `SystemHealthItem` / `SystemHealthReport`

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `check_health` 返回结构完整；`summary` 计数与 `items` 一致；`overall` = 最差等级
- [x] **每个探测点独立兜底**：注入会抛异常的探针 → 该项 `error` + detail，其它项不受影响，函数不抛
- [x] 9 个在用探测点都有判据测试（注入假依赖，覆盖 ok/warn/error 三态）
- [x] `data` 项复用 spec 47 inventory（stale→error、warn→warn）；`alerts` 项复用 spec 50 stats（pending→warn、failed→error）
- [x] `startup_health_report`：即使有 error 也只写日志并返回，不触发 `alert_router.alert`；自身异常不抛
- [x] API 两端点 200 + 结构；`/health/notify` 在健康时不推送、异常时推送
- [x] 真实环境实测：10 项全部返回、overall 合理、耗时 < 3s
- [x] 前端组件：渲染/空数据/失败/error 态，均有测试；`vue-tsc` + `vitest` 全绿
- [x] 文档已同步（spec 索引 + 报告 §11 状态）

## 4. 风险与前置依赖

- **前置依赖**：`db_pool`、`qmt_http_client`、`data_source`、`task_scheduler`、`data_inventory`（47）、`alert_router`（50）、`agent`、`logging_setup`、`market_ws`
- **风险等级**：低
- **主要风险**：① 探测点引入慢查询/慢网络调用拖慢接口 → 每项都可注入、QMT 探测有超时（既有 6s）、整体实测 < 3s；② 启动体检误报打扰用户 → 启动不自动推送，仅手动 `/health/notify` 才推送；③ 循环依赖（server_main → system_health → agent/feishu）→ 全部探测点用**函数内延迟 import**
- **缓解措施**：探针表化 + 逐项 try/except；`startup_health_report` 双保险兜底
- **预计工作量**：1 人天

## 5. 实现锚点

- 实现：`client/services/system_health.py`（`check_health` / `startup_health_report` / `notify_health_errors` / `emit_health_report` / `_guarded` / `PROBES` / 9 个 `_probe_*`）
- API：`client/app/system_api.py`（`GET /health`、`POST /health/notify`）+ `server.py` 注册 + `main()` 启动体检
- 前端：`client/ui/src/components/settings/SystemHealthCard.vue`（设置页首卡）、`api/system.ts`
- 测试：`tests/test_system_health.py`（36 例）、`SystemHealthCard.test.ts`（7 例）
- 附带：`market_ws._WS_REGISTERED` 标志（供 WS 挂载状态可观测）

### 实测证据（2026-09-23）

**服务内**（`GET /api/local/system/health`，**465ms**，overall=error，`{ok:7, warn:2, error:1}`）：

| 项 | 状态 | 值 |
|---|---|---|
| MySQL 连接 / QMT 行情桥接 / 数据源 | ok | 0ms / 已连接 250ms / qmt_http |
| 定时调度 | ok | **8 个任务** |
| 行情 WS | ok | 已注册 |
| LLM 通道 / 日志落盘 | ok | 就绪 / 0.2MB |
| 采集数据新鲜度 | warn | 应采集至 2026-09-23（5 项滞后） |
| 飞书通道 | ok/warn | online |
| 告警积压 | **error** | **失败 1** —— 如实反映此前启动告警投递失败 |

**性能返工（重要）**：初版体检首次调用 **14.3s**。逐项计时定位到两个探测点有副作用：
`_probe_llm` 会 import `client.app.agent` 触发 **Agently 初始化**、`_probe_feishu` 会 import
`lark_oapi`（**11.75s**）。改为**纯观察 `sys.modules`**（模块未加载就报"未加载"，绝不主动初始化）
后：**冷 1.4s / 热 0.38s**，并补了两条"探测点不得触发 import/初始化"的回归测试。

- 实现：`client/services/system_health.py`（`check_health` / `startup_health_report` / `PROBES` / `_status_rank`）
- API：`client/app/system_api.py` + `server.py` 注册 + `main()` 调用
- 前端：`client/ui/src/components/settings/SystemHealthCard.vue`、`SettingsPage.vue`、`api/system.ts`
- 测试：`tests/test_system_health.py`、`client/ui/src/components/settings/__tests__/SystemHealthCard.test.ts`

## 6. 兼容性影响

- **新增**：`client.services.system_health`、`/api/local/system/health`、`/api/local/system/health/notify`、前端卡片/API/类型
- **不改动**：`/api/local/account/health`（保留为 QMT 连接心跳）、`/metrics`；本 spec 的体检项**引用**它们的信息，不替换
- **启动序列**：`main()` 新增一步体检（异常兜底，不影响启动）
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §11；补"体检结论写日志 + error 经告警路由推送"） | - |
| 2026-10-24 | 启动体检取消自动飞书告警；手动 `/health/notify` 仍推送 error 项 | - |
