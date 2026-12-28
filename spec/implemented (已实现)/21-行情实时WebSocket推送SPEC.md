# 21-行情实时WebSocket推送SPEC

- **状态**：implemented（Phase 1 已落地；Phase 2 QMT 订阅回调直推待后续）
- **领域（feature-domain）**：market-data / realtime
- **更新于**：2026-08-13
- **负责人**：QTrader

## 1. 背景 / 目标

当前实时数据全部靠前端**轮询**：

- `IntradayChart.vue` 30s 轮询分时；
- K线/涨跌停/情绪/板块排名靠 `?refresh=1` 手动刷，全市场扫描 1~13s 同步阻塞，前端被迫放宽超时到 60s（`api/market.ts` 注释自述"不放宽必超时"）；
- 项目**无任何 WebSocket**（已 grep 确认）。

QMT 数据源理论上支持订阅回调（`subscribe_whole_quote` 等，QMT 端能力），当前数据源层未利用。目标：引入 WebSocket 推送，把"轮询等待"改为"数据到即推"，提升实时性与交互体验；HTTP 轮询路径保留作兼容。

## 2. 契约（对外行为，必须稳定的那部分）

- **输入 / 接口**：
  - 后端新增 WebSocket 端点 `/ws/market`（`flask-sock`，`requirements.txt` 增加依赖）。
  - 客户端连接后发送订阅消息（JSON）：`{action: "subscribe", topic: "quote"|"intraday"|"kline"|"scan", codes: ["600519.SH", ...]}`，`{action: "unsubscribe", ...}`。
  - 前端新增 `client/ui/src/api/ws.ts` 封装，Pinia `market` store 增加 WS 层。
  - 持仓页自选与个股详情分别管理 `quote` 订阅，客户端向服务端发送去重后的代码并集。持仓页激活时订阅自选，列表变化时更新，离开时只撤销自己的订阅；重连恢复当前并集。
- **输出 / 行为**：
  - 推送消息：`{topic, code?, data, ts}`；`scan` 主题额外带 `progress` 字段（已完成/总数）。
  - `quote` 和 `intraday` 与 REST、Agent 共用 [114](<../planned (待实现)/114-免费实时数据接入与时效校验SPEC.md>) 只读选源。报价缓存复查原始源时间，状态变化会推送。分时快照保留单一交易日、逐分钟来源和缺口，前端整段替换。
  - `intraday` 正常时继续推送完整曲线。无曲线时同一主题发送状态帧，`data` 含 `code`、`trade_date`（已核验目标日 `YYYY-MM-DD`，无法核验时为 `null`）、`status`、`reason_code` 及带北京时间偏移的 `checked_at`。状态为缺少分时 `missing`、来源不可用 `source_unavailable` 或已核验停牌 `suspended`。原生缓存另有可信日期时附 `qmt_latest_available_date`。状态帧不含价格或时间数组，旧客户端的完整性校验会忽略它。
  - 同一证券相同状态只发一次，检查时间变化不触发重发。目标日、原因、缓存日期或状态变化须重新推送。恢复时即使价格与故障前完全相同也发送完整曲线。发送失败不得更新已发送指纹。
  - 心跳：服务端每 30s `ping`，客户端 `pong`；断线检测后客户端指数退避重连（1s→2s→4s→8s，上限 30s）。
  - 扫描完成事件：`scan_task` 完成时推送 `{topic:"scan", status:"done"}`，前端刷新卡片（替代 `?refresh=1` 手动刷）。
  - **Phase 1（已实现）**：新增或变更主题订阅立即取快照。报价每 1 秒检查并共享批量快照，分时及日线每 3 秒检查；同轮到期先发报价，再取图表。数据无变化不重复发送。
  - **Phase 2（待验证）**：通过 QMT 共享通道接入 QMT 端行情订阅回调（如 `subscribe_whole_quote`），再评估能否替代报价轮询。当前共享数据源没有该直推能力。
- **不变量 / 边界**：
  - 现有 HTTP 轮询端点（`/intraday`、`/kline`、`/limit-up-down` 等）**全部保留**，契约不变；WS 是增强通道，前端可用 WS 时优先，不可用时回退 HTTP（兼容，非模拟数据兜底）。
  - `scan_cache` 缓存逻辑不变；WS 推送与缓存命中/未命中正交。
  - 数据源层接口契约（`get_realtime_quote` 等）不变，订阅能力作为数据源可选新方法（`subscribe_*`，不支持返回 None）。
- **已知可疑行为**：
  - 无。轮询是能力缺失而非缺陷，本 spec 补齐实时通道。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] Phase 1 落地：后端 `/ws/market` 端点支持订阅/退订/心跳/广播；`IntradayChart` 与 K线切换为 WS 接收，无 30s 轮询。
- [x] 扫描进度：`scan_task` 运行中 WS 推送 `progress`，完成推送 `done`，前端实时进度条 + 自动刷新。
- [x] 断线重连：前端指数退避重连，重连后自动恢复订阅。
- [x] `tests/test_ws_push.py` 覆盖：
  - [x] 订阅/退订后推送只到对应订阅者（广播隔离）。
  - [x] 心跳 ping/pong 保活。
  - [x] 断线后重连可再次订阅。
  - [x] 多主题并发推送不串数据。
  - [x] 分时缺失、换日、停牌及读取失败分别推送，跨证券隔离，重复故障不重复发送，恢复同价曲线仍送达。
- [x] HTTP 轮询回归：现有 `/intraday`、`/kline`、`/limit-up-down` 测试全绿（兼容路径不破坏）。
- [ ] Phase 2 数据源订阅：当前 QMT 共享服务能接收行情回调，并通过 WebSocket 推送，交易时段验证回调到页面的时延。
- [x] 类型检查 + 测试全绿；文档（本 spec + `spec/README.md`）同步。

## 4. 实现锚点（implemented 时填）

- 实现：`client/services/market_ws.py`（register_ws /ws/market + parse_message / handle_subscribe / build_payload / push_snapshot / broadcast / notify_scan_done）；`client/services/scan_task.py`（完成广播）；`client/ui/src/api/ws.ts`（指数退避重连 + 订阅恢复）；`client/ui/src/stores/market.ts`（initRealtime/stopRealtime）；`client/ui/src/pages/StockDetailPage.vue`（去 30s 轮询）；`client/ui/vite.config.ts`（/ws 代理）；`client/app/server.py`（SPA 路由修复：static_folder=None + vue_fallback 统一分发）
- 测试：`tests/test_ws_push.py`（15 用例）；`client/ui/src/stores/market.test.ts`（+3）；全量 867 全绿 + 前端 96 全绿 + 构建通过
- 文档：本 spec、`spec/README.md`、`tests/README.md`

## 5. 兼容性影响

- **公共 import / API 路径**：新增 `/ws/market` WebSocket 端点与 `ws.ts`；HTTP 轮询端点全部保留，无删除；SPA 路由改为 vue_fallback 统一分发（Flask 内置 static 路由停用，静态文件行为一致）。
- **弃用**：StockDetailPage 30s 轮询定时器移除（WS 推送替代）；`/intraday` 等 HTTP 端点不删（WS 不可用时前端回退）。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-13 | 初稿（框架评审缺陷落地：无 WebSocket，实时行情靠 30s 轮询 + 60s 超时 hack） | - |
| 2026-08-13 | **Phase 1 实现落地**：后端 /ws/market（flask-sock 订阅/退订/心跳 30s/每 3s 拉数据源推送 quote·intraday·kline）+ scan_task 完成广播 + 前端 ws.ts + market store initRealtime + StockDetailPage 去 30s 轮询；SPA 路由修复（Flask 内置 static 路由抢 SPA → 改 static_folder=None + vue_fallback 统一分发）；15 后端用例 + 3 前端用例，端到端浏览器验证（页面自动订阅 + 分时推送 + 心跳）通过 | - |
