# 财务数据采集 MySQL 方案 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-11-14
- **负责人**：QTrader

> **当前实现**：财务采集只走 **QMT 共享内存**（`QmtSharedSource.collect_financial` /
> `collect_all_financial`）。按带表名前缀的字段列表调用 `ContextInfo.get_raw_financial_data`，
> 指定 `report_time`，将毫秒时间戳按北京时间合并为报告期。缓存缺少新报告时，
> 在 QMT「操作 → 数据管理 → 补充数据 → 财务数据」补齐。下文的直连、HTTP 和逐日归集说明是历史记录。

## 1. 背景 / 目标

对话查询最新财报时，按用户点名的公司核对巨潮最新定期报告的报告期和披露日期。若财务库未覆盖该期，`get_financial_data(report_period=...)` 通过共享通道按证券只读核对该期指标。实际公告与财务数值分别保留来源，官网已披露但数值仍缺时保留已核实的日期。[对话取证契约](106-Agent子任务执行与计划确认SPEC.md)

个股详情页财务数据卡片（`07-个股详情页SPEC.md` §6.5）需要每期（季度报告期）基本面数据支撑：核心指标 12 格、营收/净利润趋势图、财务明细表，以及 AI 工具 `get_financial_data` 的基本面问答。

财务数据来源是 **QMT 客户端内置的财务报表**（Balance/Income/CashFlow/PershareIndex），通过两套数据源采集：

- **miniQMT xtdata 直连**（`FinancialDataCollector`）：`download_financial_data2` 下载报表到本地缓存 + `get_financial_data` 批量读取。
- **QMT HTTP 桥接**（`QmtHttpSource`，激活数据源 `qmt_http`）：走大QMT 原生 `ContextInfo.get_financial_data`（`CY_QMT_API` 的 `/api/data/financial_data`），不依赖 miniQMT 数据服务。

两源统一由 `financial_storage` 解析为标准报告期记录，**幂等写入 MySQL `trade_stock_financial`**（同股票同报告期更新），切换数据源不影响采集与查询。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据模型（MySQL `trade_stock_financial`）

建表语句见 `Mysql/QTrader.sql`（已存在，字段齐全）。

| 字段 | 语义 | 单位 | 来源表 / 字段 |
|------|------|------|--------------|
| `stock_code` | 股票代码（含后缀） | - | 600519.SH |
| `report_date` | 报告期末日（标准季度末） | - | m_timetag → YYYY-MM-DD |
| `report_type` | Q1/Q2/Q3/Q4（由报告期派生） | - | m_timetag MMdd 映射 |
| `revenue` | 营业收入 | 元 | Income.revenue |
| `net_profit` | 净利润（优先归母） | 元 | Income.net_profit_incl_min_int_inc → excl 兜底 |
| `eps` | 基本每股收益 | 元 | PershareIndex.s_fa_eps_basic |
| `roe` | 净资产收益率 | % | PershareIndex.du_return_on_equity（缺失时 净利/净资产 派生） |
| `roa` | 总资产收益率 | % | 派生 net_profit / total_assets |
| `gross_margin` | 毛利率 | % | PershareIndex.gross_profit / sales_gross_profit |
| `net_margin` | 净利率 | % | 派生 net_profit / revenue |
| `debt_ratio` | 资产负债率 | % | PershareIndex.gear_ratio 优先，缺失时 tot_liab / tot_assets |
| `current_ratio` | 流动比率 | 倍 | 派生 current_assets / current_liab |
| `operating_cashflow` | 经营活动现金流 | 元 | CashFlow.net_cash_flows_oper_act |
| `total_assets` | 总资产 | 元 | Balance.tot_assets |
| `total_equity` | 净资产 | 元 | Balance.total_equity |
| `bps` | 每股净资产 | 元 | PershareIndex.s_fa_bps |
| `ocfps` | 每股经营性现金流 | 元 | PershareIndex.s_fa_ocfps |
| `data_source` | 采集源标识 | - | miniqmt / qmt_http / qmt / sqlite |
| `fetched_at` | 采集时间 | - | 自动 |

**唯一键**：`UNIQUE KEY idx_fina_code_date (stock_code, report_date)` —— 一个报告期只保留一条记录，重复采集 `ON DUPLICATE KEY UPDATE` 更新为最新（幂等，不产生逐日垃圾行）。历史垃圾行已由 `demo/clean_financial_dups.py` 清理（2026-08-03，保留 2781 行标准季度末 03-31/06-30/09-30/12-31）。

### 2.2 解析（双源统一）

**xtdata 报表**（`parse_financial_tables`）：输入 `{表名: DataFrame|list[dict]}`（miniQMT 直连返回 DataFrame，QMT HTTP 桥接返回 list[dict]），统一解析。

- **报告期对齐**：以 PershareIndex（每股指标）行数为准，缺失回退 Income；`m_timetag`(YYYYMMDD) 派生 `report_date` / `report_type`（`_REPORT_TYPE_MAP`：0331→Q1、0630→Q2、0930→Q3、1231→Q4，其他默认 Q4）。
- **字段双名兼容**：xtdata 直连用短名（`revenue`），ContextInfo 用带前缀名（`ASHAREINCOME.revenue`），`_field`/`_num` 按名字列表逐个取。
- **派生指标**：`roa` / `net_margin` / `debt_ratio` / `current_ratio` 在字段缺失时由基础字段计算（`_safe_divide`，除零/None 返回 None，pct 乘 100，钳位到 DECIMAL(10,4) 范围）。
- **过滤**：营收/净利/EPS/总资产全为 None 的记录丢弃。

**ContextInfo 归集**（`parse_contextinfo_financial`）：兼容新旧两版返回结构，按首键值类型自动分派——

- **新版报告期结构**（`_parse_ctx_report_records`）：`{股票: [{end_date, 字段短名: 值}, ...]}`，直接按报告期解析（QMT `FinancialDataHandler` 用 `get_raw_financial_data` + `_serialize_financial` 组织）。
- **旧版逐日快照**（`_parse_ctx_daily`）：`{字段: {交易日: 值}}`，营收字段按值突变切分为值段（每段 = 一个报告期），`report_date` 取值段开始日不晚于的最近标准季度末（`_prev_quarter_end`），各字段取值段内最后一天快照。

> **ContextInfo 字段**：请求用带前缀名（`CTX_FIELDS`，如 `ASHAREINCOME.revenue`），QMT 返回时去前缀为短名，`_CTX_FIELD_MAP` 建立 短名 → 标准字段 映射。

### 2.3 写入（幂等）

- `save_financial_records(code, records, data_source)`：单只共用批量事务，按 `(stock_code, report_date)` 幂等更新，返回提交的记录数。
- `save_financial_records_many(items, data_source)`：批量事务写入，提交后返回 `{collected, failed}`；发生写入或提交错误则回滚并抛出异常。
- `get_latest_report_dates(codes)`：查询各股 MySQL 中已有最新报告期，不作为本轮采集的完成依据。

### 2.4 采集（共享内存 + 断点 + 定时）

**范围**：通过 `CTX_FIELDS` 指定利润表、资产负债表、现金流量表和主要指标中的具体字段，查询 2023-01-01 至运行当日的报告。

**读取**：严格读取沪深北 A 股清单，排除基金和 ETF，每批最多 50 只，一次请求原始报告。缺少股票响应视为失败，只有该股票明确返回无报告时才跳过。即使相邻两期营收相同，也按两个真实报告期保存。

**断点续传**：每批事务提交后记录已写入和明确无报告的股票。部分失败或取消保留断点；同日续跑跳过已完成代码，整轮成功后清理。定时和全市场手动采集共用运行锁。

**定时任务**：由任务中心的 `financial` 任务于交易日的周一 **07:00** 启动。手动入口位于「数据中心 → 财务」，与定时任务共用运行状态、停止操作和采集记录。整轮跳过写入 `skipped` 并记录原因；旧版误记为完成的整轮跳过不计入最近成功时间。

**执行结果**：`collected` 是已写入或更新的标的数，数字 `skipped` 是源端无可用财报的标的数。库内最新报告期及其变化分别由 `latest_report_date`、`report_period_advanced` 表示；报告期未推进时仍可能补入同一季度的标的。

### 2.5 API 与加载

```
GET  /api/local/market/financial?code=600519.SH&report_type=Q1   # 查询（report_type 可选）
POST /api/local/market/financial/collect  {code}                  # 单只异步采集（防重入）
POST /api/local/market/financial/collect-all                      # 全市场异步采集（防重入）
```

- **查询**：`GET /financial` → `get_financial_data`（AI 工具，`client/tools/market_tools.py`）→ `query_stock_financial`，返回 `{code, data(items), total}`。`items` 字段与表列对齐（17 字段，含 `roa/net_margin/current_ratio/operating_cashflow/total_assets/total_equity`）。**期数上限 10**：不传 `report_type` 返回最近 10 期，传则按类型过滤最近 10 期（供趋势图近 8 期 + 明细表 10 行）。
- **采集**：`POST /financial/collect` 后台线程走当前激活数据源采集（`_get_source().collect_financial`），立即返回"采集中"不阻塞页面；`_financial_collecting` 集合 + 锁防重入（同股采集期间重复请求直接返回采集中）。
- **全市场入口**：数据中心走 `POST /api/local/tasks/financial/trigger`；旧 `POST /financial/collect-all` 兼容同一任务，仍返回 `collecting`。

**加载方式（双通道）**：
- **每周定时**：交易日周一 07:00 运行全市场财务采集，调度和缺口检查共用 `collection_schedule.py`。
- **前端按需**：进入个股详情页 `loadFinancialData` 先查 MySQL 立即展示 → 无数据时 `POST /financial/collect` 后台采集 → 轮询至入库自动刷新（最多 60 秒，切股停止轮询）；`financialLoading`/`financialCollecting` 状态驱动占位提示。

### 2.6 前端展示（`StockDetailPage.vue` 财务 Tab，三区域）

- **区域一 · 核心指标 12 格**：最新报告期 3 行 × 4 列卡片（营业收入/净利润/EPS/ROE/ROA/毛利率/净利率/负债率/流动比率/经营现金流/总资产/净资产），标题"核心指标（2026 一季报）"（`reportLabel` 动态报告期中文名：Q1 一季报 / Q2 中报 / Q3 三季报 / Q4 年报）。金额统一**元 → 亿**（2 位小数），百分比 2 位，比率 2 位。
- **区域二 · 营收/净利润趋势图**（`FinancialChart.vue`，ECharts）：柱状图 = 营收（亿元，蓝），折线 = 净利润（亿元，橙）；**双 Y 轴**（左营收、右净利润）；图例顶部居中；**X 轴下方标注营收同比涨跌幅**（与去年同期同报告期类型对比，正红负绿，无同比显示 --）；tooltip 展示报告期 / 营收 / 净利润及各自同比。
- **区域三 · 财务明细表**：倒序前 10 期 × 11 列（报告期/营收/净利润/EPS/ROE/ROA/毛利率/净利率/负债率/流动比率/经营现金流），**净利润与经营现金流列正红负绿**。

**前端纯函数**（`client/ui/src/utils/financial.ts`，可单测）：金额/百分比/普通数值格式化、报告期中文名、同比涨跌幅、趋势数据构建。

### 2.7 已知可疑行为 / 现状锁住点

- **`download_financial_data` 卡死**：原接口在本环境下载报表无数据，**必须用 `download_financial_data2`**（带回调）。
- **QMT 财务缓存由用户更新**：采集只读共享内存中的原始报告，不触发 QMT 下载。
- **ContextInfo 旧版逐日归集依赖值突变**：营收字段在报告期切换时值突变作为切分段依据；若个别股票某期营收恰好不变可能合并期（新版报告期结构已规避）。
- **报告期对齐以 PershareIndex 为准**：PershareIndex 缺失时回退 Income 行数对齐；两表行数不一致时按索引位置配对（xtdata 同一次下载保证对齐）。
- **采集窗口**：起始日为 2023-01-01，结束日取运行当日。
- **查询期数上限 10**：2026-08-05 由 4 扩至 10，`LIMIT` 硬编码于 `query_stock_financial` 两处 SQL。
- **金额单位"元"**：数据库存元，前端展示转亿（`fmtYi`）；AI 工具返回原始元数值。
- **毛利率字段名两源不同**：xtdata 短名 `gross_profit`，ContextInfo 短名 `sales_gross_profit`，`_field` 名字列表双兼容。

## 3. 验收标准

- [x] 采集（单源）：QMT 共享内存（`QmtSharedSource`）可写入 MySQL `trade_stock_financial`。
- [x] 报告期解析：`m_timetag` → `report_date`/`report_type` 正确；Income/PershareIndex/Balance/CashFlow 合并；14 项指标字段（含派生 roa/net_margin/current_ratio/debt_ratio）齐全。
- [x] ContextInfo 两版兼容：新版报告期结构直接解析、旧版逐日快照值突变归集，自动分派。
- [x] 幂等写入：同股票同报告期重复采集不产生重复行（唯一键 + ON DUPLICATE KEY UPDATE）。
- [x] 全市场采集：同日断点只跳过本轮已提交或明确无报告的股票，未完成股票可续采；支持单只 `collect_financial`。
- [x] 定时采集：交易日周一 07:00，和手动采集共用断点与运行锁。
- [x] 查询 API：`GET /financial` 返回 17 字段 items（含 roa/net_margin/current_ratio/operating_cashflow/total_assets/total_equity），期数上限 10；支持 `report_type` 过滤。
- [x] 前端财务 Tab 三区域：核心指标 12 格（报告期标题）+ ECharts 营收/净利润双轴趋势图（同比涨跌幅正红负绿 + tooltip）+ 明细表 10 行（净利润/现金流正红负绿）。
- [x] 进入详情页按需采集：无数据时后台 `POST /financial/collect` 并轮询自动刷新（最多 60 秒，切股停止）。
- [x] 后端测试（财务存储 29 项 + 采集定时 6 项 + QMT HTTP 财务 7 项）与前端纯函数测试（20 项）全绿，存量测试无回归。
- [x] 文档 / 示例已同步（本 spec、spec/README.md、tests/README.md、QTrader.sql）。

## 4. 实现锚点

- 解析/存储：`client/services/financial_storage.py` — `parse_financial_tables` / `parse_contextinfo_financial`（`_parse_ctx_report_records` / `_parse_ctx_daily`）/ `save_financial_records` / `save_financial_records_many` / `get_latest_report_dates` / `query_stock_financial` / `_CTX_FIELD_MAP` / `CTX_FIELDS`
- 采集器（QMT 共享内存）：`client/services/qmt_shared_source.py` — `_fetch_financial_map` / `collect_financial` / `collect_all_financial`
- 数据源契约：`client/services/data_source.py` — `collect_financial` / `collect_all_financial`（`DataSource` 接口）
- API：`client/app/market_api.py` — `financial_data` / `financial_collect` / `financial_collect_all`；`client/tools/market_tools.py` — `get_financial_data`；`task_registry` 的 `financial` 任务共用全市场采集逻辑。
- 建表：`Mysql/QTrader.sql` → `trade_stock_financial`
- 前端：`client/ui/src/types/index.ts`（`FinancialData` 17 字段）、`client/ui/src/utils/financial.ts`（纯函数）、`client/ui/src/components/chart/FinancialChart.vue`（ECharts 趋势图）、`client/ui/src/pages/StockDetailPage.vue`（财务 Tab 三区域）、`client/ui/src/api/market.ts`（`getFinancialData` / `postFinancialCollect`）
- 测试：`tests/test_financial_storage.py`（29 项）/ `tests/test_financial_collector.py`（6 项）/ `tests/test_qmt_http_financial.py`（7 项）/ `client/ui/src/utils/financial.test.ts`（20 项）

## 5. 兼容性影响

- **表结构**：字段早已齐全（2026-08-03 合并 SQLite 独有列迁移 MySQL），本次无 DDL 变更。
- **查询期数**：`query_stock_financial` LIMIT 4 → 10，AI 工具 `get_financial_data` 返回期数变多（向后兼容，仅返回更多历史期）。
- **前端**：财务 Tab 展示由"6 格指标 + CSS 柱状图"重构为"12 格指标 + ECharts 趋势图 + 明细表"，纯展示层改动，接口不变；`FinancialData` 类型补 6 字段（roa/net_margin/current_ratio/operating_cashflow/total_assets/total_equity），与后端返回对齐。
- **新增**：market_api 3 个路由（查询/单只采集/全市场采集），无既有行为变化；`collect-all` 供手动全量触发与定时线程共用。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-07-31 | 初版 §6.5 落地：`FinancialDataCollector` 用 `download_financial_data2` + `get_financial_data` 解析 8 项指标入 `stock_financial` 表，增量断点续传；注册 AI 工具 `get_financial_data`；`/financial` 查询 + `/financial/collect` 单只采集路由 | 07 spec §6.5 |
| 2026-07-31 | 异步采集：`/financial/collect` 后台线程 + 防重复锁，详情页进入无数据自动采集并轮询刷新（最多 60 秒） | 07 spec §6.5 |
| 2026-08-03 | 存储迁移 MySQL + 双源：字段合并 SQLite 独有列（eps/bps/ocfps/report_type）到 `trade_stock_financial`；`financial_storage` 统一解析/入库，miniQMT 直连 + QMT HTTP ContextInfo 双源采集；清理 2781 行逐日重复垃圾行（`demo/clean_financial_dups.py`） | 内存档 |
| 2026-08-03 | 适配新版 CY_QMT_API 财务结构：`FinancialDataHandler` 改 `get_raw_financial_data` + `_serialize_financial` 返回报告期结构；`parse_contextinfo_financial` 新旧两版兼容；删除 10 个无效 `/api/xtdata/*` handler | 实测 600519/000001 Q1-Q4 正确 |
| 2026-08-05 | 查询期数扩至 10 + 前端三区域重构：`query_stock_financial` LIMIT 4→10（两处）；`FinancialData` 补 6 字段；新增 `utils/financial.ts` 纯函数（20 用例）与 `FinancialChart.vue`（ECharts 营收柱+净利润折线双轴图、同比涨跌幅、tooltip）；财务 Tab 重写为核心指标 12 格 + 趋势图 + 明细表（净利润/现金流正红负绿） | 后端 390 / 前端 58 用例全绿 |
| 2026-08-11 | 采集排除 ETF：`collect_all_financial` 采集范围过滤 `_is_etf`（全市场 6880 只中 1216 只 ETF 无财报，被逐只拉取并虚计失败），修复失败率 ~25%→接近 0 | 后端 713 全绿 |
