# 研报数据采集 MySQL 方案 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-08-05
- **负责人**：QTrader

## 1. 背景 / 目标

个股详情页研报模块（`07-个股详情页SPEC.md` §6.2）目前是前端占位（"研报数据对接后自动展示"），无数据支撑。需采集券商评级/目标价与盈利预测一致预期入 MySQL，作为研报列表、机构评级条形图（§6.3）与 AI 研报问答的数据基础。

本方案参考课程案例 `5-研报数据采集.py`，用 **东方财富和同花顺双数据源**采集，统一写 MySQL **`trade_report_consensus`**：

- **东方财富个股研报**：机构、评级、标题、原文和当年及次年 EPS。
- **同花顺盈利预测一致预期**：同预测年度的净利润均值。

核心去重策略：**只保存"观点变化"**——同一券商对同一股票的评级或目标价发生变化时才写入，避免券商反复发布研报但观点不变造成冗余。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据模型（MySQL `trade_report_consensus`）

建表语句见 `Mysql/QTrader.sql`（已存在，本次修正 `source_file`/`revenue_forecast` 注释语义）。

| 字段 | 语义 | 评级行（eastmoney） | 一致预期行（ths_consensus） |
|------|------|------|------|
| `stock_code` | 股票代码（含后缀） | 600519.SH | 600519.SH |
| `broker` | 机构名 / 一致预期标记 | 中邮证券 | `一致预期`（固定，不带家数） |
| `report_date` | 研报发布日期 / 预测年度末 | 2026-07-23 | 2026-12-31（当年预测年） |
| `rating` | 买入/增持/中性/减持/卖出 | 买入 | NULL |
| `target_price` | 目标价（东财研报源无该字段，留空） | NULL | NULL |
| `title` | 报告名称（摘要，评级行） | 需求根基稳固... | NULL |
| `url` | 东财研报网页地址（评级行，点击跳转） | https://data.eastmoney.com/report/info/AP...html | NULL |
| `eps_forecast_current` | 当年 EPS 预测均值 | NULL | 82.49 |
| `eps_forecast_next` | 次年 EPS 预测均值 | NULL | 81.87 |
| `revenue_forecast` | 当年净利润预测均值 | NULL | 859.89 |
| `source_file` | **数据源标识** | eastmoney | ths_consensus |
| `created_at` | 采集时间 | 自动 | 自动 |

> **注**：原表 `source_file` 注释为"PDF文件路径"、`revenue_forecast` 注释为"营收预测(亿)"。本方案将 `source_file` 复用作**数据源标识**（eastmoney/ths_consensus），`revenue_forecast` 存**净利润预测**，`title` 为研报摘要、`url` 为**东财研报网页地址**（2026-08-05 新增列；由接口 PDF 直链反推 infoCode 拼 `data.eastmoney.com/report/info/{infoCode}.html`，网页可正常跳转、不被 PDF 插件拦截），同步修正 `QTrader.sql` 注释（既有列字段名不变，兼容已有结构）。

**唯一键**：`UNIQUE KEY idx_consensus_unique (stock_code, broker, report_date)`。

- 评级行：同券商同报告期 ON DUPLICATE 更新 rating/target_price。
- 一致预期行：固定 `broker='一致预期'`、`report_date=预测年度末`，保证同一预测年度只保留一份，多天采集 ON DUPLICATE 更新为最新（避免参考代码"每天新增一行"的膨胀）。

### 2.2 采集（东方财富与同花顺）

东方财富研报清单同时支持日期区间和单股查询。交易日 08:00 先读取近 7 个自然日发布清单（含当天），分页核对总数、研报编号和日期，再重新采集清单中的股票（沪、深、北），不以近期已采集为跳过依据。单股按原口径读取近 3 年的评级和 EPS。项目只保存机构首次评级及后续评级变化，不保存所有研报全文。

| 数据源 | 接口 | 读入库字段 |
|---|---|---|
| 东方财富 | `reportapi.eastmoney.com/report/list` | 机构评级、发布日期、标题、原文链接、当年和次年 EPS |
| 同花顺 | 个股盈利预测页 `basic.10jqka.com.cn/new/{股票代码}/worth.html` | 与 EPS 同一预测年度的净利润均值（亿元） |

网络异常、无效分页或预测页格式错误计为失败；只有来源明确无数据才按无数据处理。无新评级、预测值无变化时不重复写入；确实取不到某预测值时，保留库内同年度已有值。单股采集时间只用于核对，不作为定时任务跳过依据。

**入库口径**：第一条有效评级和后续机构观点变化才入库；同一机构每天最多保留一条，旧评级不覆盖已知较新的观点。评级保留近三年，目标价源端未提供则留空，点击研报标题打开东财原文页。EPS 是东财近三年研报中对应年度预测值的均值；当年净利润取同花顺当年均值。评级及预测按 `source_file` 区分。

### 2.3 API 与加载

```
GET  /api/local/market/report/consensus?code=600519.SH&page=1&page_size=10
POST /api/local/market/report/collect  {code}
POST /api/local/market/report/collect-all
```

- 个股详情优先从库读取研报；为空时按需触发单只采集，最多轮询约 45 秒。研报 Tab 展示评级分布、一致预期和分页列表，每页默认 10 条（API 上限 100）。返回 `{total, page, page_size, items, rating_dist}`；评级分布取库内全部评级行，与分页无关。
- 「数据中心 → 研报」手动启动和停止统一任务 `report`；旧全市场入口转到同一任务。历史记录展示扫描区间、发布篇数、处理标的、评级新增、预测更新与失败原因。

## 3. 验收标准

- [x] 单只采集：东财评级 + 同花顺一致预期写入 MySQL `trade_report_consensus`。
- [x] 观点变化去重：同一券商评级/目标价未变不重复入库。
- [x] 一致预期幂等：同一预测年度重复采集不产生多行（唯一键 + ON DUPLICATE 更新）。
- [x] 全市场采集：以近 7 天的实际发布清单选股，包括北交所；同一批数据可以复跑。
- [x] 只收录近 3 年研报：采集按日期过滤 + 入库后清理超期旧评级行，查询只返回近 3 年数据。
- [x] 查询 API 返回评级列表（机构/评级/日期）与一致预期（EPS/净利润预测）。
- [x] 交易日 08:00 按近期发布清单采集，手动入口与定时任务共用运行记录并防重入。
- [x] 前端研报 Tab 接通：**进入个股详情页即触发采集**（onMounted/路由切换），先查 MySQL 立即展示，数据空时后台采集并轮询刷新；评级分布柱状图 + 一致预期卡片 + 评级彩色标签 + 摘要 + 点击跳转东财研报网页。
- [x] 无数据股票（次新股）采集为空时轮询结束复位"采集中"，显示"暂无研报数据"，UI 不死锁。
- [x] 后端用例覆盖分页异常、年度对齐、重复入库和任务状态。

2026-11-15 生产验收：11 月 12–14 日补入 36 条评级记录；85 只预测回补候选中新增 11 只、更新 73 只、原值一致 1 只。数据中心实点启动任务（记录 #580），核对 11 月 9–15 日来源发布 221 篇，处理 209 只，失败 0；同一批数据复跑新增评级和预测更新均为 0。
- [x] 文档 / 示例已同步（本 spec、spec/README.md、tests/README.md、QTrader.sql 注释）。

## 4. 实现锚点

- 存储读写：`client/services/report_storage.py` — `save_recommend_records` / `save_consensus_record` / `query_stock_report` / `_rating_distribution` / `delete_old_reports` / `get_recently_collected` / `get_all_stock_codes`
- 采集器：`client/services/report_collector.py` — `ReportDataCollector`（`fetch_research_report` / `deduplicate_recommend` / `_consensus_values` / `fetch_profit_forecast` / `_report_url` / `_recommend_rows` / `collect_for_stock` / `collect_all`）+ `_cutoff_date`（近 3 年截止）+ 定时守护线程（`_next_collect_seconds` / `_collect_round` / `start_report_collector`）
- API：`client/app/market_api.py` — `report_consensus` / `report_collect` / `report_collect_all`；统一调度由 `task_registry.py` 注册
- AI 工具：`client/tools/market_tools.py` — `get_report_data`（包装 `query_stock_report`，返回评级列表 + 一致预期 + 评级分布，已注册 Action）
- 研报工具接受六位股票代码和带交易所后缀的代码，同一股票两种写法的查询结果一致。翻过末页时返回空列表、真实总条数及全量评级分布；只有总条数为零时才提示暂无研报。
- 建表/注释：`Mysql/QTrader.sql` → `trade_report_consensus`
- 前端：`client/ui/src/api/market.ts`（`getReportConsensus` / `postReportCollect`）、`stores/market.ts`（研报状态 + `fetchReport` + `switchReportPage`）、`components/common/ReportList.vue`（评级分布柱状图/一致预期卡片/评级列表/摘要/跳转/分页）、`pages/StockDetailPage.vue`（研报 Tab）
- 测试：`tests/test_report_storage.py`（12 项）/ `tests/test_report_collector.py`（26 项）/ `tests/test_report_api.py`（5 项）/ `client/ui/src/stores/market.test.ts`（研报 3 项）

## 5. 兼容性影响

- **表结构**：字段名不变，仅修正 `source_file`/`revenue_forecast` 注释语义（DDL 注释变更，不改字段/索引，无需迁移数据）。
- **前端**：研报 Tab 展示属后续（`07-个股详情页SPEC.md` §6.2），本次提供查询 API 供其调用。
- **新增**：market_api 新增 3 个路由，无既有行为变化。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-05 | 初稿 — AkShare 双源（东财评级 + 同花顺一致预期）采集入 MySQL `trade_report_consensus`，观点变化去重 + 全市场多线程 + 7 天跳过 | 参考 `5-研报数据采集.py` |
| 2026-08-05 | 数据源修正：参考代码的 `stock_institute_recommend_detail` 实际抓新浪 `vIR_StockSearch`，实测页面已下线（HTML 错误页）→ 改用东财 `stock_research_report_em`（reportapi.eastmoney.com），一次返回研报列表含评级/机构/日期/2026-2028 EPS 预测/PDF 链接；EPS 一致预期改由东财源聚合，同花顺源仅补净利润；评级行无 target_price（东财源无该字段），按机构+评级变化去重 | 实测 600519 入库评级 55 条 + 一致预期 1 条 |
| 2026-08-05 | 加载方式落地（定时 + 前端按需）：新增每日 15:50 全市场定时守护线程（`start_report_collector`，server.py 注册）；前端研报 Tab 接通——进入详情页切研报 Tab 先查 MySQL 立即展示、数据空时 `POST /report/collect` 按需采集并轮询刷新，`ReportList.vue` 展示一致预期卡片 + 评级彩色标签 | — |
| 2026-08-05 | 研报展示增强：`trade_report_consensus` 加 `title`（报告名称/摘要）+ `url` 列（QTrader.sql + ALTER）；东财研报源采集时提取报告名称；前端评级行显示摘要 + 整行点击跳转 + 评级分布柱状图，对应 §6.3 机构评级 | 实测 600519 重采 56 条全含摘要+链接 |
| 2026-08-05 | 跳转地址改为东财研报**网页**：接口 PDF 直链易被浏览器拦截，新增 `_report_url` 从 `H3_{infoCode}_1.pdf` 反推 infoCode 转 `data.eastmoney.com/report/info/{infoCode}.html`（实测 200 + text/html），存量 44 条 PDF 直链已回填网页地址 | — |
| 2026-08-05 | 前端"采集中"卡死修复：无研报数据股票（次新股 603178 实测采集空）查询恒 `total=0`，原轮询 60s 等不到数据不复位 `reportCollecting`，UI 一直"采集中"。修复：轮询上限 30→15 次（~45s）、切股时复位采集状态、轮询结束无论有无数据都复位 | — |
| 2026-08-05 | 进入详情页即采集研报：`StockDetailPage` `onMounted`/`watch` 路由切换时并行触发 `fetchReport`（原仅在切到研报 Tab 时才采），研报 Tab 展示时数据已在后台准备；实测 600036 进入即采 36 评级 + 1 一致预期 | — |
| 2026-08-05 | 研报列表分页：`query_stock_report` 改分页查询（page/page_size、真实 total、全量 `rating_dist` 评级分布不随分页变化）；`/report/consensus` 接受 page/page_size；前端每页 10 条分页控件 | — |
| 2026-08-05 | 只收录近 3 年研报：采集 `fetch_research_report` 按 `report_date >= 今天-3年` 过滤 + 入库后 `delete_old_reports` 清理超期旧评级行；实测 600519 采集前 48 条 3 年前旧数据 → 采集后 0 条，留存 10 评级+1 一致预期（2023-08 ~ 2026-04） | — |
| 2026-08-05 | 定时采集时间改为**每日 8:00**（盘前更新当日研报，原 15:50 盘后） | — |
| 2026-08-05 | 研报 AI 工具注册：`market_tools.get_report_data`（包装 `query_stock_report`，入参 code/page/page_size，返回评级列表 + 一致预期 + `rating_dist` 评级分布），挂入 TOOLS 注册为 Action，AI 可回答研报/评级/一致预期问题 | 后端 +3 用例（test_regression） |
