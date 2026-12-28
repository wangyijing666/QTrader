# 自选股 MySQL 存储迁移 SPEC

- **状态**：implemented
- **领域（feature-domain）**：system / market-data
- **更新于**：2026-10-07
- **负责人**：QTrader

## 1. 背景 / 目标

自选股此前只存浏览器 `localStorage`（key `qtrader_watchlist`，前端各自维护），问题：

- **按源（origin）隔离**：`localhost:5173`（Vite dev）与 `127.0.0.1:5858`（Flask 生产）是两个 origin，各存一份——换端口访问即"自选股消失"（2026-10-07 实际发生）。
- 换浏览器 / 换设备同样丢失；无单一真源，无 AI 层可编程入口。

**目标**：自选股迁 MySQL `trade_watchlist` 表（本项目"新功能/新表一律走 MySQL"的既定原则），后端单一真源 + 极简 CRUD API；旧 localStorage 数据**首次加载自动迁移**，用户无感。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据表

```sql
CREATE TABLE IF NOT EXISTS trade_watchlist (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码(含后缀)',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_watchlist_code (stock_code)
) COMMENT='自选股清单（原存浏览器 localStorage，2026-10 迁 MySQL）';
```

- 建表进 `local_db._SCHEMA`（`CREATE TABLE IF NOT EXISTS` 自幂等）+ `Mysql/QTrader.sql`。
- **顺序即 `id`**（自增 = 加入顺序），列表按 `ORDER BY id` 返回——与旧 localStorage 行为一致。

### 2.2 API（`/api/local/watchlist`）

所有端点**始终返回最新全量 `codes`**，前端直接替换本地状态（不回传 diff，免对账）：

| 方法 | 路径 | 行为 |
|------|------|------|
| GET | `/api/local/watchlist` | → `{codes: [...]}`（按加入顺序） |
| POST | `/api/local/watchlist` `{stock_code}` | 加入（`INSERT IGNORE`，重复幂等）；空代码 → 400 |
| POST | `/api/local/watchlist/import` `{codes: [...]}` | 批量**合并**导入（去重、幂等可重放）——一次性迁移用 |
| DELETE | `/api/local/watchlist?stock_code=XXX` | 移除；不存在时**幂等成功** |

- 代码清洗 `_clean`：strip + 大写 + 截断 20 字符（不强制后缀格式，与旧前端行为一致）。
- 无认证 / 无分页（本地单用户工具，规模 ≤ 几十只）。

### 2.3 前端单一真源（`useWatchlist`）

- **模块级单例**：状态提到模块顶层，所有 `useWatchlist()` 调用共享同一份 `codes`（原先每组件一份，互相看不见）。
- `ensureLoaded()` **一次性**：首次调用 `GET /watchlist` 拉全量 → 读取旧 `localStorage['qtrader_watchlist']`，非空则走 `/import` 合并入库并**移除旧 key**（迁移一次性、可重放）；加载失败重置 in-flight promise，**下次调用自动重试**。
- `add/remove` 失败时本地合并兜底（UI 不跳变）+ console.warn，`sync()` 以后端全量校正。
- 暴露 `ready` promise 供页面在首帧数据就绪后再拉行情（HoldingsPage 持仓页：`ready → fetchWatchlistQuotes`；分时图 miss 时 5s 重试至多 3 轮）。
- 挂载点：持仓页表格（原入口不变）、个股详情页星星按钮（`toggle`）。

### 2.4 不变量 / 边界

- 自选股与持仓完全解耦（自选 ≠ 持仓，仅行情关注列表）。
- 迁移是**合并**不是覆盖：旧数据并入已有 MySQL 列表，绝不删服务端已有条目。
- 后端不可用时前端降级为内存态（本次会话可读可写，不持久），不抛错。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `tests/test_watchlist_api.py`（5 用例）：GET 空/非空、POST 幂等 + 空代码 400、import 去重合并、DELETE 幂等。
- [x] `client/ui/src/composables/__tests__/useWatchlist.test.ts`（8 用例，`vi.resetModules()` + 动态 import 保证单例隔离）：首载后端、遗留 localStorage 自动迁移并清理 key、后端不可用重试、add/remove 以返回全量为准、toggle 双向、后端失败本地兜底、模块级共享。
- [x] 存量前端测试同步：`SimPage.test.ts`、`StockDetailPage.test.ts`（mock `@/api/watchlist`）全绿。
- [x] `vue-tsc --noEmit && vitest run` 全绿；后端 pytest 全绿。
- [x] 实机验证：跨 origin（5173 ↔ 5858）同一份列表。

## 4. 风险与前置依赖

- **前置依赖**：`local_db`（MySQL `QTrader` 库）、`client/app/server.py`（注册 `watchlist_bp`）。
- **风险等级**：低。
- **主要风险**：用户在多浏览器各有一份自选 → 合并去重后超集（预期行为，覆盖式迁移才会丢数据）。
- **缓解**：import 只合并不覆盖；旧 key 迁移成功后才删除。
- **预计工作量**：0.5 人天。

## 5. 实现锚点（implemented 时填）

- 后端：`client/app/watchlist_api.py`（`watchlist_bp`）、`client/app/server.py`（注册）、`client/services/local_db.py`（`trade_watchlist` 建表）、`Mysql/QTrader.sql`
- 前端：`client/ui/src/api/watchlist.ts`（4 个 API 封装，DELETE 走 query param）、`client/ui/src/composables/useWatchlist.ts`（单例 + 迁移）、`client/ui/src/pages/HoldingsPage.vue`、`client/ui/src/pages/StockDetailPage.vue`
- 测试：`tests/test_watchlist_api.py`（5）；`client/ui/src/composables/__tests__/useWatchlist.test.ts`（8）

## 6. 兼容性影响

- **公共 import / API 路径**：新增 `watchlist_bp` 与 `/api/local/watchlist*`，不改动既有端点；前端 `useWatchlist` 对外签名（`codes/isWatched/add/remove/toggle/sync/ready`）不变，消费方零改动。
- **数据迁移**：旧 `localStorage['qtrader_watchlist']` 首次加载自动合并入库后删除；**无服务端旧数据**（此前从未落库），无 schema 迁移风险。
- **弃用**：localStorage 自选股存储方式弃用（key 仅作一次性迁移源保留读取逻辑）。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-07 | 初稿即落地：`trade_watchlist` 表 + 4 端点 + 前端单例 composable + localStorage 一次性自动迁移；后端 5 / 前端 8 测试用例全绿 | 用户反馈"换端口访问自选股消失"（localStorage 按 origin 隔离） |
