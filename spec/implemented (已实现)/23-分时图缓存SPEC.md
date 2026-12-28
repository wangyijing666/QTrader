# 分时图缓存 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-12-21
- **负责人**：Claude

## 1. 背景 / 目标

### 原 HTTP 通道的问题
- 持仓页面和行情页面的分时图（Sparkline）需要频繁调用 QMT HTTP API 获取数据
- 每只股票的分时图查询耗时约 100ms，批量 30 只股票需要 30 个请求
- 虽然前端已实现批量接口和懒加载，但后端仍需重复查询相同股票的数据
- QMT HTTP 桥接为单线程 tornado，频繁调用会增加底层压力

### 目标
- 实现分时图数据的持久化缓存（MySQL），避免重复调用 QMT HTTP API
- 优化查询性能：从 ~100ms/只 降低到 ~0ms/只（缓存命中时）
- 减少 QMT HTTP 桥接的调用压力，特别是在批量加载场景

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据库表结构

```sql
CREATE TABLE IF NOT EXISTS intraday_cache (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
    trade_date DATE NOT NULL COMMENT '交易日期',
    prices JSON COMMENT '价格数组（降采样后 ≤60 个点）',
    times JSON COMMENT '时间戳数组（可选）',
    pre_close DECIMAL(10, 2) COMMENT '昨收价',
    data_source VARCHAR(20) DEFAULT 'qmt_http' COMMENT '数据源标识',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    expires_at DATETIME COMMENT '过期时间',
    UNIQUE KEY idx_intraday_code_date (stock_code, trade_date),
    INDEX idx_intraday_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='分时图缓存';
```

### 2.2 缓存策略

按股票代码和实际交易日定位缩略分时。内存缓存有效期为 30 秒，数据库按 `updated_at` 默认保留 30 天。读取和清理均不依赖部分旧表缺少的 `expires_at`。缓存中的价格及昨收仅适用于缩略图，不能视为带时间和成交量的完整分时。

### 2.3 查询顺序

指定日期且读取缩略图时先查内存，再以一次参数化的 `IN` 查询批读未命中股票。仅将相同交易日的有效数据放入结果。数据库异常记入日志，未取得的数据继续按行情源原有规则查询。写缓存是独立操作，成功后清除同股同日的旧内存项。批量读取接口不自动写入本表。

### 2.4 公共 API

| 函数 | 用途 |
|---|---|
| `get_cached_intraday_batch(codes, trade_date)` | 仅返回有有效价格的代码及对应 `prices`、`pre_close`、`trade_date` |
| `get_cached_intraday(code, trade_date)`、`get_cached_intraday_by_date(code, date_str)` | 单只兼容入口，未命中时返回 `None` |
| `set_cached_intraday(code, trade_date, data)` | 写入缩略分时，返回是否成功 |
| `cleanup_expired_cache(retention_days=30)` | 清理超过保留期的数据，返回删除行数 |

### 2.5 集成点

当前行情源为 `QmtSharedSource`，详见 105-SPEC。`GET /api/local/market/intraday/batch` 保留旧参数与响应形状，并在顶层增加逐股状态。

- `codes` 去重后按请求顺序处理前 40 只，缺少代码返回业务码 400。`date` 支持 `YYYYMMDD` 和 `YYYY-MM-DD`，非法日期返回业务码 400。指定日期时顶层保留原始 `date`，仅接收目标日的结果，缺失项最多重试一次。
- 默认 `data` 按代码返回最多 60 个价格点，采样保留首尾。`full=1` 在当天和历史模式下均绕过仅含价格的简缓存，返回含时间、价格、均价、量额的完整分时结构。
- QMT 完整分时的 `seed_prices` 仅包含前一交易日最多 60 个有效分时价格。缺日、全天占位或无法核验前日时留空。预热不改变目标日分时价格、`source`、`trade_date` 或默认缩略图采样，详见 105 和 114。
- `trade_dates` 逐股返回可核验的实际交易日，统一格式为 `YYYY-MM-DD`。最新模式的旧数据若缺日期，不代填日期。指定日的错日、错股、无效价格、完整模式缺列及超出上限的代码均列入 `missing_codes`。
- 若行情源最终抛错且没有可用结果，返回业务码 500 与错误提示。部分成功保留可用结果并报告缺失代码。`backfill` 保留调用签名，共享通道不提供程序化下载。

#### 旧 HTTP 通道历史说明

以下至 §2.6 之前记录旧 HTTP 方案，现行实现以本节上文和 105-SPEC 为准。

**qmt_http_source.py 的 get_intraday 方法**：
- 调用 `get_cached_intraday()` 检查数据库缓存
- 缓存命中 → 直接返回
- 缓存未命中 → 查询 QMT HTTP API → 调用 `set_cached_intraday()` 写入缓存
- **重要边界（2026-08-23 修复）**：`intraday_cache` 只存 `prices/pre_close`
  （降采样，sparkline 专用），**不是完整分时数据**。分时图完整渲染的调用方
  （详情页 `GET /api/local/market/intraday`、WS `intraday` 推送）必须传
  `use_db_cache=False` 跳过该缓存，否则返回缺 `times/avg_prices/volumes/
  amounts/opens` 的数据，前端 `IntradayChart` 渲染直接崩溃
  （`d.times.map is not a function`）。批量/下载 sparkline 接口保持默认
  `use_db_cache=True` 命中缓存。

**server.py 启动时**：
- 调用 `cleanup_expired_cache()` 清理过期数据

**批量加载（2026-08-25 优化）**：
- `QmtHttpSource.get_intraday_batch(codes)` 把批量 sparkline 冷加载从
  ThreadPoolExecutor 逐只（`get_intraday` 每只 2 次 QMT 原生调用，2N 次）改为
  聚合：**1 次 `market_data_ex`（股票列表）+ 1 次 `full_tick`（股票列表）**
  组装 N 只完整分时（结构同 `get_intraday` 含 seed_prices），并按 三层缓存 逐只
  校验：内存命中/DB 命中的股票不进入 QMT 聚合拉取，只补缺失股票；
  聚合结果写回内存 + DB 缓存（预热后续单只请求）。
- `/api/local/market/intraday/batch` 走该方法：默认返回 `{code: ≤60 点价格数组}`
  （sparkline 形状不变），`full=1` 返回 `{code: 完整分时结构}`
  （完整渲染场景 use_db_cache=False 跳过仅价格 DB 缓存，防缺字段渲染崩溃）。

**占位数据拦截 + 补下载（2026-09-24 修复）**：
- QMT `market_data_ex` **只读本地缓存**，对无缓存的股票返回占位行（价格全 0
  或用昨收填满、**量额全 0**）。批量路径当天分支不逐只下载（性能考量），故
  从未被访问过的冷门股几乎全是占位——实测 40 只抽样 **100% 占位**。
- `_consolidate_intraday` 返回前用 `is_placeholder_volume`（量额全 0）拦截，
  占位一律返回 None，**既不写缓存也不返给调用方**。
- `intraday_cache` 读/写两侧用 `is_placeholder_prices`（价格全等 且 等于 0 或
  昨收）拦截，防止历史遗留的占位行被读出（曾污染详情页/完整分时图）。
- `/api/local/market/intraday/batch?backfill=1` → `get_intraday_batch(backfill=True)`：
  对首次拉取仍缺失的股票**启动后台线程逐只 `_ensure_data_cached`**。QMT 桥接为
  单线程 tornado，下载请求实际串行——实测 20 只同步等需 **26s**、80 只涨跌停榜需
  100s+，故不阻塞本次请求（实测回到 4.1s）：本次先返回已有数据，后续轮询即命中
  QMT 本地缓存拿到真实分时。同一只已在下载中则跳过（前端会重试，不去重会重复下载）。
  **持仓/自选与涨跌停榜都启用**；涨跌停榜前端每 5s 重试补齐、最多 6 轮（约 30s）。
- **判定刻意不用"价格全等"**：一字板股票全天价格相同（= 昨收 × 涨跌停幅度）
  是合法数据，其成交量 > 0，用价格判会误杀。

**最近交易日回源 + DB 缓存命中（2026-10-07 修复，`qmt_quote_api.py::get_intraday_batch`）**：
- **根因一（假期/周末必空）**：当天分支按"自然今天"取窗口，法定节假日（如国庆
  10-01~10-07）时 `now-5d` 窗口内**零交易日** → 零根分钟 bar → sparkline 全空
  转圈。修复：以交易日历推导**最近交易日** `_latest_td`（≤15 天回溯），窗口
  `_start = _latest_td`——非交易日/盘后访问拿到的永远是最近一个交易日的分时。
- **根因二（批量路径从不读 DB 缓存）**：批量聚合只在内存命中时跳过 QMT，进程
  重启后即使 `intraday_cache` 有完整数据也全部重拉。修复：非指定日期且
  （非交易日 **或** 已过 15:00）时走 DB 快路径——逐只
  `get_cached_intraday(code, _latest_td)` + 完整性校验，命中即返回；实测 4 只
  持仓 **48ms、0 次 QMT 调用**。盘中仍走三层缓存原顺序（30s TTL 内不打 DB）。
- `market_data_ex` 超时 6s → **15s**（QMT 桥接单线程串行，冷缓存聚合拉取 6s
  内完不成就空手而归）。

### 2.6 不变量 / 边界

- 完整分时不依赖仅含价格的缩略缓存。多股缺失时不得使用其他股票或其他日期的曲线替代。
- 不接收未来交易日，完整模式还须逐股排除时间轴重复、倒序、分钟格式错误、量额或价格非有限的记录。保留来源提供的真实 `highs` 和 `lows`。
- QMT 全零成交量占位行情不返回。简缓存读取和写入剔除所有价格都为零、或都等于昨收的占位序列。

### 2.7 已知可疑行为

- 缓存写入为同步操作（非异步），在批量加载时可能略微增加延迟
- 外部直接改写数据库后，已有进程内存项最多保留 30 秒。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] 数据库表 `intraday_cache` 已创建（MySQL 8.0）
- [x] 单只和批量读取共用按实际日期和股票代码查找的缓存接口，写成功后失效旧内存项。
- [x] 隔离库验证混合命中情况时只查一次未命中代码。批量 HTTP 测试覆盖指定日期、完整结构、错误数据、缺失重试和首尾保留。
- [x] server.py 启动时自动清理过期缓存
- [x] 测试用例覆盖：缓存写入、读取、过期、清理
- [x] 性能验证：缓存命中时查询耗时 < 5ms
- [x] 类型检查 + 测试全绿
- [x] 文档已更新（spec、CLAUDE.md）

## 4. 实现锚点

- 实现：
  - `client/services/intraday_cache.py` — 缓存服务核心
  - `client/services/qmt_shared_source.py::QmtSharedSource.get_intraday_batch` — 共享通道批读
  - `client/app/market_api.py::get_batch_intraday` — 批量分时响应及历史缩略缓存
  - `client/app/server.py::_prewarm_scan_cache` — 启动时清理
  - `Mysql/QTrader.sql` — 表结构定义
- 测试：
  - `tests/test_intraday_cache.py`、`tests/test_intraday_placeholder.py`、`tests/test_qmt_shared_source.py`、`tests/test_regression.py`
- 文档：
  - `spec/implemented (已实现)/23-分时图缓存SPEC.md` — 本文件
  - `CLAUDE.md` — 项目进度表更新

## 5. 兼容性影响

- **公共 import / API 路由**：
  - 新增 `from client.services.intraday_cache import ...`
  - 保留路由和 `data`，增加顶层 `trade_dates` 与 `missing_codes`。
- **弃用**：
  - 无弃用（内存缓存保留，数据库缓存为新增层）
- **依赖**：
  - 依赖 `client.services.db_pool`（已存在）
  - 依赖 MySQL `intraday_cache` 表（需执行建表 SQL）

## 6. 旧 HTTP 方案的历史估算

下表为旧版本假设。当前共享内存通道的只读对照样本详见 105-SPEC §3。

### 6.1 查询性能对比

| 场景 | 优化前 | 优化后 | 提升 |
|-----|-------|-------|-----|
| 单只股票首次查询 | ~100ms（QMT API） | ~100ms（QMT API + 写缓存） | 0% |
| 单只股票重复查询 | ~100ms（内存缓存） | ~0ms（内存缓存） | 100% |
| 批量 30 只股票首次 | ~3000ms（30个请求） | ~3000ms + 写缓存 | 0% |
| 批量 30 只股票重复 | ~0ms（内存缓存） | ~0ms（内存缓存） | 100% |
| Flask 重启后首次 | ~3000ms（重新查询） | ~30ms（数据库缓存） | **99%** |

### 6.2 QMT HTTP 调用减少

假设：
- 持仓 20 只 + 自选 10 只 = 30 只股票
- 每天访问持仓页面 10 次

| 指标 | 优化前 | 优化后 |
|-----|-------|-------|
| QMT HTTP 调用次数 | 300 次/天 | 30 次/天（首次） |
| QMT HTTP 调用耗时 | 30 秒/天 | 3 秒/天 |
| 数据库查询次数 | 0 | ~300 次/天（轻量） |

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-12-21 | 按日批读简缓存，完整分时与简缓存隔离，历史缺失项单独重试，采样保留首尾，并提供逐股实际交易日与缺失代码。 | 105-SPEC |
| 2026-08-21 | 初稿：实现分时图三层缓存（内存→数据库→API） | - |
| 2026-08-23 | 修复：完整分时图/WS 不再命中仅价格的 DB 缓存（`get_intraday` 增加 `use_db_cache` 参数，详情页与 WS 传 False；进程内存缓存只放完整数据） | 个股详情页分时图加载失败 |
| 2026-08-25 | 批量分时聚合：`get_intraday_batch` 1 次 `market_data_ex` + 1 次 `full_tick` 聚合返回 N 只（替代逐只 2N 次 QMT 调用，单线程泵串行瓶颈），批量 sparkline/完整分时共用；`/intraday/batch` 默认形状不变、新增 `full=1`；组装逻辑抽公共 `_consolidate_intraday`（单只/批量产物结构一致） |
| 2026-08-25 | 历史日期分时：`get_intraday_batch` 新增 `date` 参数（`batch_download_history` 触发 QMT 下载 + `market_data_ex` 用 `start_time`/`end_time` 指定日期），`/intraday/batch?date=YYYY-MM-DD` 先查 DB `intraday_cache` 再走 QMT 聚合 + 写缓存 + 一次重试；前端 Phase 1/2 均走批量（弃旧逐只串行）；涨停榜日期切换：`get_cached_snapshot_by_date` + `list_available_dates` + 前端日期选择器 | 涨跌停列表 sparkline 冷加载慢 |
| 2026-09-24 | **修复：批量路径占位数据污染（表格分时图显示平线/旧数据）**。根因：QMT `market_data_ex` 只读本地缓存，对无缓存的股票返回**占位行**（价格全 0 或用昨收填满、**量额全 0**）；而 `get_intraday_batch` 当天分支**不触发下载**（注释"QMT 本地通常已有缓存"），实测 40 只抽样 **100% 占位**（42% 全 0 / 57% 等值）→ 表格 sparkline 画成水平直线。更严重的是占位被 `set_cached_intraday` **写入 DB 缓存**，单只路径读缓存直接返回 → 详情页/完整分时图一并被污染（实测库内 367 行含 **93 行**占位，已用一次性脚本清理）。修复三处：① `_consolidate_intraday` 返回前用 `is_placeholder_volume`（量额全 0）拦截 → 返回 None；② `intraday_cache` 读写两侧用 `is_placeholder_prices`（价格全等 且 等于 0 或昨收）拦截，杜绝入库与读出；③ `get_intraday_batch` 新增 `backfill` 参数，对首次拉取仍缺失的股票**启动后台线程逐只 `_ensure_data_cached`**（同一只已在下载中则跳过）。**首版误判**：初稿实现为同步补下载并只给持仓/自选开启，结果涨跌停榜（用户真正反馈的表格）sparkline 全空——且同步下载实测 20 只需 **26s**、80 只需 100s+（QMT 单线程串行），遂改为**后台异步**并让涨跌停榜一并启用：请求回到 4.1s，25s 后 40 只涨跌停股从 20 只有数据涨到 34 只有真实曲线；涨跌停榜前端每 5s 重试补齐（最多 6 轮）。**判定刻意不用"价格全等"**：一字板全天价格相同但成交量 > 0，会被误杀。实测 `backfill=1` 时 000619.SZ 不同值 8 个 / 000901.SZ 25 个（真实分时），默认路径返回空（占位被拦）；`tests/test_intraday_placeholder.py` 17 例 | 表格 sparkline 全为平线、详情页显示旧日期 |
| 2026-10-07 | **修复：节假日/盘后批量分时全空转圈**（§2.5 末节）：当天窗口改按交易日历推导**最近交易日**（国庆等假期 `now-5d` 零交易日 → 零分钟 bar）；批量路径补 **DB 快路径**（非交易日/盘后直接读 `intraday_cache` 最近交易日行，0 次 QMT 调用，实测 48ms）；`market_data_ex` 超时 6s→15s | 节假日持仓页 sparkline 全空 |
