# 新闻采集 MySQL 方案 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / ai-agent
- **更新于**：2026-11-15
- **负责人**：QTrader

## 1. 背景 / 目标

原新闻链路（`09-个股新闻模块SPEC.md`）基于 SQLite：Charles 每 30 分钟扫持仓/跟踪股新闻入库、LLM 逐条分析，30 天后清理。存在三个问题：存储仅覆盖持仓/跟踪股、采集依赖 QMT 数据源拿股票名称（数据源离线时采集失败）、全量 LLM 分析成本高。

本方案将新闻链路整体迁到 **MySQL `trade_stock_news`**，采集覆盖**全市场**，存储与精析分层：

- **个股与全市场采集**：个股详情页按需增量；全市场不再自动采集，由「数据中心 → 新闻」手动补采。关注快讯见 §2.6。
- **名称获取独立于数据源**：用东财 suggest 接口查股票名称（代码↔名称双向），QMT/数据源离线也能采集。
- **按需精析**：采集时关键词打标（sentiment/score/important，免费全覆盖），LLM 精析**按需触发**——用户进入个股详情页或 AI 对话查询该股新闻时才精析该股，针对性强、成本极低。

## 2. 契约（对外行为，必须稳定的那部分）

个股页全文搜索绑定发起请求时的证券代码。切换证券或清除搜索后忽略迟到结果。查询失败保留关键词并说明原因，只有查询成功、命中数为零时才展示「无匹配新闻」。窄屏下快讯来源和收录时间可另起一行。

### 2.1 数据模型

存储于 MySQL `QTrader.trade_stock_news`，建表语句见 `Mysql/QTrader.sql`。

- **股票代码/名称分离**：`stock_code` 只存标准代码（`600519.SH`），`stock_name` 存中文名称；采集时写入，杜绝名称误入 stock_code。
- **股票字典表 `trade_stock`**：代码→名称/行业稳定映射（代码主键 + 名称 + 交易所 + 行业），akshare 初始化全市场约 5500 只，行业用东财 ulist f100 批量填充；`get_stock_name_map` 优先读此表（索引查询快）。
- **新闻字段**：采集写入 `content`（新闻全文）、`sector_code`（行业，从 `trade_stock.industry` 带出）、`stock_name`；`is_read`（前端已读）预留待前端交互。
- **去重唯一键**：`UNIQUE KEY idx_news_dedup (source_url)` —— 同一新闻（同原文链接）不重复入库。
- **多股票归属**：保留原文及首次命中的股票；东财在另一只股票的搜索结果中也返回同一链接且通过现有过滤时，在 `trade_stock_news_link` 幂等写入 `(stock_code, news_id)`。个股列表和限定股票的搜索查询两种归属，精析结果仍按原文共享。存量首次归属无需迁移，历史上未记录的其他归属随按需刷新补齐，不从标题或精析标签推断。
- **sentiment 存储值**：`positive / negative / neutral`（表注释约定）；前端展示值 `bullish / bearish / neutral` 由 API 查询层映射，二者不混存。
- **sentiment_score**：-1~1。关键词打标时 = max(-1, min(1, 正词数-负词数))；LLM 精析时 bullish=1 / bearish=-1 / neutral=0。
- **LLM 副产物字段**：`sentiment_reason` / `related_stocks`(JSON数组) / `related_sectors`(JSON数组) / `analyzed_at`。
- **未精析语义**：`analyzed_at IS NULL` = 仅有关键词打标，等待/不参与 LLM 精析。

### 2.2 采集

| 通道 | 触发 | 范围 | 请求量 | 结果 |
|------|------|------|--------|------|
| 详情页、Agent 按需 | 页面先 `GET /news` 查库，再 `POST /news/fetch`；Agent 请求第一页时调用同一刷新服务 | 任意单只股票 | 最多两页，每页 10 条，五分钟内复用成功检查 | 后台采集，列表按实际采集状态更新，精析独立 |
| 全市场 | 仅在数据中心手动触发 | 日 K 库已有的沪深 A 股及北交所 920 号段股票；排除 ETF 等非 A 股 | **名称批量预取**（trade_stock 字典）+ **单线程**搜索，最多两页，每页 50 条；请求限速和前台优先不变 | 按原文链接增量补录（含迟收）；逐股提交 MySQL 断点，每尝试 100 只及收尾报告进度 |

- **东财搜索**：`search-api-web.eastmoney.com/search/jsonp`，**用股票中文名称**搜索（无简称时使用六位代码），结果过滤——标题必须含股票名称或代码，剔除泛行业新闻。
- **分页与顺序**：页码 `pageIndex`、每页条数 `pageSize` 和按发布时间倒序 `sort: time` 都放在请求 JSON 的 `param.cmsArticleWebOld` 下；页码从 1 开始。应用按原有标题规则过滤上游每页结果，保留上游顺序。批量和按需都允许补录较晚进入搜索的文章；第一页有原始结果时继续核对下一页，即使本页无匹配。批量记录须有原文链接和可解析的发布时间。
- **名称来源（trade_stock 字典）**：`trade_stock` 表（代码→名称，akshare 初始化）；`get_stock_name_map` 读字典表，表空时 akshare 自动初始化，北交所 920 号段按 `.BJ` 保存。2026-11-15 以北交所官方上市名录核对并补录日 K 库内 355 只股票简称。个股资讯搜索不依赖 QMT。
- **批量预取**：全市场定时采集前，从 `trade_stock` 字典一次性取全市场 {code: name}（`get_stock_names_batch`）；`fetch_and_store_stock_news(code, stock_name)` 支持外部传入名称，未传时内部查字典。详情页按需走单只查询。
- **代码规范化**：入库/查询前统一 `resolve_stock_code`（标准代码原样、中文名称用东财 suggest 转代码），杜绝 AI 传名称导致名称误入库、前端按代码查不到。
- **关键词打标**：采集入库时对标题匹配词表（正/负/重要词），写 `sentiment / sentiment_score / is_important`。
- **请求控制**：全市场与前台个股按需搜索共享请求许可，同一进程同时最多一个个股搜索请求。相邻请求发起时间至少相隔 1 秒，且上一次请求结束后的随机等待仍须满足；这是本地限速配置。每页都要取得许可；等待中的前台请求优先，已发出的请求不抢占。连接超时均为 8 秒，盘后读取超时为 20 秒，前台仍为 8 秒。盘后单股因网络超时回滚后，等待 3 秒并只重试一次；等待期间允许取消。收到 HTTP 429 遵守 `Retry-After`，未给出时等待 60 秒；后台本次停止，不立即重试。连续 3 只股票重试后仍超时，或失败达到 30 只且占比超过 30%，也停止本次尝试。关注快讯接口不参与这条队列。
- **批量进度和续跑**：`trade_stock_news_collect_progress` 按股票代码和班次记录完成，沿用工作日 15:10 作为断点日期分界，不触发任务。新闻和完成标记同一事务提交；正常无新增也记完成，必要页失败则整只回滚。同班次手动续跑只请求未完成股票，两周前的断点清理。未完成的手动任务不会记为成功。

#### 手动选择补采范围

数据中心手动补采可以选择近期个股文章、按发布日期核对文章、按交易日补扫关注快讯。文章范围可选全市场或单只沪深北 A 股。起止均含当天，按北京时间发布时间筛选。日期范围的全市场断点与原有近期批次相互独立。必须翻到区间起点之前或核实来源结果已穷尽，才记该股票完成。来源失败、分页中止、日期未核实均保留未完成状态。

关注快讯按所选日期预览，显示当日扫描截止、可续扫区间及无法核实关注范围的区间。盘后中断可用该日最后一次确认的关注范围补到 16:00。当日范围未归档时说明原因。历史补扫写入真实取得时间，沿用原快讯 ID 去重，仅更新目标日进度。重复操作可续扫或返回已核对。

### 2.3 精析（按需）

- 采集入库的新闻**默认只有关键词打标**（免费、即时），`analyzed_at IS NULL`。
- **LLM 精析按需触发**：用户进入个股详情页（`/news/fetch` 采集后）或 AI 对话查询该股新闻（`get_stock_news` 工具）时，才对**该股**未精析新闻（`analyzed_at IS NULL`）触发精析，每批最多 20 条。
- LLM 产出 `sentiment + reason + summary + stocks + sectors`，写回 MySQL（sentiment 转 positive/negative/neutral，补 `sentiment_score / sentiment_reason / summary / related_stocks / related_sectors / analyzed_at`），并覆盖关键词打标的 sentiment。
- **异步执行**：精析在后台线程运行；页面先在采集完成后显示新闻，再按独立精析状态更新标签。
- **防重入**：同一股票的触发精析用集合 + 互斥锁防重复启动线程。
- **前端标签**：未精析（`analyzed_at IS NULL`）显示"分析中..."；精析完成后显示 LLM 判定的 利好/利空/中性（利好利空是 LLM 结论，不用关键词打标冒充）。

### 2.4 API

```
GET  /api/local/market/news?code=600519.SH&page=1&page_size=10   # 查 MySQL，sentiment 映射回 bullish/bearish/neutral
POST /api/local/market/news/fetch  {code, force?: boolean}       # 发起按需刷新，返回当前状态
GET  /api/local/market/news/fetch?code=600519.SH                 # 只读刷新状态，不触发采集
```

单股刷新：同一股票只有一个在途任务；默认五分钟内复用成功检查，手动刷新可绕过复用。最多同时采两只，含排队共 16 只，超出时返回 `busy`。返回 `status`、`count`（该股新增可见新闻数，含新增归属）、`checked_at`（上次完整成功检查时间）、`analyzing`（精析独立进行）。第一页搜索失败标为 `failed`；后续页失败保留已提交的新闻并返回 `partial`，不前移成功检查时间；`completed` 且 `count=0` 表示本次有限页搜索无新增。Agent 第一页最多等待 8 秒，未完成时仍说明已有记录未确认最新；后续页面只查询本地记录。

按需搜索在有限页内允许补录晚出现的文章，以原文链接去重。仅过滤后为空且原始页有内容时仍查下一页。

个股搜索每页失败时记录股票代码、页码、耗时（已发出的请求从发出时计时）、原始异常链及可用的 HTTP 状态码。连接超时、读取超时和东财 HTTP 429 分别标记；本地冷却期内未发出请求则标记为冷却，不记为新的 HTTP 429。

刷新状态另提供可空的 `error_kind`。Agent 第一页查询正常完成但无记录时返回空结果；未完成或失败则标为工具失败。已有新闻明确标记为未核实的已收录记录，不送模型作最新新闻解释。后续页只查本地记录。错标的或无归属的条目拒绝展示。

### 2.5 已知可疑行为 / 现状锁住点

- **数据缺口**：全市场新闻没有每日应采日期，不参与定时缺口告警。数据中心分列个股新闻库存和关注快讯；全市场记录区分已经核对、待续跑和失败，上游有限页之外的旧新闻无法保证补齐。个股新闻月历按发布时间显示库内原文篇数和关联标的数；周末与节假日同样显示，未收录只表示本库没有记录。
- **按需采集不代替全市场进度**：详情页查过的股票仍参加全市场采集；仅同班次全市场已完成的股票在续跑时跳过。
- **精析只对用户关注过的股票发生**：全市场手动补采仅关键词打标；只有用户进入详情页或 AI 查询过的股票，其未精析新闻才会被 LLM 精析（非关注股票的新闻无 LLM 深度分析，仅关键词标签）。
- **关键词打标精度有限**：命中"增长/涨停"等词即判 positive/negative，可能有误判；LLM 精析可覆盖重点新闻的最终情感。

### 2.6 盘中关注快讯

- 独立任务 `watch_fast_news` 在交易日北京时间 09:00–16:00 每两分钟执行，覆盖盘前、午休及盘后。每轮分别记录已确认的持仓与自选范围。只处理已确认范围内的快讯。范围或接口覆盖不完整时保留缺口及前一次完整游标。补扫完成时在同一事务更新实际快讯和已核对的流头。[114](<../planned (待实现)/114-免费实时数据接入与时效校验SPEC.md>)
- 来源是东方财富网页快讯 `getFastNewsZhibo`。只接受 `stockList` 中明确指向关注证券的代码标签，不按标题猜测关联；只有板块标签或无关注证券标签的快讯不收录。
- 通过 `sortEnd` 翻页，每页最多 100 条、每轮最多 12 页。首次回扫至 09:00，后续回扫至上次已读 ID。快讯和进度同时提交 MySQL `trade_fast_news_progress`；触及页数上限、未到边界或请求失败时，保留未扫描的游标、发布时间上限、终止 ID 和盘中关注范围。无法确认当日关注范围时不录入未知标的。
- 工作日 15:05 至 16:55 每五分钟尝试补一段当天记录的缺口；无缺口不请求上游。收盘轮未执行时，从当日最后已读 ID 补到 16:00，沿用最近一次盘中确认的关注范围。无当日关注范围记录时不执行全量扫描；上游无法覆盖的区间仍保留未完成状态，不视为补齐。补扫不扩展至其他股票、不触发全市场采集或精析。
- `trade_fast_news` 以东方财富新闻 ID 为主键。一条快讯只存一行，并保留首次命中的全部关注代码；重放相同 ID 不增加记录。快讯与个股新闻独立存储，不触发原有标题过滤、个股精析或全市场采集。
- 东方财富出现缺口时接力采集财联社公开电报。财联社独立保留条目 ID、发布时间、原文、实际采集时间、来源覆盖和游标。返回的有效列表无法覆盖目标窗口时，记录部分覆盖。已覆盖而无新记录的窗口显示当轮无新增。个股入口只展示带核验证券标签的记录。
- `GET /api/local/market/news/fast?code=600519.SH` 按发布时间倒序返回该标的最近 10 条已收录快讯以及各源覆盖情况。行情页用 `scope=market` 读取已收录市场快讯。详情页可单独刷新；若快讯和当前可见的个股新闻有同一个东方财富原文 ID，页面只展示一次。

## 3. 验收标准

- [x] 详情页进入：先展示 MySQL 缓存（毫秒级），并行触发采集不阻塞页面。
- [x] 同一 `source_url` 只保留一条原文；同一股票重复采集不增加记录，多只股票命中时各自可见且返回同一新闻 ID。
- [x] 东财名称接口（suggest）在 QMT/数据源离线时仍能返回股票名称，采集不中断。
- [x] 全市场新闻显示「仅手动触发」、拒绝非手动调用，缺口告警不按日检查全市场新闻。
- [x] 数据中心能发起、停止并续跑原全市场任务；核对数、待查数、新增数和失败原因可见。
- [x] 真实沪深北样本经原来源入库、重复运行无重复，快讯按已有扫描范围展示已记录缺口；不从无记录的日期推断收齐。
- [x] LLM 精析按需触发（详情页 `/news/fetch` 与 AI `get_stock_news`），只精析被关注股票的未精析新闻（`analyzed_at IS NULL`），结果含 `analyzed_at` 非空，且异步不阻塞。
- [x] 迁移脚本 `demo/migrate_news_to_mysql.py` 幂等可重跑（SQLite `news` → MySQL，按 `source_url` 去重）。
- [x] 文档 / 示例已同步（本 spec、spec/README.md、CLAUDE.md 进度表）。
- [x] 盘中快讯只入库明确命中关注代码的记录；一条快讯命中多个关注代码时，按每个标的均可查询，按 ID 重放不新增记录。
- [x] 盘后从已记录的缺口续扫，成功清除缺口后不再请求上游；写库失败不推进覆盖位置。
- [x] 手动按区间采集文章只写入区间内原文，范围参数不完整会被拒绝。历史快讯按目标日断点补采，未核实范围保持待补，实际取得时间可查。
- [x] 非关注股可用页面及 Agent 共用的服务按需查询；采集状态不受精析影响，空库等待采集结束，原标题过滤和全市场任务保持原样。

## 4. 实现锚点

- 存储读写：`client/services/news_storage.py` — `fetch_and_store_stock_news`（含 `stock_name` 参数）/ `query_stock_news` / `get_all_stock_codes` / `_keyword_analyze`
- 按需刷新：`client/services/news_refresh.py`、`client/tools/market_tools.py` → `get_stock_news`、`client/ui/src/stores/market.ts` → `fetchNews`
- 全市场手动补采：`client/services/news_collector.py` 的 `_collect_round`；`news_service.py` 统一控制每页请求，`news_storage.py` 逐股提交断点。
- 范围入口：`client/ui/src/components/data-center/NewsBackfillForm.vue`、`client/app/data_center_api.py`、`client/services/task_registry.py` 的 `_fn_news`。历史快讯复用 `client/services/fast_news.py` 的补扫和原子提交，日期区间断点见 `trade_stock_news_range_progress`。
- 按需精析：`client/services/news_analyzer.py` — `trigger_analyze_stock`（异步+防重入）/ `analyze_pending_for_stock` / `_update_news` / `_analyze_one`
- 采集数据源：`client/services/news_service.py` — `fetch_stock_news`（东财搜索 + 标题过滤）；名称获取用东财 suggest（`_fetch_stock_name` / `resolve_stock_code`）
- API：`client/app/market_api.py` — `get_news` / `fetch_news`
- 建表：`Mysql/QTrader.sql` → `trade_stock_news` / `trade_stock_news_link`
- 盘中快讯：`client/services/fast_news.py`、`client/services/task_scheduler.py` → `watch_fast_news`、`Mysql/QTrader.sql` → `trade_fast_news`、`client/app/market_api.py` → `get_fast_news`、`client/ui/src/components/common/NewsList.vue`、`tests/test_fast_news.py`
- 迁移脚本：`demo/migrate_news_to_mysql.py`

## 5. 兼容性影响

- **前端**：`/news` 原有展示与字段保持兼容（`publish_time`/`fetched_at`/`url`/`sentiment` 等），sentiment 由 API 层映射回 `bullish/bearish/neutral`；新增独立快讯区读取 `/news/fast`。
- **弃用**：SQLite `news` / `tracked_stocks` 表已从 `local_db.py` 建表语句中移除并删除（历史数据已迁 MySQL，备份 `local.db.news_bak`），杜绝误识别；`news_collector` 旧的 30 分钟 tracked_stocks 采集逻辑已删除。
- **server.py**：`start_news_collector()` / `start_news_analyzer()` 启动函数签名不变，仅内部实现更换。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-03 | 初稿 — MySQL 双通道采集（详情页按需 + 每日 15:30 全市场）+ 关键词打标 + LLM 分层精析 + 名称独立于数据源 | 替代旧 `09-个股新闻模块SPEC.md`（SQLite 方案） |
| 2026-08-03 | 名称获取由腾讯接口改为**东财 `ulist.np/get` 批量接口**（`fields=f12,f14`，与 market_service 同源），全市场定时采集前批量预取名称映射，请求量由 ~10400 降至 ~5201 | — |
| 2026-08-03 | 精析改为**按需触发**：停用定时扫持仓/重要新闻的守护线程；详情页 `/news/fetch` 与 AI `get_stock_news` 触发该股未精析新闻精析，异步执行，前端轮询 `analyzed_at` 刷新 | — |
| 2026-08-03 | 修复 AI 查询传股票名称导致名称误入库：新增 `resolve_stock_code`（标准代码直接返回、中文名称用东财 suggest 转代码），采集/查询入口统一规范化 | — |
| 2026-08-03 | 调试定时采集：名称源改为 **suggest**（push2 `ulist.np/get` 批量有反爬不稳定，RemoteDisconnected）；批量预取落地为 suggest 并发（`get_stock_names_batch`）；兼容科创板('科创板')/北交所('北A')类型名 | — |
| 2026-08-03 | 名称源最终定为 **akshare 全市场映射**（`get_stock_name_map`，一次拉全 5500 只 + 本地缓存24h，彻底避开东财逐只限流）；采集降为 4 线程+0.8s 防限流，失败率过高自动暂停 | — |
| 2026-08-03 | 表加 `stock_name` 列（代码/名称分离）；采集写入、查询返回；回填存量 + 清理中文 stock_code 脏数据 | — |
| 2026-08-03 | 清空重建 `trade_stock_news`（含 stock_name）；新建 **`trade_stock` 股票字典表**（代码→名称索引），名称源改为读字典表（akshare 初始化一次入库） | — |
| 2026-08-03 | 采集写入 `content`（新闻全文）与 `sector_code`（行业）；`trade_stock` 加 `industry` 列并初始化全市场行业（东财 ulist f100 批量） | — |
| 2026-08-03 | 采集改**单线程串行**（去除线程池，彻底避免并发突发限流），限速 0.2s/只；定时改为每日 **12:10 / 15:10** 双时间点；清空新闻表 | — |
| 2026-08-11 | **增量采集优化**：`fetch_and_store_stock_news` 采集前查该股已入库最新发布时间，只入库更新的新闻；某一页全部为旧新闻即停止翻页（无新增股票从拉 2 页降到 1 页、几乎不 INSERT，消除重复拉取与唯一键冲突异常风暴） | 后端 713 全绿 |
| 2026-11-12 | 修复个股新闻搜索页码被忽略的问题；按网页资讯子参数分页并明确按发布时间倒序，标题过滤不变 | `test_news_service.py` |
| 2026-11-12 | 新增盘中持仓与自选股快讯，按东方财富证券代码标签匹配、新闻 ID 去重，新增个股详情快讯区 | §2.6 / `test_fast_news.py` |
| 2026-11-12 | 盘中快讯持久化漏扫位置，盘后仅续补缺口；页面和 Agent 共享任意单股的按需刷新状态 | §2.4、§2.6 / `test_news_refresh.py` |
| 2026-11-12 | 取消全市场新闻 12:10 自动采集；保留 15:10 自动与手动补采，任务列表和缺口告警共用盘后时刻 | spec 17 / 20 / 46 |
| 2026-11-12 | 全市场新闻改为按请求限速、前台优先、逐股持久化断点；同班次补采仅请求未完成股票 | 15:10 调度及个股过滤不变 |
| 2026-11-12 | 关闭全市场新闻的 15:10 自动调度及每日缺口告警；保留手动补采、个股按需查询和关注快讯 | spec 17 / 20 / 46 / 47 |
| 2026-11-15 | 复用新闻任务迁入数据中心；批量只查沪深北 A 股并允许迟收新闻以原文链接增量补录。生产以原来源补入 78 篇个股资讯、6 条按当日已记录关注范围回查的快讯，验证单股、停止后续跑、原文与快讯 ID 去重。全市场验证停在同批次 9/5583，待续跑 5574 只。 | spec 17 / 47 |
| 2026-11-15 | 续跑 11 月 13 日批次，任务 585 按原限速核对余下 5,574 只，新增去重原文 34,972 篇，无失败或超时。生产库复核批次断点共 5,583 条。数据中心增加按自然日统计的个股新闻月历。 | spec 47 |
