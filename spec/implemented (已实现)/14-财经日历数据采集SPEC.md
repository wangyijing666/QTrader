# 财经日历数据采集 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-11-15
- **负责人**：QTrader

> 参考实现：`本地参考资料（路径略）`（AkShare 百度财经日历 → MySQL）
>
> 本 spec 是 [05-行情数据与交易计划SPEC.md](<../archived (已归档)/deprecated (废弃)/05-行情数据与交易计划SPEC.md>) §18「财经日历与催化剂事件」的落地细化：聚焦**基础日历采集**（数据来源 / 解析 / 幂等入库 / 定时 / AI 工具），AI 催化剂分析（§18.3）作为后续阶段。

---

## 1. 背景 / 目标

AI 助手目前不知道未来有哪些重要经济事件（FOMC 利率决议、CPI/PPI 公布、PMI、非农就业、两会日期等），无法回答"未来一周有什么大事""本月有哪些关键数据公布"。需要把全球财经日历事件采集入库，供 AI 市场判断与行情分析使用。

现行采集链路：

```
百度财经日历 → 公开页面同源区间接口 financecalendar（按日分页）
  → 过滤国家（中国/美国/欧元区/日本/英国/韩国）
  → 事件类型分类（利率/通胀/就业/PMI/GDP/贸易/货币/房产/零售/工业）
  → 幂等写入 MySQL trade_calendar_event（ON DUPLICATE KEY UPDATE）
```

本 spec 将参考代码的采集逻辑**项目化**：统一走 MySQL（表已预建）、接入定时守护线程（每日更新未来 30 天窗口）、注册 AI 工具 `get_calendar_events`（05 §18.4 已设计），并保留 AI 催化剂分析的扩展空间。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据来源

| 数据 | 接口 | 说明 |
|------|------|------|
| 财经日历事件 | [百度财经日历](https://finance.baidu.com/calendar)区间接口 | 六个国家与地区的经济事件，包含后续发布计划与来源已提供的公布值 |
| AI 催化剂事件 | LLM 联网分析（`CatalystAnalyzer`，05 §18.3） | **Phase 2 待实现**，本 spec 不含 |

直接读取来源字段 `pubVal`（公布值）、`indicateVal`（预期值）和 `formerVal`（前值），保留数值与来源单位；`0` 为有效数值，空白与「未公布」按 NULL 保存。原 AkShare 版本将 `pubVal` 命名为「公布」，旧采集器只识别「实际」和「内容」，导致已有事件的公布值未入库。

### 2.2 采集范围与过滤

- **时间窗口**：北京时间 `今天 - 7天 ～ 今天 + 30天`（含当天，共 38 个自然日）。每页最多读取每个日期 100 条，核对日期和各日总条数。
  - 回溯 7 天：补历史事件的实际值（已发布事件 `actual_value` 更新）。
  - 前瞻 30 天：覆盖未来新事件。
- **国家过滤**：仅保留 `{中国, 美国, 欧元区, 日本, 英国, 韩国}`（`COUNTRIES` 常量）。
- **重要性**：`importance` 取接口原值，默认 `1`（表 TINYINT，1=低 2=中 3=高，AkShare 重要性为 1~3 星）；核心宏观事件（标题含 FOMC/利率决议/议息/非农/CPI/PPI/GDP/LPR/基准利率/降息/加息/央行等 `HIGH_IMPORTANCE_KEYWORDS`）提升到 `3`（2026-08 实测百度源重要性多为 1~2 无 3，导致 AI 用 high 过滤时必空，故对市场级重磅事件人工提级）。
- **低价值杂项过滤**：标题命中 `NOISE_KEYWORDS`（持仓/仓单/COMEX/SPDR/iShares/抵押贷款/引伸需求/燃料乙醇/取暖油/蒸馏油/成品油/设备利用率/投产量/产量变动/库存等）的事件直接丢弃——2026-08 实测百度源大量返回贵金属持仓/期货库存/仓单等每日重复项（占单日 70%+），淹没真实宏观事件，AI 查"未来大事"只见杂项。

### 2.3 事件类型分类

按事件名称关键词归入 `category`（`classify_event`），关键词映射：

| category | 关键词 |
|----------|--------|
| `interest_rate` | 利率 / FOMC / 加息 / 降息 / LPR / 基准利率 / 联邦基金 |
| `inflation` | CPI / PPI / 通胀 / 物价 |
| `employment` | 就业 / 非农 / 失业率 / ADP |
| `pmi` | PMI / 采购经理 |
| `gdp` | GDP / 国内生产总值 |
| `trade` | 贸易 / 进出口 / 出口 / 进口 |
| `monetary` | M2 / 货币供应 / 社融 / 信贷 |
| `housing` | 房价 / 房屋 |
| `retail` | 零售 / 消费 |
| `industry` | 工业 / 产出 / 产值 |
| `other` | 兜底（未命中关键词） |

> **兼容说明**：表字段 `category VARCHAR(30)` 宽松，直接存上述 11 类；05 §18.2 表注释枚举（rate/inflation/employment/gdp/pmi/trade/policy/other）为历史参考，以本 spec 分类为准（`interest_rate` 兼容 `rate`，AI 查询统一用 LIKE 匹配）。

### 2.4 数据模型（MySQL `trade_calendar_event`）

建表已预建（`Mysql/QTrader.sql`），本次仅删除无填充流程的预留列（见 §2.7）。参考代码字段映射：

| 参考代码列 | 表字段 | 说明 |
|-----------|--------|------|
| 日期 | `event_date` | DATE，唯一键组成 |
| 时间 | `event_time` | VARCHAR(10)，HH:MM 或空 |
| 事件 | `title` | VARCHAR(200)，唯一键组成 |
| 国家 | `country` | VARCHAR(10)，中国、美国、欧元区、日本、英国、韩国 |
| 分类 | `category` | 见 §2.3 |
| 重要性 | `importance` | TINYINT，1~3 |
| 预期 | `forecast_value` | VARCHAR(50)，保留原值与单位；未公布或缺失为 NULL |
| 实际 | `actual_value` | VARCHAR(50)，同上 |
| 前值 | `previous_value` | VARCHAR(50)，同上 |
| - | `source` | 自动采集为 `baidu_economic`；直接引用发布机构的人工补录独立标来源 |

**唯一键**：`UNIQUE KEY idx_calendar_date_title (event_date, title)` —— 同一事件重复采集不产生重复行。

### 2.5 写入（幂等）

```sql
INSERT INTO trade_calendar_event
(event_date, event_time, title, country, category,
 importance, forecast_value, actual_value, previous_value, source)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
event_time     = COALESCE(VALUES(event_time), event_time),
actual_value   = COALESCE(VALUES(actual_value), actual_value),
forecast_value = COALESCE(VALUES(forecast_value), forecast_value),
previous_value = COALESCE(VALUES(previous_value), previous_value),
importance     = VALUES(importance)
```

- **更新语义**：同日的时间和数值有新值则更新，空值保留已入库内容；重要性总是覆盖。未返回的旧事件不自动删除。
- 通过 `client/services/db_pool.py` 单连接批量 `cursor.executemany` + 一次 `commit`。

### 2.6 定时采集与 API

**统一任务调度**：
- 交易日 **09:00** 采集一次。定时任务与「数据中心 → 财经日历」手动采集执行同一个 `calendar` 任务，复用防重入与历史记录。
- 手动采集运行同一个 38 天窗口；历史补采按日期分批执行。`POST /api/local/market/calendar/collect` 保留为兼容接口。
- 运行记录区分已核对日期、无事件日期、未核对日期、处理事件和含公布值事件。翻页或请求失败时只入库已核对的完整日期，保留失败原因；来源明确返回无事件可记成功。

**查询 / AI 工具**：

```
GET /api/local/market/calendar?days_ahead=30&country=&importance=   # 未来 N 天事件
POST /api/local/market/calendar/collect                             # 手动触发采集（后台线程）
```

- **查询**：从今天到截止日（含两端），按 `importance DESC, event_date` 排序；支持 `country` / `importance` / `category` 过滤。表由数据库初始化或采集写入路径创建，查询只执行 SELECT。
- **AI 工具** `get_calendar_events`（注册于 `client/tools/market_tools.py`，05 §18.4 已设计）：
  - `days_ahead`：截止日距今天的天数，范围 0~120，默认 30；0 只查今天。
  - `importance`：按重要性过滤 high/medium/low
  - 适合回答"未来一周有什么重要事件""本月有哪些关键经济数据公布"。

### 2.7 已知边界 / 增强项（Phase 2）

- **数据定位**：以事件提醒及来源已给出的数值为主。未来日期可能尚未排期；已发布事件可能缺数值，界面如实显示 `--`。一次采集成功只表示取数窗口通过核验。
- **AI 问答可用性（2026-08-06）**：修复前 AI 对话调 `get_calendar_events` 查"未来大事"返回空——库里 70% 为持仓/库存杂项、`importance=3` 为 0（AI 按 high 过滤必空）。修复后（杂项过滤 + 核心事件提级）未来 30 天真实事件约 700 条、`importance=3` 约 140 条，AI 可正常回答。
- **无效字段清理**：`impact`/`ai_prompt`/`source_url`/`status` 四列因无实际填充流程已删除（2026-08-05/06 ALTER TABLE + QTrader.sql/storage 建表同步，避免无效空字段）：
  - `impact`/`ai_prompt`：唯一填充者 AI 催化剂分析器未实现；
  - `source_url`：数据源无原文链接；
  - `status`：百度源不返回历史实际值，released 状态机无法驱动。
- **AI 催化剂**：05 §18.3 `CatalystAnalyzer`（LLM 联网分析未来 6 个月政策会议/解禁高峰等）未实现，作为独立后续阶段，分析结果（含市场影响）落地时独立存储，不再依赖 `trade_calendar_event` 字段。
- **前端展示**：行情页财经日历保留未来 7 天的事件查询、筛选及详情。「去采集」和数据缺口提醒均进入数据中心的财经日历分类。
- **类别枚举扩展**：表注释历史枚举与本 spec 11 类不一致，AI 查询用 LIKE 匹配避免耦合。

## 3. 验收标准

- [x] 采集：百度区间分页拉取前 7 天、当天和未来 30 天，保留六个指定国家与地区，分类后写入 MySQL。
- [x] 幂等：同 `(event_date, title)` 重复采集不产生重复行，非空时间及数值可更新。
- [x] 定时：交易日 09:00；手动采集在数据中心，两者共享执行记录和防重入。
- [x] 查询 API：`GET /calendar` 按天数/国家/重要性/分类过滤，按重要性+日期排序。
- [x] AI 工具：`get_calendar_events` 注册并可回答"未来一周重要事件"。
- [x] 无效字段清理：`impact`/`ai_prompt`/`source_url`/`status` 四列因无填充流程已删除（ALTER + QTrader.sql/storage 同步）。
- [x] 测试：真实字段格式、分页失败与无事件区分、存储幂等和过滤、前端采集与历史展示。
- [x] 文档：spec/README.md 索引与数据中心契约同步。

## 4. 实现锚点

- **参考代码**：`本地参考资料（路径略）` — `COUNTRIES` / `EVENT_TYPE_MAP` / `classify_event` / `_to_str` / `fetch_and_save`
- **采集器**：`client/services/calendar_collector.py` — `CalendarCollector.collect_range` / `collect_all`；`task_scheduler.py` 注册定时任务，`task_registry.py` 执行并记录历史。
- **存储**：`client/services/calendar_storage.py` — `save_calendar_events` / `query_calendar_events` / `_ensure_table`
- **API**：`client/app/market_api.py` — `calendar_events`（GET /calendar）/ `calendar_collect`（POST /calendar/collect）
- **AI 工具**：`client/tools/market_tools.py` — `get_calendar_events`（TOOLS 注册）
- **建表**：`Mysql/QTrader.sql` → `trade_calendar_event`（已存在，storage 惰性 ensure）
- **前端**：`client/ui/src/pages/market/CalendarSection.vue`（查阅事件）、`client/ui/src/components/data-center/DatasetDetailPanel.vue`（采集和历史）
- **测试**：`tests/test_calendar_storage.py` / `tests/test_calendar_collector.py` / `client/ui/src/pages/__tests__/DataCenterCatalog.test.ts`

## 5. 兼容性影响

- **表结构**：`trade_calendar_event` 已预建，storage 加惰性 `_ensure_table`（进程内一次）；删除无填充流程的预留列 `impact`/`ai_prompt`/`source_url`/`status`（ALTER TABLE，2026-08-05/06）。
- **category 枚举**：采用本 spec 11 类（较表注释枚举更细），`VARCHAR(30)` 宽松容纳；AI 查询 LIKE 匹配，不依赖枚举值。
- **已有消费者**：行情、AI 及旧采集路由仍可访问原接口。
- **生产回补（2026-11-15）**：实测百度完整核对 2026-07-29 至 12-15 共 140 天；新增 23 条事件并补回 2,503 条公布值。按[美国劳工统计局 10 月 PPI 公报](https://www.bls.gov/news.release/archives/ppi_11132026.htm)补录 11-13 的 PPI 月率 0.3、年率 6.5；单位为百分比。按[美国劳工统计局 12 月发布计划](https://www.bls.gov/schedule/2026/12_sched.htm)新增北京时间 12-15 21:30 的「美国11月PPI发布」提醒，来源 `bls_official`，数值留空。复核后共 3,516 条事件、2,505 条有公布值。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|------|---------|------|
| 2026-08-05 | 初版：基于参考代码（AkShare 百度财经日历）生成采集落地 spec，衔接 05 §18 总体规划（基础采集 + 定时 + AI 工具；AI 催化剂为 Phase 2） | 05 spec §18 / CASE 参考代码 |
| 2026-08-05 | 实现落地：`calendar_storage`（幂等写入/查询过滤/惰性建表）+ `calendar_collector`（AkShare 逐日采集 前7~后30天 + 每日09:00定时守护线程）；`get_calendar_events` AI 工具注册；`/calendar`（查询）/`/calendar/collect`（采集）路由；行情页财经日历卡片（全部/重要 tab + 前30条 + 空数据采集）；实测采集入库约 1489 条；后端 11 项新增测试全绿 | 05 spec §18 |
| 2026-08-05 | 增强：删除无效预留字段 `impact`/`ai_prompt`/`source_url`（ALTER + QTrader.sql + storage 建表同步，AI 催化剂结果落地时独立存储）；国家过滤增加韩国；前端卡片去掉截断 + 点击展开详情显示预期/前值/实际 | 05 spec §18 |
| 2026-08-06 | 删除 `status` 列：百度源不返回历史实际值，released 状态机无法驱动（ALTER + QTrader.sql/storage 建表同步 + 移除 update_released_status）；至此预留字段全部清理 | 05 spec §18 |
| 2026-08-06 | 数据定位决策：保留为"事件提醒"（事件清单供 AI 问答/行情页，数值字段缺失为百度源特性：预期 6.8%/实际 0%/前值 52.3%，前端如实显示 --，不做数值对比分析承诺） | - |
| 2026-08-06 | AI 对话"日历空"根因修复：①列名映射兼容 `内容`/`预测`（原只匹配 `实际`/`预期`，致实际值/预期值存不进库——此前误判为"百度源特性"）；②低价值杂项过滤（`NOISE_KEYWORDS` 持仓/库存/仓单/抵押贷款等，百度源杂项占 70% 淹没真实事件）+ 核心事件重要性提升（`HIGH_IMPORTANCE_KEYWORDS` → 3，原 importance=3 为 0 致 AI 用 high 过滤必空）；③清理历史杂项 754 条；④`query_calendar_events` event_date 转 str（MySQL date 对象致 AI 对话 json.dumps "date 类型序列化失败"，chat_api 另加 default=str 防御） | 本 spec §2.1/§2.2/§2.7 |
| 2026-11-15 | 修复公布值丢失；改为百度区间分页并校验日期完整性；回补生产库，手动采集入口迁至数据中心 | 本 spec §2、§5；47-SPEC |
