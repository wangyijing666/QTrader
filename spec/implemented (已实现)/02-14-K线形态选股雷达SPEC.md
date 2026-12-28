# 02-14 K 线形态选股雷达 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / strategy
- **更新于**：2026-12-21
- **负责人**：Claude

## 1. 背景 / 目标

TA-Lib 已引入（02-13 spec），本 spec 落地其**首个前端可见的实质应用**：K 线形态选股雷达。

用户诉求：**形态作为一个新模块集成到前端——表格显示各形态命中的个股数量，点击某个形态跳转展示该形态的个股列表。**

数据基础：`trade_stock_daily`（MySQL，18 spec 全市场日K采集器维护）提供全市场日K；TA-Lib 61 种 CDL_* 函数逐只识别形态（02-13 实证：输入须 float64 ndarray、CDL 需足够上下文长度）。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 扫描口径

- **默认扫描日**：`trade_stock_daily` 中 `MAX(trade_date)`（最新交易日），识别**该日每只股票最后一根 K 线**出现的形态 → 收盘后扫描、次日关注池语义。
- **回溯**：接口支持 `?date=YYYY-MM-DD` 扫描历史某交易日。
- **形态全集**：61 种 CDL_* 全扫，聚合展示**当日命中数 > 0** 的形态。
- **上下文**：在截止日及之前最近 `LOOKBACK = 60` 个有归档的交易日中取每股日 K，不足 60 根的标的不参与，禁止用更早的行情补齐缺日。
- **信号判定**：只取 `cdl_out[-1]`（最后一根）非零信号，`>0` 看涨 / `<0` 看跌，绝对值 100 标准 / 200 强信号。

### 2.2 后端接口

**`GET /api/local/market/patterns?date=&refresh=`** — 形态聚合统计（表格数据）

```json
{"code": 200, "data": {
  "date": "2026-08-11",
  "total": 1,                // 命中形态种数
  "scanned": 5123,           // 参与扫描的标的数
  "patterns": [
    {"func": "CDLENGULFING", "name": "吞没形态",
     "bullish_count": 30, "bearish_count": 12, "count": 42,
     "strong": 8, "direction": "bullish"}
  ]
}}
```

- `bullish_count` / `bearish_count`：当日该形态看涨 / 看跌信号数；`count = 两者之和`
- `direction`：多数方（bullish / bearish / neutral），由信号符号多数决定，非形态固定属性
- `strong`：强信号（|strength|==200）的个股数
- 按 `count` 降序

**`GET /api/local/market/patterns/<func>?date=&refresh=`** — 单形态个股列表（点击跳转展示）

```json
{"code": 200, "data": {
  "date": "2026-08-11", "func": "CDLENGULFING", "name": "吞没形态",
  "direction": "bullish", "total": 42,
  "items": [
    {"code": "600519.SH", "name": "贵州茅台", "close": 1520.0,
     "change_pct": 2.35, "strength": 100, "signal_dir": "bullish",
     "signal_date": "2026-08-11"}
  ]
}}
```

- `signal_dir`：个股信号方向（bullish / bearish，strength 符号）；按 |strength| 降序
- `func` 非法（不在 61 种 CDL 内）→ `400 {"msg": "未知形态"}`

### 2.3 缓存与性能

- 复用 `scan_cached`（`client/services/scan_cache.py`）：**唯一扫描点 `_scan_all_raw`**（`key="patterns_raw"`，交易 60s / 非交易 600s），缓存全市场原始扫描结果（每只的信号 + close/prev）；`scan_all`（聚合）与 `scan_pattern`（单形态）**共享该原始缓存**，不重复扫描。
- **日期归一化 `resolve_date`**：API 层先 `resolve_date(date)` 把 `None` 解析为最新交易日字符串，保证 `scan_all` / `scan_pattern` 缓存 key 一致（否则 None 与显式日期命中不同 key 触发重复全量扫描）。
- `refresh=1` 时 `clear_scan_cache("patterns_raw")` 强刷。
- 性能实测（6723 只）：首次全量扫描 ~20s（逐只 61 种 CDL），之后缓存命中**秒级**（聚合 0.008s / 详情含名称 0.085s）；前端本组请求单独 `timeout: 30000`。
- 名称获取：**本地 MySQL `trade_stock.stock_name` 批量查（零网络）**，替代数据源 HTTP 取名（实测 1151 只从 47s 降到毫秒级）。

### 2.4 前端页面

- 新路由 `/patterns`，页面 `PatternRadarPage.vue`，侧边栏入口"形态雷达"（置于"行情"之后）。
- **表格**（上）：形态名（中文）+ CDL 函数 | 方向徽标（多数方） | 看涨数 | 看跌数 | 合计 | 强信号数，按合计降序；顶部显示扫描日期、扫描标的数。
- **点击行**：在页面下方展开该形态的个股列表（代码 / 名称 / 收盘价 / 涨跌幅 / 信号强度 / 方向 / 日期），个股代码可点击进入个股详情页（`/stock/:code`）；选中行高亮。
- **刷新按钮**：`refresh=1` 强刷；**日期选择器**：默认最新交易日，可回溯历史某日。切换日期清空表格重新加载。
- 加载态 / 空态（无命中形态 / 无日K数据）提示。

### 2.5 不变量 / 边界

- 形态识别用 talib，**不引入任何 fallback / 模拟数据**；数据不足（`trade_stock_daily` 空或无最近 K 线）直接返回空结果并提示先采集日K。
- 与 02-13 口径一致：输入显式 `np.asarray(dtype=np.float64)`；CDL 短序列不判定（数据不足时该股跳过）。
- 不改变既有策略/行情接口行为。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] 后端 `tests/test_pattern_scanner.py` 全绿：
  - CDL 中文映射表覆盖 61 种形态、每项含方向（bullish/bearish）
  - 单股扫描：构造吞没 K 线（复用 02-13 实证构造）识别 `CDLENGULFING` 且 strength 正确；无形态返回空
  - 聚合：多只股票扫描统计 count / strong / 排序 / 只看命中>0
  - 回溯 date 参数过滤、`func` 非法参数 400
  - 名称获取 mock；scan_cached 命中/refresh 强刷
- [x] 后端 API 手测（或集成测试）两端点返回结构符合 §2.2
- [x] 前端：`PatternRadarPage.vue` 表格渲染、点击行展示个股列表、日期/刷新交互；类型检查 + vitest（store/api 层）
- [x] 全量 pytest + 前端类型检查/单测/构建通过；存量测试不变量
- [x] 文档同步：spec 移入 implemented、spec/README、tests/README、CLAUDE.md 速查表

## 4. 实现锚点（implemented 时填）

- 后端扫描：`client/services/pattern_scanner.py`（`PATTERN_NAMES` 61 中文映射 / `_scan_stock` / `_load_all_kline` / `_scan_all_raw` / `scan_all` / `scan_pattern` / `resolve_date` / `fetch_stock_names`）
- 后端 API：`client/app/market_api.py`（`/patterns`、`/patterns/<func>`，先 `resolve_date` 归一化 + `clear_scan_cache("patterns_raw")`）
- 前端页面：`client/ui/src/pages/PatternRadarPage.vue`（表格 + 点击展开个股列表）+ `client/ui/src/api/patterns.ts`（axios 30s 超时）
- 前端入口：`client/ui/src/router/index.ts`、`client/ui/src/components/layout/Sidebar.vue`、`IconPattern.vue`
- 测试：`tests/test_pattern_scanner.py`（22 用例，后端）、`client/ui/src/api/patterns.test.ts`（4 用例，前端）
- 实测数据：扫描 6723 只 / 61 形态；首次 ~20s，缓存命中聚合 0.008s、详情含名称 0.085s

> 落地实证修正（相对初稿）：聚合含 bullish/bearish 双计数且 direction 由信号多数方动态决定（非形态固定）；名称走本地 MySQL `trade_stock.stock_name`（实测 1151 只从 47s→毫秒级）；scan_all/scan_pattern 共享 `patterns_raw` 原始扫描缓存并统一 `resolve_date`；前端 axios 单独 30s 超时。

## 5. 兼容性影响

- 新增独立模块与路由，不修改既有接口。
- 依赖 02-13 已引入的 `talib`；若 `trade_stock_daily` 无数据，返回空并提示，不影响其他功能。
- 名称获取走本地 MySQL `trade_stock.stock_name`（零网络，替代数据源 HTTP 取名；与涨跌停行业走 `trade_stock.industry` 同一模式）。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-11 | 初稿：形态选股雷达契约（扫描口径 / 双接口 / 前端页面 / 验收标准） | 02-13 |
| 2026-08-11 | 落地实现：pattern_scanner.py（61 CDL 中文映射 + 批量加载 + 共享 raw 缓存）+ market_api 双端点 + PatternRadarPage 前端（表格/点击展开/日期/刷新）+ 侧边栏入口；TDD 22 后端 + 4 前端用例全绿；浏览器验证通过；移入 implemented | - |
| 2026-08-11 | 落地打磨：`_load_all_kline` 自然日窗口系数 1.8→2.5（长假后首个交易日仍取满 LOOKBACK 根，测试锁定跨度）；排序测试改为真实多形态构造（吞没 2 只 > 光头光脚 1 只）；表格数值列表头右对齐（th.num 覆盖）、列间距统一（padding 10/14px）、CDL 长函数名 max-width 省略 + title 悬停全名；点击形态行自动平滑滚动到个股列表（Card $el）；切换日期清空表格再加载；删除 Playwright 临时调试脚本 | - |

---

## 变更记录

### 2026-09-21 性能优化（实测 28.4s → 13.3s 冷扫 / 10ms 命中）

**问题**（浏览器 + 接口实测）：切换到未缓存的交易日时 `/api/local/market/patterns`
需 **28.4s**，前端整页白屏等待；根因实测拆解：

| 环节 | 优化前 | 优化后 |
|------|--------|--------|
| 取数窗口 | 自然日 2.5 倍估算（150 天 ≈ 100 万行） | 最近 LOOKBACK 个**交易日**（60 天 ≈ 41 万行，行数 -60%） |
| 取数通道 | `execute_query` 逐行构造 dict（含 40 万次 `dict(zip(...))`） | `db_pool.fetch_records` 元组快通道 |
| 分组 | 逐股 `DataFrame.set_index().sort_index()`（6700+ 次） | numpy 分组切片，直接产出 OHLC 数组 |
| 结果复用 | 仅进程内 TTL（交易 60s / 非交易 600s），重启或过期即重算 | 三级缓存：进程内存 → MySQL `pattern_scan_cache` → 实时计算 |
| 并发 | 预热与用户请求重复全量扫描 | 按交易日加锁，只算一次 |
| 触发 | 用户请求触发 | 启动预热最新交易日，其他日期按查询计算 |

**契约不变**：`scan_all` / `scan_pattern` 返回结构、口径（61 CDL、最后一根信号、
strength 符号与 200 强信号、不足 LOOKBACK 跳过）均未改动，实测三级缓存结果完全一致。

**新增实现锚点**：
- `client/services/db_pool.py::fetch_records`（大结果集快通道）
- `client/services/pattern_scanner.py::_load_all_arrays` / `_trading_dates_back` /
  `_load_persisted` / `_persist` / `prewarm` / `set_persist_enabled`
- `client/services/task_scheduler.py::_warm_patterns`（启动预热）
- 表 `pattern_scan_cache`（`Mysql/QTrader.sql`，运行时惰性建表）

**测试**：`tests/test_pattern_scanner.py` 23 用例（新增交易日窗口/缓存隔离用例）、
`tests/test_ai_tools.py`、`conftest.py` 全局关闭持久化避免跨用例污染。

### 2026-12-21 降低全市场日线读取内存

`pattern_scanner._load_daily_window` 一次读取归档日期窗口，MySQL 8 用 `JSON_ARRAYAGG` 按股票返回完整日线。聚合顺序不作假设，按每根实际日期升序还原开高低收数组，价格为空或非有限时明确报错。形态和相似走势继续通过 `_load_all_arrays` 取得实际截止日及数组。市场环境读取同一窗口的完整日期以披露交易日缺口，不另查一次日期或改变信号规则。

`tests/test_pattern_scanner.py` 在隔离 MySQL 临时表验证日期乱序、长假、缺日、未来数据和空价格。查询上界与返回日期采用已取得的最后一个实际归档日，请求日期早于全部归档时返回空日期和空结果。实库只读窗口对照见 27-SPEC。
