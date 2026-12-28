# 个股详情页 SPEC

- **状态**：implemented（2026-10-21 复核；研报关键词搜索与「对话内跳个股详情」列为遗留增强，见 §9）
- **领域**：ui
- **更新于**：2026-11-25

> **重要更新（2026）**：miniQMT xtdata 直连已被券商下线，行情/K线/分时/财务一律走
> **QMT 共享内存通道**，见 [105 QMT 只读数据源](105-QMT共享内存数据源SPEC.md)。正文中 xtdata 相关实现描述保留作历史背景。

> 从持仓页点击股票进入，展示个股实时行情、持仓信息、走势图和扩展模块。对标东方财富/同花顺个股页结构，逐步实现全功能。

---

## 1. 背景 / 目标

持仓页表格中每只股票增加点击跳转功能，进入个股详情页。详情页聚合实时行情、持仓盈亏、走势图（多周期切换）和新闻/研报/机构评级等扩展模块，作为个股研究的统一入口。

### 1.1 页面定位

- 独立 SPA 页面（`#page-stock`），与持仓/行情/设置等同级，参与统一的 `.page.active` 切换机制
- 不加入左侧菜单栏（仅通过持仓页点击进入）
- 进入时保留持仓页搜索过滤状态，返回时恢复
- 点击侧边栏"持仓"可直接返回持仓列表页，无需点击页面内的"返回持仓"按钮

---

## 2. 交互流程

```
持仓页表格 → 点击股票行 → 个股详情页（`#page-stock` 激活，标题变为"个股详情"，侧边栏"持仓"保持高亮）
         → 点击"返回持仓"按钮或侧边栏"持仓"菜单项 → 回到持仓页（保留搜索过滤状态）

**新增入口（2026-07-22）：**
```
行情页 → 搜索股票代码 → 点击行情卡片或批量结果行 → 个股详情页
顶栏搜索框 → 输入股票代码 → 回车 → 个股详情页
AI 对话 → LLM 返回股票信息 → 点击链接 → 个股详情页（待实现）
```
```

---

## 3. 数据来源

| 数据 | API | 前端组件 | 状态 | 说明 |
|------|-----|---------|------|------|
| 实时行情 | `GET /api/local/market/quote?code=xxx` | StockDetailPage | ✅ 已实现 | `get_realtime_quote()` 返回 20+ 字段 |
| 分时数据 | `GET /api/local/market/intraday?code=xxx` | IntradayChart.vue | ✅ 已实现 | 今日 1m K 线 |
| 日 K 线 | `GET /api/local/market/kline?code=xxx&count=240` | KlineChart.vue | ✅ 已实现 | 前复权，默认 240 根 |
| 5 日分时 | `GET /api/local/market/intraday/5day?code=xxx` | FiveDayChart.vue | ✅ 已实现 | 近 5 交易日 1m K 线叠加 |
| 周/月/季/年 K 线 | `GET /api/local/market/kline?code=xxx&period=1w/1M/1Q/1Y` | KlineChart.vue | ✅ 已实现 | 复用 get_kline，period 参数切换 |
| 持仓信息 | 前端 Pinia store 按 code 匹配 | StockDetailPage | ✅ 已实现 | 成本价水平线 + 持仓卡片 |
| 交易所标签 | 前端从 code 后缀判断 `.SH`/`.SZ` | StockDetailPage | ✅ 已实现 | 沪A/深A/创业板/科创板 |
| 新闻列表 | `GET /api/local/market/news?code=xxx` | NewsList.vue | ✅ 已实现 | MySQL `trade_stock_news` 双通道采集 |
| 研报列表 | `GET /api/local/market/reports?code=xxx` | ReportList.vue | ✅ 已实现 | MySQL `trade_report_consensus` + 评级分布柱状图 |
| 财务数据 | `GET /api/local/market/financial?code=xxx` | FinancialChart.vue | ✅ 已实现 | MySQL `trade_stock_financial` 双源采集 |
| AI 信号评审 | `POST /api/agent/chat-stream` (review_signal) | — | ✅ 已实现 | talib 因子快照 + LLM 评审 |

---

## 4. 页面布局（Vue 3 组件结构）

> ⚠️ 以下布局已从 `layout.html` DOM ID 迁移为 Vue 3 组件结构（2026-08 前端重构）。

```
StockDetailPage.vue (路由: /stock/:code)
├── 返回按钮 (router.back)
│
├── 股票头部卡片
│   ├── 行1: 名称 + 代码 + 交易所标签（沪A/深A/创业板/科创板）
│   ├── 行2: 最新价（大字号 32px）+ 涨跌幅（盈亏色）+ 涨跌额（盈亏色）
│   └── 行3: 9 格详情网格
│       ├── 今开 / 最高 / 最低 / 昨收 / 成交量 / 成交额
│       ├── 换手率 / 总市值 / 流通市值
│       └── [更多] 按钮 → 弹出盘口面板（五档买卖价量）
│
├── 持仓卡片 (仅当持有该股时显示)
│   ├── 持仓数量 / 可用数量 / 持仓均价 / 盈亏
│   └── [卖出] 按钮
│
├── 自选按钮 (星星图标，加入/移除自选)
│
├── 走势分析卡片
│   ├── 标题 + 更新时间戳
│   ├── 选项卡: 分时 / 5日 / 日K / 周K / 月K / 季K / 年K
│   └── 走势图容器
│       ├── 分时 → IntradayChart.vue          ✅ 已实现
│       ├── 5日  → FiveDayChart.vue            ✅ 已实现
│       ├── 日K  → KlineChart.vue              ✅ 已实现
│       ├── 周K  → KlineChart.vue (period=1w)  ✅ 已实现
│       ├── 月K  → KlineChart.vue (period=1M)  ✅ 已实现
│       ├── 季K  → KlineChart.vue (period=1Q)  ✅ 已实现
│       └── 年K  → KlineChart.vue (period=1Y)  ✅ 已实现
│
├── 新闻 + 研报 + 财务 Tab 卡片
│   ├── Tab: 新闻(N)
│   │   └── NewsList.vue (MySQL trade_stock_news)
│   ├── Tab: 研报(N)
│   │   └── ReportList.vue (MySQL trade_report_consensus)
│   │       ├── 评级分布柱状图（买入/增持/中性/减持/卖出）
│   │       ├── 一致预期卡片（当年/次年 EPS + 净利润）
│   │       └── 评级列表（机构 + 评级标签 + 摘要 + 日期）
│   └── Tab: 财务
│       └── FinancialChart.vue (MySQL trade_stock_financial)
│           ├── 核心指标 12 格
│           ├── ECharts 营收/净利润双轴趋势图
│           └── 明细表（正红负绿）
│
└── 更新时间戳
```

---

## 5. 走势图分节 SPEC

### 5.1 分时图 — 已实现

组件：`IntradayChart.vue`。详见第 7 节"已实现细节 - 分时图"。

分时图在换股或数据清空后清除旧曲线和提示。同日暂不可用时保留最后有效曲线，提示已知日期、末根分钟和失败原因。明确换日缺数或确认停牌时撤下旧图，恢复后清除提示。五日分时、报价和各周期 K 线核对标的和请求代次，K 线同时核对周期。财务或研报首次读取失败会提示，不误触发空数据补采。缺有效昨收时保留真实价格，明确提示缺口，不计算相对涨跌或显示虚假的零涨幅。接口可返回昨收日期 `pre_close_date` 与缺失原因 `pre_close_reason`。按实际报价保留两至三位小数，避免将千分位变动抹平。五日图展示已提供的来源与末根分钟原始时间，即使没有单独的历史标记。参考价只标作末日昨收，缺失时用真实价格缩放并标明缺口。五日图指标仅使用连续有效分钟，缺口后重新起算，不绘制补价；数据清空时清除上一个图形。

#### 分时 ML 拐点

个股详情的默认分时信号使用此模型。原持仓做 T 自动提醒按 [63 的归档决定](<../archived (已归档)/deferred (推迟)/63-持仓分时做T战术层SPEC.md>) 退出调度。

- 「ML 拐点」默认开启。图表按请求标的、实际交易日和末根分钟调用 `GET /api/local/market/intraday-ml/markers?code=600519.SH&date=YYYY-MM-DD&until=HHMM`。`through` 为最后完成的实况分钟，`markers` 提供时间、方向和模型分数。图内沿用 B/S 标记，图表上方同时提供文字状态和候选明细。
- 同一接口的 `probability` 包含买入阈值、卖出阈值和逐分钟双向概率，数值范围为 0 到 1。开启「ML 拐点」并取得数据后，在成交量与可选 MACDFS 下方追加 0%–100% 的概率副图，显示两条曲线和两条阈值虚线，与价格图联动时间轴、十字光标和缩放。无过线候选时仍显示已计算的概率，缺失分钟保留空位。关闭开关时移除副图和 B/S 标记。
- `intraday_ml.project_dir` 指向「分时ML训练」，缺省为 QTrader 的同级目录。使用其中的 `src`、`models` 两个 LightGBM 模型及其元数据与配置快照、训练股票池 `data_cache/universe.parquet` 和 `config.yaml` 的信号筛选参数。模型与特征名称及顺序须匹配。
- 输入使用 QMT 未复权的个股分钟、上一交易日分钟、日线和同交易日上证指数分钟。前一交易日按已核验交易日历取值，并用训练股票池前一交易日的 QMT 实际成交额计算横截面分位。成交量换算为股，目标日只使用已完成分钟。推理复用训练项目特征、模型阈值、方向过滤、同类去重与每方向候选上限。盘中候选集合会随新分钟重算。
- 沪深 A 股具备所需行情时可以推理。训练池内沿用训练池横截面排名，池外股将自身真实的上一交易日成交额纳入训练池参照截面，按训练口径计算成交额分位。响应中的 `in_training_pool` 区分训练池内外，界面标示池外推理。
- 未达到阈值时返回空标记及实测概率。模型、行情或必要特征缺失时显示相应状态。换股、换日、切换图表和关闭开关后，旧请求结果不进入现图。同股同日的 ML 请求期间保留已取得的概率，失败时标注实际截止分钟及错误。该入口只读，概率来自模型输出。
- 同股同日的行情推送原位合并序列并保留缩放状态，曲线不重播绘制动画。跨证券或交易日切换时加载新快照，副图开关调整实际受影响的坐标轴。

### 5.2 5 日分时图 — 已实现

**数据来源：**
- 后端 `get_5day_intraday(code)`，获取近 5 个交易日 1m K 线
- 内部调用 `xtdata.get_market_data(period="1m", count=1500)` 获取足够数据
- 按日期分组，过滤至少 30 根 K 线的有效交易日，取最近 5 个
- 每天对齐到标准 240 分钟网格（09:31~11:30, 13:01~15:00），缺失填 null
- 数据源：`/api/local/market/intraday/5day?code=xxx`

**返回格式：**
```json
{
  "code": "600519.SH",
  "pre_close": 1200.00,
  "days": [
    {
      "date": "0713",
      "weekday": "周一",
      "prices": [1197.12, null, ...],     // 240 长度，对齐到时间网格
      "avg_prices": [1198.0, null, ...],
      "volumes": [1234, null, ...]
    },
    { "date": "0714", "weekday": "周二", ... },
    ...共 5 天
  ]
}
```

**前端渲染（FiveDayChart.vue）：**
- 5 天分时数据**首尾拼接**成一条连续曲线，不叠加
- x 轴：连续 5 个交易日，每天日期在开盘处标注，日内每 60 分钟标时间
- y 轴：分时价格，以昨收为中轴对称缩放
- 两条曲线：**价格线（蓝色实线）** + **均价线（橙色虚线）**，每天累计均价独立计算
- 图例：「价格」「均价」可切换显示
- 日期间隔：灰色竖虚线分隔
- dataZoom：滚轮缩放 + 底部滑块（滑块与图表区域有间距避免重叠）
- 昨收标记线（灰色虚线）
- tooltip：十字光标联动，显示日期+时间+价格+均价

### 5.3 日 K 线 — 已实现

见第 7 节"已实现细节 - K 线图"。

### 5.4 周/月/季/年 K 线 — 已实现

**数据来源：**
- 复用后端 `get_kline(code, period=period, count=N)`
- 各周期参数（注意 xtdata 实际支持的值，部分与常规命名不同）：

| 周期 | period 值 | 建议 count | 覆盖时间范围 | 数据来源 |
|------|-----------|-----------|-------------|---------|
| 周K | `1w` | 104 | 近 2 年 | xtdata 原生支持，同 `1d` 格式 |
| 月K | `1M` | 60 | 近 5 年 | **从日K聚合**（xtdata 的 `1M` 实际返回分钟级数据） |
| 季K | `1Q` | 40 | 近 10 年 | xtdata 原生支持，返回 `[stock_info, data_dict]` 需解包 |
| 年K | `1Y` | 20 | 近 20 年 | xtdata 原生支持，返回同上 |

- 均使用 `dividend_type='front'`, `fill_data=False`

**月K聚合实现（后端 `_get_monthly_kline`）：**
- xtdata 不直接支持月K（`1M` 被解释为分钟 `M`=Minute）
- 方案：从日K数据用 pandas 按月聚合
  - `open` → 首日开盘价
  - `high` → 月内最高价
  - `low` → 月内最低价
  - `close` → 最后交易日收盘价
  - `volume` → 月内成交量合计
  - `amount` → 月内成交额合计
- 聚合使用 `pd.DataFrame.resample("ME")`，约 22 交易日/月

**注意：**
- xtdata 的 `get_market_data` 对不同周期返回不同格式：
  - `1d`/`1w`：返回 `dict{DataFrame}`，与现有代码兼容
  - `1Q`/`1Y`：返回 `[stock_info_list, data_dict]`，需解包并处理 numpy ndarray
- `market_service.py` 的 `get_kline` 已统一处理上述差异

**前端渲染：**
- 复用 `KlineChart.vue` 组件（已数据无关化），自动适配不同密度数据
- 前端通过 `PERIOD_MAP` 将 chartMode (`kline`/`week`/`month`/`quarter`/`year`) 映射为 xtdata period
- 对应 mapping：`{kline:'1d', week:'1w', month:'1M', quarter:'1Q', year:'1Y'}`
- 切换选项卡时对比 `klinePeriod` 缓存，周期不匹配则自动重新获取
- dataZoom 默认显示范围自适应数据长度

**周K/月K API 路由设计：**
```
GET /api/local/market/kline?code=xxx&period=1w&count=104
GET /api/local/market/kline?code=xxx&period=1M&count=60
GET /api/local/market/kline?code=xxx&period=1Q&count=40
GET /api/local/market/kline?code=xxx&period=1Y&count=20
```
后端 `get_kline()` 已支持上述 period 参数，前端直接传参即可。

### 5.5 走势图通用规范

| 属性 | 规范 |
|------|------|
| 渲染引擎 | ECharts `canvas` |
| 主题 | 无自定义主题（`null`），使用 ECharts 默认 |
| 字体 | 图表内统一 11px, `#999`/`#666` |
| 涨跌色 | 红 `#e74c3c` / 绿 `#27ae60` |
| 自适应 | `ResizeObserver` 绑定容器 resize |
| 清理 | 切换图表类型时 `container.innerHTML = ''` 销毁旧实例 |

---

## 6. 扩展模块 SPEC

### 6.1 新闻模块 — 已实现 (详见独立 SPEC)

完整设计见 [09-02-新闻采集MySQL方案SPEC.md](../implemented%20(已实现)/09-02-新闻采集MySQL方案SPEC.md)（当前方案：MySQL `trade_stock_news` 双通道采集 + 关键词打标 + LLM 分层精析；旧版 SQLite 方案已废弃归档）。

**概要流程：**
1. 后台采集线程每 30 分钟遍历 tracked_stocks，从东财 API 拉取新闻入库
2. Charles（直调 LLM，Charles SKILL 作为 system prompt）分析未处理新闻，标注利好/利空/中性并生成摘要
3. 新闻保存 30 天自动清理
4. 前端切换到新闻选项卡时从 `local_db` 按 `stock_code` 筛选展示
5. 未缓存的股票自动触发按需补抓（`POST /news/fetch`）

**界面：**

**界面（与原方案一致）：**
```
┌─────────────────────────────────────┐
│ 新闻 (3)     研报 (1)               │ ← 选项卡
├─────────────────────────────────────┤
│ 📰 标题文字...          10:32       │ ← 点击打开外链
│   来源: 财联社                      │
├─────────────────────────────────────┤
│ 📰 另一条新闻...        昨天        │
│   来源: 证券时报                    │
├─────────────────────────────────────┤
│ [加载更多]                          │ ← 分页/增量加载
└─────────────────────────────────────┘
```

**每条新闻字段：**
- `title`：标题
- `source`：来源（财联社/证券时报/第一财经...）
- `time`：发布时间（相对时间：刚刚/N分钟前/今天 HH:MM/昨天/MM-DD）
- `url`：原文链接（新窗口打开）
- `summary`：摘要（可选，1~2 行）

**交互：**
- 默认显示最新 10 条
- 点击 "加载更多" 获取下一页（增量模式，`offset/limit`）
- 点击文章在新标签页打开

**增强：全文搜索（计划中）**

在 MySQL `trade_stock_news` 表上建立 FULLTEXT 全文索引，支持关键词搜索：

```sql
ALTER TABLE trade_stock_news
    ADD FULLTEXT INDEX ft_news (title, summary, sentiment_reason) WITH PARSER ngram;
-- 中文按 ngram 分词（ngram_token_size=2），MySQL 8.0 内置，索引由 InnoDB 自动维护
```

| 用户操作 | 实现方式 |
|---------|---------|
| 搜索"光伏产能过剩相关新闻" | `SELECT * FROM trade_stock_news WHERE MATCH(title, summary) AGAINST('光伏 产能过剩' IN BOOLEAN MODE)` |
| 按股票+关键词组合搜索 | `MATCH(title, summary) AGAINST('光伏') AND stock_code='600438.SH'` 组合过滤 |
| 支持中文分词 | InnoDB FULLTEXT + `ngram` 解析器（`ngram_token_size=2`），零外部依赖 |

**为什么用 MySQL FULLTEXT 而非向量库：**
- InnoDB FULLTEXT 是 MySQL 内置能力，建表即用，不引入新服务
- 新闻当前存量 ~几千条，FULLTEXT 关键词查询响应 < 10ms
- 当前查询模式以关键词精确匹配为主（"光伏"、"茅台"、"降准"），FULLTEXT 覆盖 90% 需求
- 向量库（Chroma/pgvector）在新闻数据积累到 > 1 万条且需要语义模糊搜索（"找和 2020 年新能源行情类似的市场讨论"）时再引入

### 6.2 研报模块 — 已实现（采集 + 前端列表）

**数据来源：** AkShare 双源（东财研报列表 + 同花顺盈利预测一致预期）→ MySQL `trade_report_consensus`，加载方式=每日 8:00 定时全市场增量 + 详情页按需采集，见 [12-研报数据采集SPEC.md](../implemented%20(已实现)/12-研报数据采集SPEC.md)（已实现，含观点变化去重 / 只收录近3年 / 全市场多线程 / 查询与采集 API）。

**前端展示：** 研报 Tab 已接通 `ReportList.vue`——评级分布柱状图（§6.3）+ 一致预期卡片（当年/次年 EPS + 净利润预测）+ 评级列表（机构 + 评级彩色标签 + 报告摘要 + 发布日期，整行点击**新窗口打开东财研报网页**）；**进入个股详情页即触发后台采集**（`onMounted`/路由切换），研报 Tab 展示时数据已在后台准备，数据为空则采集并轮询刷新（最多约 45 秒），无数据股票显示"暂无研报数据"不死锁。

**推荐方案（参考课程资料）：**
- ~~爬取东方财富/同花顺研报中心，获取研报标题/机构/评级/目标价~~（已由 AkShare 双源采集落地）
- 或接入专业研报数据 API（如 Wind/Choice 等数据终端）
- LLM 辅助解析研报内容摘要（按需，避免全量采集增加成本）

> **存储方案**：研报数据统一存 **MySQL `trade_report_consensus`**（详见 12-研报数据采集SPEC），不再使用 SQLite `research_reports`/FTS5 方案（2026-08-05 已由 MySQL 采集替代，原 SQLite 设计作废）。

**界面：** 与新闻共用同一卡片，通过选项卡切换

**每条研报字段：**
- `title`：报告名称（研报标题，如"贵州茅台：2026 年半年报点评，维持买入评级"）
- `organization`：机构名称（如"中信证券"）
- `rating`：评级（买入/增持/中性/减持/卖出）
- `target_price`：目标价（东财研报源暂无，留空）
- `date`：发布日期
- `url`：东财研报网页地址（点击跳转）

**交互：**
- 默认按日期降序排列
- 评级用彩色标签显示（买入=红、增持=橙、中性=灰、减持=绿、卖出=深绿）
- 整行点击打开东财研报网页

### 6.3 机构评级模块 — 柱状图已实现（基于研报评级聚合）

**数据来源：** `trade_report_consensus` 评级行（source_file=eastmoney）按评级聚合机构数，见 [12-研报数据采集SPEC.md](../implemented%20(已实现)/12-研报数据采集SPEC.md)。已集成在研报 Tab 顶部（`ReportList.vue` 评级分布柱状图），前端计算买入/增持/中性/减持/卖出 机构数 + 占比。

**界面：**
```
┌─────────────────────────────────────┐
│ 机构评级分布（55 家）               │
├─────────────────────────────────────┤
│ 买入  ████████████████ 42家   (76%) │ ← 红
│ 增持  ██████           10家   (18%) │ ← 橙
│ 中性  ███              2家   (4%)   │ ← 灰
│ 减持  █                1家   (2%)   │ ← 绿
│ 卖出  —                0家   (0%)   │ ← 深绿
└─────────────────────────────────────┘
```

**数据字段：**
- `rating_dist`：各评级机构数与占比（买入/增持/中性/减持/卖出）
- `total`：总机构数（有评级的研报行）

**交互：**
- 鼠标悬停某一条显示具体机构数与占比
- 柱状图位于研报 Tab 顶部，与评级列表联动（同一数据源）

### 6.4 盘口弹窗 — 已实现

- 9 格详情网格中的 [更多] 按钮，点击弹出覆盖层
- 显示五档买卖盘口：`ask_prices[0..4]` / `bid_prices[0..4]`
- 买盘红色背景（中国习惯），卖盘绿色背景
- 右上角 [×] 关闭

### 6.5 财务数据卡片 — 已实现（P2）

**状态：** ✅ 已实现（2026-07-31，2026-08-03 存储迁移 MySQL + 双源采集）— 采集走两套数据源（`FinancialDataCollector` miniQMT xtdata 直连 / `QmtHttpSource.collect_financial` HTTP 桥接），统一写 MySQL `trade_stock_financial`（合并字段）+ AI 工具 `get_financial_data`（读 MySQL）+ `/api/local/market/financial`（查询）/`/financial/collect`（后台线程走激活数据源采集）+ 个股详情页财务卡片（指标网格 + 营收/净利润柱状图）

> **关键数据源说明**：QMT 财务数据必须先 `download_financial_data` 下载到本地缓存，但原 `download_financial_data` 接口在本环境卡死无数据；**必须改用 `download_financial_data2`**（带回调，正常下载）。字段映射已验证：`Income.revenue`（营收）、`Income.net_profit_incl_min_int_inc`（净利润）、`PershareIndex.du_return_on_equity`（ROE）、`gross_profit`（毛利率）、`gear_ratio`（负债率）、`s_fa_eps_basic`（EPS）、`s_fa_bps`（BPS）、`s_fa_ocfps`（现金流）。QMT HTTP 源走 CY_QMT_API 的 `/api/data/financial_data`（ContextInfo，新版返回报告期结构、旧版逐日快照归集），不依赖 miniQMT。

**数据来源：** 双数据源 — miniQMT `xtdata.get_financial_data()`（直连，`parse_financial_tables` 解析）/ QMT HTTP `/api/data/financial_data`（ContextInfo，`parse_contextinfo_financial` 两版兼容：新版报告期结构直接解析、旧版逐日归集），统一 `save_financial_records` 写 MySQL `trade_stock_financial`；切换数据源不影响采集/查询。

**采集方案（参考课程 `2-财务数据采集-QMT.py`）：**

```python
# 从 QMT 获取 4 张报表 + 每股指标 + 股本结构
TABLES = [
    'Balance',        # 资产负债表
    'Income',         # 利润表
    'CashFlow',       # 现金流量表
    'PershareIndex',  # 每股指标
    'Capital',        # 股本结构
]
```

| 指标 | 来源表 | 说明 |
|------|--------|------|
| 营业收入 | Income.revenue | 最新半年报/年报 |
| 净利润 | Income.net_profit_incl_min_int_inc | 归母净利润 |
| ROE（净资产收益率） | PershareIndex.du_return_on_equity | 加权 ROE |
| 毛利率 | 计算: (revenue - cost_of_goods_sold) / revenue | 盈利能力 |
| 资产负债率 | Balance.tot_liab / Balance.tot_assets | 财务杠杆 |
| EPS（每股收益） | PershareIndex.s_fa_eps_basic | 基本每股收益 |
| BPS（每股净资产） | PershareIndex.s_fa_bps | — |
| 经营性现金流每股 | PershareIndex.s_fa_ocfps | 现金流质量 |

**表结构（MySQL `QTrader.trade_stock_financial`，合并 SQLite 独有字段，建表见 `Mysql/QTrader.sql`）：**

```sql
CREATE TABLE IF NOT EXISTS trade_stock_financial (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    report_date DATE NOT NULL,             -- 报告期（如 2026-06-30）
    report_type VARCHAR(10),               -- Q1/Q2/Q3/Q4（由报告期派生，SQLite 独有列）
    revenue DECIMAL(20,2),                 -- 营业收入
    net_profit DECIMAL(20,2),              -- 净利润
    eps DECIMAL(10,4),                     -- 基本每股收益
    roe DECIMAL(10,4),                     -- ROE
    roa DECIMAL(10,4),                     -- ROA
    gross_margin DECIMAL(10,4),            -- 毛利率
    net_margin DECIMAL(10,4),              -- 净利率
    debt_ratio DECIMAL(10,4),              -- 资产负债率
    current_ratio DECIMAL(10,4),           -- 流动比率
    operating_cashflow DECIMAL(20,2),      -- 经营现金流
    total_assets DECIMAL(20,2),            -- 总资产
    total_equity DECIMAL(20,2),            -- 净资产
    bps DECIMAL(10,4),                     -- 每股净资产（SQLite 独有列）
    ocfps DECIMAL(10,4),                   -- 每股经营性现金流（SQLite 独有列）
    data_source VARCHAR(20) DEFAULT 'qmt', -- miniqmt/qmt_http/qmt/sqlite
    fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_fina_code_date (stock_code, report_date),
    KEY idx_fina_code (stock_code),
    KEY idx_fina_report_type (report_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='季度财务数据';
```

> 唯一键用 `(stock_code, report_date)`（一个报告期只对应一种 report_type），兼容 QMT 内嵌全市场脚本 `qmt_financial_collect.py`（不写 report_type）继续 `ON DUPLICATE KEY UPDATE`。SQLite 存量经 `demo/migrate_financial_to_mysql.py` 迁移（ALTER 补列 + 幂等写入，`data_source='sqlite'`）。

**采集策略（增量更新，断点续传）：**

```python
class FinancialDataCollector:
    """财务数据采集器 — 增量模式"""

    BATCH_SIZE = 50   # 每批 50 只股票，减少 QMT 调用次数

    def collect_all(self) -> dict[str, int]:
        """全量采集沪深 A 股财务数据（miniQMT 直连）
        跳过数据库中已有更新报告期的股票（断点续传）
        返回 {collected, skipped, failed}
        """

    def collect_for_stock(self, code: str) -> int:
        """采集单只股票的财务数据（miniQMT 直连，写 MySQL）"""

    # 断点续传改读 MySQL：financial_storage.get_latest_report_dates(codes)
```

**AI 集成：**

| AI 查询 | 使用 |
|---------|------|
| "茅台的 ROE 和毛利率是多少" | `SELECT * FROM trade_stock_financial WHERE stock_code='600519.SH' ORDER BY report_date DESC LIMIT 1` |
| "找出 ROE > 15% 且 MACD 买入的股票" | `scan_strategy` + 财务数据联合过滤（待基本面数据填充后实现） |
| "筛选低市盈率+高股息率的股票" | 需要 `pe_ttm` + 分红数据（远期） |

**AI Agent 工具：**

```python
{
    "name": "get_financial_data",
    "desc": "获取个股财务数据（营收/净利润/ROE/毛利率/EPS等），支持按报告期过滤。适合基本面分析时使用",
    "kwargs": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "股票代码"},
            "report_type": {
                "type": "string",
                "description": "报告期类型（可选）: Q1/Q2/Q3/Q4，不传返回最新一期",
            },
        },
        "required": ["code"],
    },
    "func": get_financial_data,
}
```

---

## 7. 已实现细节

### 7.1 页面骨架

- `#page-stock` 是独立 SPA 页面（`<div class="page" id="page-stock">`），与持仓/行情等页面同级
- 通过 `showStockDetail(code)` 切换页面：移除其他 `.page` 的 `active` 类，激活 `#page-stock`
- 持仓菜单项保持 `active` 状态（视觉提示当前从持仓进入）
- 返回持仓有两种方式：点击"返回持仓"按钮（`backToHoldings()`）或侧边栏"持仓"菜单项
- 不销毁 DOM，仅通过 `.page.active` 切换显示

### 7.2 后端市场服务 market_service.py

**`get_realtime_quote(code)` 返回完整字段：**

| 字段 | 类型 | 来源 |
|------|------|------|
| `code` | str | 股票代码 |
| `name` | str | `get_instrument_detail` |
| `last_price` | float | 最新价 |
| `open` / `high` / `low` / `last_close` | float | 开/高/低/昨收 |
| `volume` / `amount` | int/float | 成交量/成交额 |
| `change` | float | 涨跌额 |
| `change_pct` | float | 涨跌幅 % |
| `amplitude` | float | 振幅 % |
| `up_stop` / `down_stop` | float | 涨停价/跌停价 |
| `turnover_rate` | float | 换手率 % |
| `market_cap` / `float_cap` | float | 总市值/流通市值（亿） |
| `total_volume` / `float_volume` | int | 总股本/流通股本（股） |
| `exchange` | str | 交易所代码 |
| `ask_prices` / `ask_vols` | list | 五档卖价/卖量 |
| `bid_prices` / `bid_vols` | list | 五档买价/买量 |

**`get_kline(code, period="1d", count=240)`：**
- `dividend_type='front'`：前复权
- `fill_data=False`：只返回实际交易日
- 支持的周期：`1d`(日K), `1w`(周K), `1M`(月K), `1Q`(季K), `1Y`(年K)
- 数据源：`xtdata.get_market_data()`，但不同周期返回格式有差异：
  - `1d`/`1w`：返回 `dict{DataFrame}`，同现有代码
  - `1Q`/`1Y`：返回 `[[stock_codes], {data_dict}]`（list 格式），内部已解包处理
  - `1M`：xtdata 不支持原生月K（`1M` 被解释为分钟），改用 `_get_monthly_kline()` 从日K用 pandas resample 聚合
- `count` 上限 1000（原 500），适应长周期数据需求

**`get_intraday(code)`：**
- 1 分钟 K 线（`period="1m"`, `count=240`）
- 按当前日期过滤，非交易日返回 `None`

### 7.3 前端 ECharts 分时图

| 属性 | 实现 |
|------|------|
| 时间轴 | 240 固定槽（09:31~11:30 + 13:01~15:00），`xAxis.type: 'category'` |
| 数据对齐 | `timeIndexMap` 将实际时间点映射到对应槽位，缺失填 `null` |
| 价格线 | 实际成交价连线 |
| 均价线 | 累计成交额 / 累计成交量（`cum_amt / (cum_vol * 100)`） |
| 成交量柱 | 蓝色半透明 |
| dataZoom | `type: 'inside'` 作用于 xAxis 时间轴 |
| 自动刷新 | 详情页订阅 WebSocket 行情。相同证券和交易日合并更新既有实例，相同数据不更新，离开页面取消订阅 |
| 空数据处理 | 今日无数据 → 显示"暂无分时数据"，不回退到昨日数据 |

### 7.4 前端 ECharts K 线图

| 属性 | 实现 |
|------|------|
| K 线系列 | `type: 'candlestick'` |
| 阳线色 | `#e74c3c`（红填充 + 红边框） |
| 阴线色 | `#27ae60`（绿填充 + 绿边框） |
| MA5 | 橙 `#f39c12`，`type: 'line'`，`lineStyle.color` |
| MA10 | 蓝 `#3498db` |
| MA20 | 紫 `#9b59b6` |
| MA60 | 绿 `#2ecc71` |
| 均线平滑 | `smooth: true`，`symbol: 'none'` |
| 成交量柱 | 复刻 K 线颜色（红柱/绿柱），`opacity: 0.5` |
| 图例 | `legend.data` 含 K 线/MA5/MA10/MA20/MA60/成交量，可点击切换 |
| 成本价水平线 | `markLine` + `yAxis`，橙色虚线，仅持仓时显示 |
| dataZoom | `type: 'inside'`（滚轮缩放）+ `type: 'slider'`（底部滑块） |
| 默认范围 | 最近 120 根（约 6 个月） |
| 缩放范围 | 可缩放到全部 240 根（约 9 个月） |
| Tooltip | `trigger: 'axis'`，十字光标联动显示 OHLCV + MA5~MA60 值 |
| MA 计算 | 前端 `calcMA(data, days)`，前 N-1 个数据点返回 `null` |
| 持仓查找 | `getCostPrice(code)` 遍历 `_allPositions` 匹配 `stock_code` 返回 `avg_price` |

### 7.5 数据流

```
用户点击持仓行
    → showStockDetail(code)
        → 设置 _stockDetailCode = code
        → 通过 .page.active 切换机制激活 #page-stock
        → 更新标题为"个股详情"，持仓菜单保持高亮
        → 启动 30s 分时定时器
        → loadStockDetail(code)
            → Promise.all: quote + intraday + kline (count=240)
            → 默认展示分时图（有今日数据）| 回退到 K 线（无分时时）
            → 缓存 _lastKlineData / _lastIntradayData
            → 缓存 pos（用于 renderKline 的成本价）

Tab 切换 (switchSdTab)
    → 分时: renderIntradayChart(_lastIntradayData) | loadIntraday(code)
    → 日K: renderKline(_lastKlineData, costPrice) | loadKline(code)
    → 5日/周K/月K/季K/年K: 占位

点击"返回持仓"或侧边栏"持仓" → backToHoldings()
    → 清除分时定时器
    → switchToPage('holdings') 切换回持仓页
```

---

## 8. 实现路线图

| 阶段 | 内容 | 优先级 |
|------|------|--------|
| Phase 1 ✅ | 页面骨架（进入/返回/持仓卡片/9格详情/盘口弹出） | P0 |
| Phase 2 ✅ | ECharts 分时图（今日数据+30s刷新+均价线） | P0 |
| Phase 3 ✅ | ECharts 日 K 线图（前复权 240 根+MA5/10/20/60+图例+dataZoom+成本价） | P0 |
| Phase 4 ✅ | 周K/月K/季K/年K 线图（复用 `get_kline`，前端 PERIOD_MAP 映射周期参数） | P1 |
| Phase 5 ✅ | 5 日分时图（后端 `get_5day_intraday` + 前端 FiveDayChart 5日分时拼接 + 价格/均价曲线 + 图例 + dataZoom） | P1 |
| Phase 6 ⏳ | 新闻模块（数据源接入 + 列表渲染 + 分页） | P2 |
| Phase 7 ⏳ | 研报模块（数据源接入 + 列表渲染 + 评级标签） | P2 |
| Phase 8 ⏳ | 机构评级模块（聚合数据 + 横向条形图 + 机构列表） | P2 |
| Phase 9 ⏳ | 财务数据卡片（基本面指标: 营收/净利润/ROE/毛利率/EPS + 柱状图对比） | P2 |
| Phase 10 ✅ | 新闻全文搜索（MySQL FULLTEXT + ngram 中文分词）；研报搜索未做，列为遗留增强 | P2 |
| Phase 11 🔮 | 估值指标卡片（PE/PB/PS 历史分位 + 行业对比） | P3 |

---

## 9. 实现锚点

| 组件 | 位置 | 说明 |
|------|------|------|
| spec 文档 | `spec/implemented (已实现)/07-个股详情页SPEC.md` | 本文件 |
| 页面组件 | `client/ui/src/pages/StockDetailPage.vue` | Vue3 页面，路由 `/stock/:code`（`client/ui/src/router/index.ts:13`） |
| 行情服务 | `client/services/market_service.py` | `get_realtime_quote()`, `get_kline()`, `get_intraday()` |
| 行情 API | `client/app/market_api.py` | `market_bp`: `/quote`, `/quotes`, `/kline`, `/intraday`, `/news`, `/report/consensus`, `/financial` |
| 图表组件 | `client/ui/src/components/chart/IntradayChart.vue`、`KlineChart.vue` | 分时 / 日K |
| 遗留增强 | — | ① 研报关键词全文搜索（当前只有新闻 FULLTEXT）；② AI 对话消息内点击跳个股详情 |

> **2026-10-21 更正**：本节原锚点整表指向 `client/templates/layout.html` 的 `showStockDetail` / `backToHoldings` 等函数，那是 Vue 重构前的 Jinja 实现；现入口为 `StockDetailPage.vue`，`layout.html` 仅作兜底。

---

## 10. 验收标准

### 10.1 已验收

- [x] 2026-11-20 分时 ML 拐点真机验收。两套模型以同交易日 QMT 行情完成推理，上一交易日成交额覆盖 500 只训练样本股票。浏览器验证 `300750.SZ` 走势图出现 B/S 标记，关闭和重新开启开关分别移除和恢复标记。限定截止分钟时只输出该分钟及以前的候选。
- [x] 分时 ML 概率副图真机验收。`300750.SZ` 收盘数据的双向曲线各有 240 点，阈值与训练产物一致。浏览器验证开关增删副图、MACDFS 与概率副图共存及同一光标下显示双向百分比。
- [x] 2026-11-25 池外 ML 与分时静默刷新验收。QMT 实况下，圣龙股份（603178.SH）截至 11:30 返回 120 组双向概率。浏览器验证开关移除并恢复概率曲线，同日行情消息更新成交量时保留原画布和缩放范围。

1. [x] 持仓页点击任意股票行进入详情页
2. [x] 详情页显示：名称+代码+交易所标签、价格+涨跌、9 格行情数据
3. [x] 持有该股时显示"我的持仓"卡片 + K 线图显示成本价水平线
4. [x] 走势分析有 7 个选项卡可切换，分时和日K 已实现（ECharts）
5. [x] 日K 默认加载 240 根（前复权），默认显示最近 120 根，滚轮缩放可看全部
6. [x] MA5/MA10/MA20/MA60 均线显示正确，图例可切换
7. [x] 分时图订阅行情推送，显示分时快照的实际交易日
8. [x] K 线柱红绿实心无跳空（前复权）
9. [x] 新闻/研报显示占位内容（机构评级占位卡片已删除，评级分布并入研报 Tab §6.3）
10. [x] "返回持仓"回到持仓页，数据保持不变

### 10.2 待验收

11. [x] 5 日分时图展示最近 5 个交易日分时拼接（非叠加），价格线+均价虚线+图例+dataZoom
12. [x] 周K/月K/季K/年K 正确渲染，前端通过 PERIOD_MAP 映射周期参数自动获取
13. [ ] 新闻列表加载并分页
14. [x] 研报列表加载，评级彩色标签 + 报告摘要 + 点击跳转东财研报网页（一致预期卡片 + 评级列表，空数据按需采集轮询刷新）
15. [x] 机构评级横向条形图（研报 Tab 顶部评级分布，各评级机构数+占比）
16. [x] 财务数据卡片展示营收/净利润/ROE/毛利率/EPS 等指标
17. [ ] FTS5 全文搜索支持新闻 title/summary 关键词匹配，响应 < 50ms
18. [ ] 研报列表与 FTS5 索引同步，支持研报关键词搜索
19. [x] `get_financial_data` AI 工具返回个股最新财务指标
20. [x] 财务采集器增量运行，跳过已有最新数据的股票，不重复下载

---

## 11. 不变量 / 边界

- 个股详情页是独立 SPA 页面（`#page-stock`），不加入左侧菜单，不占独立 URL
- 不新增后端路由前缀，行情数据统一走 `/api/local/market/*`
- 5 日分时 / 周K 等新增后端接口需在 `market_api.py` 的 `market_bp` 下注册
- K 线数据不足请求根数时按实际数据量绘制
- dataZoom 默认显示范围小于总数据量时取较小值
- 分时数据为空时回退到 K 线图展示
- 成本价水平线仅当该股在 `_allPositions` 中时显示
- 离开个股详情或切换证券时清理旧标的行情订阅
- 进入个股详情页时侧边栏"持仓"菜单项保持 `active` 状态，点击它可直接回到持仓页
- 新闻/研报/评级数据源待定，上线前需确认合规性（版权/数据来源授权）
- 增删走势图选项卡时同步更新 `switchSdTab` 中的占位逻辑和 `labels` 映射

---

## 12. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-11-25 | §5.1、§7 分时图同股同日静默刷新，沪深 A 股训练池外推理；同步接口返回和 §10 验收记录 |
| 2026-08-05 | 删除独立"机构评级"占位卡片（旧版 `#sdRatingCard` 气泡窗口，与研报 Tab 评级分布冲突），占位区块/样式同步从 `StockDetailPage.vue` 与 `layout.html` 移除；评级分布仅保留研报 Tab §6.3 一处 |
| 2026-08-05 | §6.3 机构评级柱状图落地：研报 Tab 顶部评级分布（买入/增持/中性/减持/卖出 机构数+占比），基于 `trade_report_consensus` 评级行聚合；§6.2 研报行加报告摘要(title) + 点击跳转 PDF(url) |
| 2026-08-05 | §6.2 研报模块落地（采集 + 前端）：AkShare 东财研报 + 同花顺一致预期 → MySQL `trade_report_consensus`（观点变化去重/每日8:00定时+**进入详情页即采集**/只收录近3年/全市场多线程/7天跳过），研报 Tab 展示评级分布柱状图 + 一致预期卡片 + 评级彩色标签 + 摘要 + 跳转东财研报网页，数据空时采集轮询刷新（详见独立 `12-研报数据采集SPEC.md`） |
| 2026-08-03 | §6.5 财务存储迁移 MySQL + 双源采集：`DataSource` 接口加 `collect_financial`；`FinancialDataCollector`（miniQMT 直连）与 `QmtHttpSource`（HTTP 桥接 `/api/xtdata/financial_data`）两源统一写 MySQL `trade_stock_financial`（合并 SQLite `stock_financial` 独有列 `report_type/bps/ocfps/fetched_at`）；`get_financial_data` 改读 MySQL；`/financial/collect` 走激活数据源；新增 `demo/migrate_financial_to_mysql.py` 迁移脚本；建表更新 `Mysql/QTrader.sql` |
| 2026-08-03 | 财务去重幂等 + 存量修复：清理 2781 行逐日重复垃圾（`demo/clean_financial_dups.py`，仅保留标准季度末 03-31/06-30/09-30/12-31）；修复 `qmt_financial_collect.py` 仅写标准报告期防增量；修复 `migrate_financial_to_mysql.py` 参数顺序 bug 并恢复 585 条 sqlite 行 `eps/roe/gross_margin/debt_ratio` 环状错位 |
| 2026-08-03 | 全市场财务定时采集（双源）：`DataSource` 接口加 `collect_all_financial`；`MiniQmtSource` 委托 `FinancialDataCollector.collect_all`（xtdata 批量 50 只/批），`QmtHttpSource.collect_all_financial`（HTTP 分批，download 20 只/批 + 读取 50 只/批）；`financial_collector.py` 加守护线程每日 **15:40** 按当前激活源分发（避开新闻 15:10），server.py 启动时注册；新增 `POST /api/local/market/financial/collect-all` 手动触发接口（后台线程 + 防重入，供首轮全量避开操作时段手动跑，首轮后断点续传增量无感） |
| 2026-08-03 | 适配新版 CY_QMT_API 财务结构：`FinancialDataHandler` 改 `get_raw_financial_data`+`_serialize_financial` 返回**报告期结构** `{股票: [{end_date, 字段短名}]}`；`financial_storage.parse_contextinfo_financial` 两版兼容（首键值为 list→新版直接解析、dict→旧版逐日归集）；删除 10 个无效 `/api/xtdata/*` handler（依赖 miniQMT 数据服务，qmt_http 全走 ContextInfo）；实测 600519/000001 报告期 Q1-Q4 数据正确 |
| 2026-07-28 | §6.1 新闻增加 FTS5 全文搜索增强方案；§6.2 研报模块补充完整表结构 + FTS5 + 采集器设计；§6.5 财务数据卡片从"远期规划"扩充为完整实现方案（QMT 数据源 + 增量采集 + AI 工具集成 + 表结构）；§8 路线图新增 Phase 9~11；更新验收标准 |
| 2026-07-31 | 实现 §6.5 财务数据采集：`FinancialDataCollector` 用 `download_financial_data2`（原 download_financial_data 卡死）+ `get_financial_data` 解析 8 项指标（营收/净利/ROE/毛利率/负债率/EPS/BPS/现金流）入 `stock_financial` 表，增量断点续传；注册 AI 工具 `get_financial_data`；新增 `/api/local/market/financial` 查询与 `/financial/collect` 单只采集路由 |
| 2026-07-31 | §6.5 异步采集：`/financial/collect` 改为后台线程异步采集（防重复锁，立即返回采集中状态不阻塞页面）；详情页进入时若个股无财务数据自动触发采集并轮询刷新（最多 60 秒），采集完成后卡片自动展示 |
| 2026-07-19 | 实现 5 日分时叠加图：后端 `get_5day_intraday` 分组聚合+对齐240网格，前端 `FiveDayChart.vue` 曲线叠加渲染+图例+dataZoom；标记 Phase 5 已实现，更新验收标准第 11 项 |
| 2026-07-19 | 修复 xtdata 周期参数与数据格式：`W/M/Q/Y` 修正为 `1w/1M/1Q/1Y`；1M/1Q/1Y 返回 list 格式需解包；月K因 xtdata 不原生支持改用日K聚合(`_get_monthly_kline`)；更新 API count上限至1000 |
| 2026-07-19 | 实现多周期 K 线（周K/月K/季K/年K）：后端 `/kline` API 增加 `period` 参数，前端 `PERIOD_MAP`/`PERIOD_COUNT` 映射 chartMode→xtdata period，`switchChartTab` 按周期差异自动获取；标记 Phase 4 已实现，更新验收标准第 12 项 |
| 2026-07-14 | 全面重写：补充完整页面布局（5日/周K/月K/季K/年K/新闻/研报/评级/财务的详细 SPEC）；新增第 5 节走势图分节 SPEC、第 6 节扩展模块 SPEC、第 8 节实现路线图；分已验收/待验收两类验收标准；更新实现锚点 |
| 2026-07-14 | 架构调整：个股详情页从持仓页内部子模块（`#stockDetail`）重构为独立 SPA 页面（`#page-stock`），参与统一的 `.page.active` 切换机制；侧边栏"持仓"菜单可直返回持仓页 |
