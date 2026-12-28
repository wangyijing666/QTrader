# QMT 手动停用与离线模式 SPEC

- **状态**：implemented（2026-10-24；2026-11-02 按 HTTP 通道退役改写为仅共享内存源）
- **领域（feature-domain）**：market-data / system
- **更新于**：2026-12-21
- **负责人**：QTrader
- **关联**：
  - `spec/archived (已归档)/deprecated (废弃)/95-QMT不可用熔断与失败快速化SPEC.md`（已归档）
  - `spec/implemented (已实现)/103-通达信本地文件导入与MySQL备源SPEC.md`
  - `spec/implemented (已实现)/105-QMT共享内存数据源SPEC.md`

## 1. 背景 / 目标

QMT 可能长期不可用。即使熔断已经能快速失败，后台心跳、手动连接、采集任务和设置保存仍会周期触发 QMT 路径，产生无效日志和潜在请求。

本 spec 新增持久化的“QMT 手动停用”开关。停用后，所有 QMT 入口必须在发 HTTP 之前直接返回，不再依赖熔断、不再做探活，同时保留历史数据和其他非 QMT 数据源能力。

## 2. 契约

设置页在配置读取失败时关闭编辑入口并显示重试。手动启停失败恢复服务端已接受的状态，保存和连接期间禁止重复操作。计划预检拒绝保留用户输入，编辑版本冲突须重读当前配置后再核对。若返回 `configuration_saved=true` 且重建失败，立即使旧账户数据失效，重读配置，允许通过空对象 PUT 重新应用，避免重复提交原始资金账号。重新打开设置或收到数据源失效通知时，以配置接口的 `reload_pending` 核对结果。服务端仍待应用时保留重新应用入口，确认已应用后收起。

### 2.1 配置

`client/settings.yaml`：

```yaml
data_source:
  active: qmt_shared
  qmt_shared:
    enabled: false
```

- `enabled` 缺省值为 `true`，兼容旧配置。
- `enabled` 必须是 JSON/YAML 布尔值；字符串 `"false"` 不视为 false。
- 保存后立即生效，无需重启后端。
- 手动停用不改变 `trade_stock_daily` / `trade_stock_financial` / `intraday_cache` 中已有数据。
- `active` 仍为 `qmt_shared`，本 spec 不引入新的 DataSource 名称。

### 2.2 QMT 入口收口

停用开关统一从 `data_source._load_config()["qmt_shared"]["enabled"]` 读取；
心跳、设置页保存、任务调度与健康端点在发起任何共享内存请求前短路。

行为：

- `enabled=false` 时，`_request()` 在熔断判断和创建 HTTP Session 之前直接返回 `None`。
- `bypass_circuit=True` 也必须被停用开关拦截。
- `check_connection()`、`ensure_connected()` 返回 `False`，不发起连接。
- `is_qmt_up()` 返回 `False`。
- 熔断状态保持原值，但对外可用性由 `enabled` 和熔断共同决定。
- 停用期间不逐请求打 WARNING；最多 DEBUG。

### 2.3 设置 API

`GET /api/local/settings/data-source` 成功响应的 `data` 包含以下字段。版本字符串仅作示意。

```json
{
  "revision": "v1",
  "reload_pending": false,
  "active": "qmt_shared",
  "available": ["qmt_shared"],
  "qmt_shared": {
    "enabled": false,
    "auto_inject": true,
    "request_timeout": 15,
    "account_type": "STOCK",
    "account_id": "***",
    "account_id_set": true
  }
}
```

`PUT /api/local/settings/data-source` 以本次读取的版本启用数据源。

```json
{"revision": "v1", "qmt_shared": {"enabled": true}}
```

成功响应的 `data` 包含更新后的版本。

```json
{
  "revision": "v2",
  "active": "qmt_shared",
  "connected": true,
  "disabled": false,
  "account_changed": false
}
```

- 无效的非布尔 `enabled` 返回 400，配置不写入。
- 设置 GET 使用 `Cache-Control: no-store`。响应的 `data.reload_pending` 与当前进程的账户读取保护共用状态，重建期间和重建失败后为 true，初启和成功应用后为 false。手动停用、未连接或普通健康检查失败不会单独使该标志变为 true。标志不写配置、不参与 `revision` 计算。标签页收到延迟通知、重连或刷新时均可重读配置核实，不能把通知本身当作重建成功。
- `enabled=false` 时不调用 `ensure_connected()` 发起网络请求。
- 设置页保存或单独启停均提交顶层 `revision` 和本次实际修改的字段。版本取自完整的 `data_source` 段，区分脱敏外观相同的不同账号，独立修改模型配置不会使它失效。版本仅用于冲突检测，使用进程随机密钥生成，服务重启后须重新读取，配置文件不持久化版本或密钥。
- 数据源写锁内核对提交版本。版本过期、格式不匹配，或提交的账号含星号且不等于当前脱敏值时，返回 HTTP 409、`code=409`、`data.reason_code=data_source_revision_conflict`、`data.configuration_saved=false`。此时不写文件、不切换连接、不执行计划核对。页面应重读配置并提示核对，不自动重提。
- 空账号或当前脱敏值均保留已存账号。兼容未提供版本的旧客户端增量请求，仍拒绝不匹配的掩码。无版本请求无法检测同掩码或其他字段的并发编辑。恢复连接使用空对象，无须提交版本。
- `account_changed` 仅在资金账号或账户类型实际变化时为真。仅启停、重存同一账户或调整有效超时不要求结束计划。超时必须为有效正数秒数。模型和数据源共用同一份配置，读取、更新和保存串行执行，防止并发保存覆盖最新账户。
- 更换账户时只读检查未到期的生效计划和待确认预览，以及本进程的生成、确认和持仓核对任务。任一未结束，返回 HTTP 409、`code=409`、`data.reason_code=plan_account_in_use`，请先处理计划或等待到期。无法核查时返回 HTTP 503、`data.reason_code=plan_account_check_unavailable`。这两种情况均不保存配置、不更换账户、不变更计划状态。
- 每次数据源重建都使账户缓存和旧请求失效。重建失败提示重新保存，恢复前账户查询禁止返回旧内容。成功换户后清除上一账户的盘中首笔命中、当日提示统计和持仓核对节流。历史提醒与计划版本原样保留。详见 27、105、107 和 109。
- 保存后开始重建或用空对象重新应用时，在重建结束、设置和计划锁释放后，经已有市场 WebSocket 广播 `{"topic":"account_changed","type":"invalidate"}`。成功和重建失败均发送，消息不附带账号、版本和资产。版本冲突、计划预检拒绝、保存失败及普通缓存失效不发送。连接断开或推送失败不改变设置回执，各接口仍通过 105 中的 `account_revision` 阻止跨源拼接。
- 只有实际换户才生成内部字段 `data_source.plan_alert_boundary`，记录北京时间和切换前最后一条提醒的序号，详见 29。设置页面不能读取、传入或覆盖该字段。第一次使用尚无提醒表时允许切换，其他查询错误返回 503。
- 保存失败返回业务码 500，`data.reason_code=data_source_save_failed`、`configuration_saved=false`，保留原账户。已保存但重建失败则为 `data_source_reload_failed`、`configuration_saved=true`，同时提供 `account_changed`。两种响应均保持 HTTP 200。换户已保存时立即清理旧监控状态。新实例未就绪前，当前进程暂停账户读取和新计划工作。重试可提交空对象 `{}` 重新应用已保存设置，避免再次写入。换户恢复成功后仍回报 `account_changed=true`。重启后从真实配置初始化，无额外常驻任务。

### 2.4 心跳

后台心跳：

- `enabled=false` 时不得调用 `check_connection()`。
- 心跳状态更新为：

```json
{
  "connected": false,
  "disabled": true,
  "source": "qmt_shared",
  "last_check": "HH:MM:SS",
  "error": "QMT 已手动停用"
}
```

- 切换开关后，最迟下一次心跳生效；设置保存本身也应即时同步状态。

### 2.5 健康接口

`GET /api/health` 的 `data_source` 新增 `disabled` 字段：

```json
{
  "source": "qmt_shared",
  "connected": false,
  "disabled": true,
  "degraded": true,
  "reason": "QMT 已手动停用",
  "checked_at": "20:10:00"
}
```

- 原有 `status` 仍为 `ok`。
- 其他字段不删除。
- `disabled=false` 时行为与改动前一致。

`GET /api/local/account/health` 同样包含 `disabled`。连接与账号仅按当前数据源读取，当前账号为空时显示空字符串。账号和后台心跳沿用设置页脱敏规则。读取失败返回业务码 503 与空数据，禁止回显前一账户或底层原始异常。`/api/health` 维持原字段，不增加账号，故障原因不暴露原始异常。

### 2.6 任务短路

财务采集 `financial` 在 QMT 停用时直接返回跳过结果，不创建数据源采集循环。QMT 的 `kline_probe` 和 `kline` 任务已退役。

返回：

```json
{"skipped": true, "reason": "QMT 已手动停用"}
```

不影响的非 QMT 任务：

- 新闻、宏观、研报、财经日历、催化剂
- 盘前晨报、盘后复盘（依赖 MySQL）
- 后续 TDX 文件导入任务

### 2.7 设置页

设置页“QMT HTTP 桥接配置”增加开关：

```text
QMT 数据源：[启用 / 已手动停用]
```

- 停用时连接状态显示“已手动停用”，不是“未连接”。
- “手动连接”按钮禁用。
- 保存后立即更新状态。
- 重新启用时可保存配置并调用一次真实探测；只有探测成功才显示“已连接”。
- 全局横幅区分手动停用和连接中断。账户、持仓和实时行业排行依赖 QMT，公开行情各入口显示自身的来源和时点。历史快照与五日分时的时间口径见 [Spec 111](111-QMT离线行情与Agent工具韧性SPEC.md)。

## 3. 验收标准

- [x] `qmt_shared.enabled` 缺省为 true，旧配置行为不变。
- [x] 设置为 false 后，`_api_get` / `_api_post` 不创建 Session、不产生 HTTP。
- [x] `check_connection(force=True)` 在停用时也不发请求。
- [x] 心跳不发起 QMT 探测，并返回 `disabled=true`。
- [x] QMT 停用时 `financial` 任务直接跳过。
- [x] `/api/health` 与 `/api/local/account/health` 正确展示停用状态。
- [x] 设置页可以启用/停用、保存后立即生效，手动连接按钮被禁用。
- [x] 启用后行为与改动前一致。
- [x] 无关任务和历史数据不受影响。
- [x] 全量 pytest、前端 vitest、类型检查通过；Spec 账本通过。

## 4. 测试计划

- `tests/test_account_source_isolation.py` 覆盖旧页面回传过期掩码、同掩码不同账号、并发保存相同版本、重读后再保存、模型设置互不干扰以及重建失败后的空对象重试。
- `tests/test_qmt_manual_disable.py`（10 条）
  - 配置默认值；
  - `_request` 在禁用时不调用 Session；
  - `check_connection(force=True)` 不联网；
  - `is_qmt_up()` 返回 false；
  - 三个 QMT 任务停用时跳过；
  - GET/PUT enabled 与非布尔值校验；
  - 停用保存不调用 `ensure_connected`，重新启用只探测一次；
  - 停用后的后台心跳不调用 `check_connection`。
- `tests/test_health_api.py`
  - `data_source.disabled` 字段、停用原因与 `account/health` 即时状态。
- `client/ui/src/pages/__tests__/SettingsPage.test.ts`
  - 初始加载；
  - 停用状态渲染；
  - 切换保存；
  - 停用时手动连接禁用。
- `client/ui/src/components/layout/__tests__/DataSourceBanner.test.ts`
  - 停用文案与普通断线文案可区分。

## 5. 风险与边界

| 风险 | 缓解 |
|---|---|
| 只在前端禁用，后台仍请求 | 收口到 `QmtHttpClient._request` |
| `bypass_circuit` 绕过停用开关 | 停用判断放在 bypass 之前 |
| 设置保存瞬间仍探测 | 保存逻辑先读 enabled，false 时只同步状态 |
| 启用后要求重启 | `_save_config` 已失效 app_config 缓存，需测试即时生效 |
| 误删历史数据 | 本功能只停请求，不删除任何表或行 |
| 财务采集空跑 | `financial` 显式跳过 |

## 6. 实现锚点

- `client/services/data_source.py::_load_config`（`qmt_shared.enabled` 读取）
- `client/services/qmt_shared_client.py`（停用时 `enabled=False`，请求直接返回）
- `client/app/settings_api.py`（GET/PUT enabled）
- `client/app/server.py`（心跳、health、`python -m` 模块别名）
- `client/app/account_api.py`（account/health 实时停用判定、账户读取期间的切换保护）
- `tests/test_health_api.py`、`tests/test_account_source_isolation.py`（账号脱敏、旧请求隔离、提醒边界和重建失败恢复）
- `client/services/task_registry.py`（任务短路）
- `client/ui/src/types/index.ts`
- `client/ui/src/api/settings.ts`
- `client/ui/src/pages/SettingsPage.vue`
- `client/ui/src/components/layout/DataSourceBanner.vue`

## 7. 兼容性影响

- 配置字段只新增 `enabled`，缺省 true。
- `/api/health` 只新增 `disabled`，不删旧字段。
- `DataSourceManager.active` 不变。
- 已保存的 QMT account_id 不清理、不改写。
- 不改变 QMT 可用时的任何行为。

## 8. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-24 | 初稿：新增 QMT 手动停用、请求短路、心跳/任务/健康/设置页契约 | 用户请求：手动停用 QMT，避免频繁调用 |
| 2026-10-24 | 落地：请求出口含 bypass 统一短路；心跳/体检不再探测；三个 QMT 任务跳过；`/api/health` 与 `account/health` 返回 disabled；修复 `python -m` 下设置接口与主服务双模块状态；设置页开关与全局提示完成。真机验证停用不产生 QMT HTTP，重新启用只探测一次，kline_probe 返回 skipped | spec 104 |
