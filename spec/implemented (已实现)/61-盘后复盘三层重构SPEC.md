# 盘后复盘三层重构 SPEC（市场 → 板块 → 个股）

- **状态**：implemented（**Phase 1 大盘+板块 + Phase 2 个股日K×分时 均已落地并实测**，2026-09-24）
- **领域（feature-domain）**：market-data / strategy / ai-agent
- **更新于**：2026-11-15
- **负责人**：QTrader
- **来源**：用户反馈「当前的计划复盘对我完全没有帮助」；本文档为 55-SPEC 的**重构**（55-SPEC 的 `plan_reviews` 机制保留，不废除）

## 0. 为什么重构（问题诊断）

55-SPEC 交付的"盘后复盘"实际是**计划合规审计**：只回答「今天价格有没有碰到我计划里写的止盈/止损位」，
四态 `triggered / deviation / not_triggered / no_data`。用户判定"完全没用"，四个原因全部成立：

| # | 缺陷 | 证据 |
|---|------|------|
| 1 | 无大盘/板块 → 无法区分**市场拖累**与**个股自身弱** | 数据源仅 `trade_stock_daily` 单股 bar |
| 2 | 仅 high/low 两数 → 无**日内路径** | 高开低走与低开高走可能是同一根日K |
| 3 | 结论是规则标签，不是"明天怎么办" | `suggested_action` 仅 4 个固定词 |
| 4 | 计划条件是**自然语言解析的近似** | 55-SPEC §4 自认"解析本就是近似" |

**重构立场**：复盘对象 = **市场 → 板块 → 个股(日K×分时)** 三层；
`plan_reviews` 的"计划是否触及"**降级为个股层的一个字段**，不再是复盘的全部。

### 0.1 三条硬约束（决定了架构，勘察实测得出）

1. **在线扫描不可回溯**：`get_market_overview` / 情绪 / 板块排名走 `full_tick` 全市场实时快照，
   **只有收盘后当下那一刻能算**（2026-09-24 实测）。→ 历史复盘**不能**复用它们。
2. **历史分时**：新复盘只读取指定证券与日期的通达信本地分钟文件。缺少当天数据或覆盖不足时记为缺数。
   2026-09-24 验证过的 QMT 历史接口仅属于旧实现，旧归档读取原始结果。
3. **日终行情**：个股取 `trade_stock_daily`、指数取 `review_index_daily`，均限定通达信来源。
   板块沿用 `trade_stock.industry` 归组。历史可算范围取决于实际入库日线及同日归档。

### 0.2 数字与叙述分离（用户 2026-09-24 选定的口径）

- **metrics 层**：全部规则计算，可复现、可测试、可回溯；**不调用 LLM**。
- **narrative 层**：可选 LLM **只把 metrics 串成人话**；prompt 内**禁止改数字**，只解读。
  LLM 不可用/超时/解析失败 → 降级为空串（页面仍显示 metrics 表格）。

## 1. 目标

- **Phase 1（已落地 2026-09-24）**：大盘复盘 + 板块复盘，落 `review_market_daily`，出 API 与 `/review` 页顶部区域。
- **Phase 2（已落地 2026-09-24）**：持仓个股「日K × 分时」结合复盘，落 `review_stock_daily`，`/review` 页个股卡片。

## 2. 契约

按日复盘、证据截点和重算以 [112](112-盘前晨报与盘后复盘重构SPEC.md) 为准。市场与个股旧接口继续提供历史明细，单层生成入口只做预览。

### 2.1 数据表（新增，`Mysql/QTrader.sql` + `local_db.py` 建表）

```sql
-- 指数日线由通达信盘后入库，按复盘交易日读取
CREATE TABLE IF NOT EXISTS review_index_daily (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    index_code VARCHAR(20) NOT NULL,
    index_name VARCHAR(50),
    open_price DECIMAL(12,2), high_price DECIMAL(12,2),
    low_price DECIMAL(12,2), close_price DECIMAL(12,2),
    volume BIGINT, amount DECIMAL(20,2),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_index_daily (trade_date, index_code)
) COMMENT='指数日线（复盘用）';

-- 大盘 + 板块日度复盘（一天一行，幂等覆盖）
CREATE TABLE IF NOT EXISTS review_market_daily (
    trade_date DATE PRIMARY KEY,
    indices_json LONGTEXT,      -- [{code,name,close,change_pct,amplitude}]
    breadth_json LONGTEXT,      -- 涨跌家数/中位数/等权/成交额对比
    sentiment_json LONGTEXT,    -- 涨停/跌停/炸板/连板高度 + 昨日对比
    sector_json LONGTEXT,       -- 板块等权涨幅排名 + 龙头 + 5日动量
    tone VARCHAR(20),           -- 定调：普涨/普跌/结构分化/指数失真/缩量整理
    tone_reason VARCHAR(500),
    narrative TEXT,             -- LLM 叙述（可空）
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) COMMENT='大盘与板块日度复盘';

-- Phase 2
CREATE TABLE IF NOT EXISTS review_stock_daily (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    daily_json LONGTEXT,        -- 日K侧：位置/均线/量比/形态/缺口
    intraday_json LONGTEXT,     -- 分时侧：开盘/高低点时间/VWAP/量能分布/尾盘方向
    levels_json LONGTEXT,       -- 次日支撑/压力
    pattern VARCHAR(30),        -- 日K×分时结合矩阵结论
    plan_verdict VARCHAR(20),   -- 复用 55-SPEC 的 plan verdict（降级为字段）
    narrative TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_stock_review (trade_date, stock_code)
) COMMENT='持仓个股日K×分时复盘';
```

### 2.2 服务 `client/services/market_review.py`（Phase 1）

```python
INDEX_CODES = [("000001.SH","上证指数"), ("399001.SZ","深证成指"), ("399006.SZ","创业板指"),
               ("000688.SH","科创50"), ("000016.SH","上证50"), ("000300.SH","沪深300"),
               ("000905.SH","中证500")]

limit_pct_for(code: str, name: str = "") -> float      # 主板 ST/*ST → 5，北交所 → 30，科创/创业（含 302132）→ 20，其余 10
read_index_daily(day, query_fn=None) -> list[dict]         # 读取已入库的通达信指数日线

compute_breadth(day, query_fn=None) -> dict
compute_sentiment(day, query_fn=None) -> dict          # 涨停/跌停/炸板/连板高度（日K自算）
compute_sectors(day, top_n=10, lookback=5, query_fn=None) -> dict
tone_of(breadth, indices, sentiment) -> tuple[str, str] # (定调, 理由)

review_market_day(day=None, save=True, narrate=False, query_fn=None, fetch=None) -> dict
save_market_review(row, query_fn=None) -> int
get_market_review(day=None, query_fn=None) -> dict
market_review_dates(limit=30, query_fn=None) -> list[dict]   # 有复盘日 + tone（日期切换/趋势）

narrate_market(review: dict) -> str                     # LLM 只写叙述；降级空串
```

**大盘、情绪和板块的共同口径**

- 每次复盘一次读取当日行情和行业映射，一次读取前七个开市日的日线区间，三项共享结果。各项保留 `source=通达信日线归档`、`universe=沪深京A股`、`date`、`prev_date`、可比股票数 `sample_count`，以及窗口内没有有效股票日线的 `missing_dates`。旧归档缺少这些字段时保留原样，不能按新口径解释。
- 前收、指数基准日、连板和五日窗口以独立日历核验。非交易日、尚未收盘、日历无法核验或缺少当日归档时给出错误，不能借用更早的行情。日线查询失败时保留已读到的指数并报告错误，不保存失败的结果。
- 分类复用 Spec 103。沪深京 A 股中只取有成交且开、高、低、收为有限正数、开收价处于当日高低区间的股票。涨跌比较还须前一交易日有有效日线，缺少可比样本时定调为未知。

**`compute_breadth(day)`** 输出（全部自算，可回溯）：
- `total / up / down / flat / up_ratio`
- `gt5 / lt_minus5`（|涨跌幅| ≥ 5% 家数）
- `median_chg`（中位数涨跌幅，抗指数失真）、`equal_weight_chg`（等权涨跌幅）
- `limit_up / limit_down`（用 `limit_pct_for` 逐股判涨停价，**含 ST 5% 与北交所 30% 特判**）
- `amount_total` 汇总当日有效行情中成交额为有限正数的沪深京 A 股，保留 `amount_valid_count`。新股即使缺少前收，其实际成交额也计入。复盘总额含北交所，行情页的沪深成交额不含北交所。
- `amount_ma5_dates` 为日历前五个开市日，从近到远排列。`amount_ma5` 是这五日的日成交额均值。`amount_ratio` 是当日总额除以该均值。各日有效金额样本不得少于六日有效股票数峰值的 95%。前五日缺日或覆盖不足时均值和比值为空，当日金额覆盖不足时不算比值。
- 使用前一交易日有效收盘计算涨幅。无法比较的股票计入 `excluded`，范围外证券计入 `excluded_non_stock`。

**`compute_sentiment(day)`** 输出：
- `limit_up / limit_down / broken`（炸板：`high` 触及涨停价但 `close` < 涨停价）
- `max_streak`（连板高度：连续 `close >= 涨停价` 的最大天数，需向前多取 7 日）
- `prev_limit_up` 与 `trend` 用前一交易日的可比价格计算。无法核验时为空。因行情缺口或窗口边界只能确认连板下限时，`streak_truncated=true`，展示「至少」已证实的连板数。

**`compute_sectors(day, top_n=10, lookback=5)`** 输出：
- `ranking`: `[{industry, n, chg, up_ratio, momentum_5d, leader_code, leader_name, leader_chg, amount}]` 按 `chg` 降序全量
- `n` 为当日及前一交易日均有有效日线的样本数。五日动量只采用六个连续开市日均有有效价格的股票并记录 `momentum_count`。行业成交额另记 `amount_valid_count`，缺失的动量或金额返回空值。
- `top` / `bottom`（各 `top_n`）
- SQL：`trade_stock_daily JOIN trade_stock ON stock_code` → `GROUP BY industry`（一次区间拉取再分组，**禁止逐日全表扫**）
- 行业口径 = `trade_stock.industry`（东财当前口径，长周期回溯会有轻微成分漂移，页面需标注）

**`tone_of(breadth, indices, sentiment)`** 规则定调（阈值常量集中，便于调参与测试）：
| tone | 条件 |
|---|---|
| 普涨 / 普跌 | `up_ratio ≥ 0.7` / `≤ 0.3` 且 中位数与指数同向 |
| 指数失真 | 指数涨跌幅与 `median_chg` 方向相反或差 ≥ 1.0pct |
| 结构分化 | `up_ratio ∈ (0.3, 0.7)`，或涨停家数高但下跌家数多 |
| 缩量整理 | `amount_ratio < 0.8` 且 `|median_chg| < 0.5` |

**`review_market_day(day)`** → `{date, indices, breadth, sentiment, sectors, tone, tone_reason, narrative}`
- `day` 缺省 = `trade_stock_daily` 库内最新交易日
- `save=True` → `save_market_review`（`trade_date` 主键，**幂等覆盖**）
- `narrate=True` → 调 `narrate_market`，失败降级 `narrative=""`（不影响入库）
- 任一子项异常 → 该子项降级 `{}` 并在 `errors` 里留痕，**不整条失败**

### 2.3 API 扩展 `client/app/review_api.py`

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/local/review/market?date=` | 读某日大盘+板块复盘（缺省最新；无数据返回空结构不报错） |
| POST | `/api/local/review/market/run?date=&narrate=` | 生成并入库（`narrate=1` 时附 LLM 叙述） |
| GET | `/api/local/review/market/dates?limit=` | 有复盘日 + tone（日期切换 / 历史趋势） |

`POST /review/run` **同时**跑计划复盘 + 市场复盘，返回体新增 `market` 字段（失败不阻断计划复盘）。

### 2.4 定时任务

按 Spec 112，`plan_review` 在交易日 15:50 核对计划条件，日 K 未就绪时等待补跑。日 K、板块收益和资金就绪后，归档流程另行核对同日公开复盘。

### 2.5 前端 `ReviewPage.vue`（Phase 1 顶部区域）

1. **大盘条**：7 指数卡片（收盘 / 涨跌幅，红涨绿跌）+ 广度行（涨跌家数、中位数、等权、涨停/跌停/炸板、成交额 vs 5日均值）+ **tone 徽标 + 理由**
2. **板块区**：涨幅排名表（前 10 / 后 10 可切换），列 = 行业 / 等权涨幅 / 上涨家数占比 / 5 日动量 / 龙头（名+涨幅）；**持仓所在行业高亮（改由 Phase 2 交付**：Phase 1 页面拿不到持仓股的行业映射，硬塞会引入无来源的映射表）
3. **LLM 叙述**：`narrative` 有值则展示（Markdown 段落），无值不占位；**旁注"以上表为准"**（模型可能幻觉，数字以规则结果为准）
4. 现有四态明细/趋势**保留**，视觉上降到市场/板块之下
5. 口径标注：「行业口径=东财当前分类」「涨停含 ST 5%/北交所 30% 自算口径」

### 2.6 Phase 2 契约（个股日K×分时，已落地）

服务 `client/services/stock_review.py`：

```python
daily_metrics(bars) -> dict          # bars 升序、末根=复盘日
intraday_metrics(intra) -> dict      # get_intraday_batch / get_intraday_by_date 的单只字典
combo_pattern(daily, intra) -> (pattern, reason)
key_levels(daily, intra, bar) -> {"support":[...], "resistance":[...], "basis": str}
review_stock_day(day=None, codes=None, holdings=None, save=True, narrate=False,
                 query_fn=None, fetch_intraday=None, fetch_intraday_one=None,
                 narrate_fn=None) -> dict
save_stock_reviews(items, query_fn=None, write_fn=None) -> int
get_stock_reviews(day=None, query_fn=None) -> {"date", "items", "by_pattern"}
narrate_stock(item, llm=None) -> str
```

- **日K侧 `daily_metrics`**：`ma5/10/20/60` + `ma_state`（多头排列/空头排列/缠绕/数据不足）、
  `above_ma`、`pos_60d`（60 日位置分位）、`vol_ratio`（vs 前 5 日均量）、
  `volume_pattern`（放量拉升/放量滞涨/缩量回调/缩量整理/常态/量能基准不足）、
  `amplitude`、`body_pct`、`upper_shadow_pct`、`lower_shadow_pct`、`gap_pct`、
  `close_position`（收盘在当日区间的分位）、`trend_5d`/`trend_20d`
- 个股日线只使用截至复盘日连续且有效的归档交易日。返回 `prev_date`、最近 60 个交易日内的 `missing_dates`（缺档）、`no_trade_dates`（确认无成交）、`invalid_dates`（价格或量额无效），通过 `note` 和 `warnings` 说明不完整原因。缺记录不能推断为停牌。前一交易日无法核实时保留当日真实价格与形态，涨跌幅、跳空和振幅留空。均线、趋势、五日量比及六十日高低点和位置分别要求各自的完整窗口，不跨缺口借用更早日期。分时涨幅只使用同口径原始昨收。
- **分时侧 `intraday_metrics`**：`open_chg`、`high/low` + **`high_time`/`low_time`**、`high_chg`/`low_chg`、
  `vwap` + `close_vs_vwap`、`tail_dir`（尾盘 30min）、`head_amt_ratio`/`tail_amt_ratio`、
  `path`（高开低走/高开高走/低开高走/低开低走/平开上行/平开震荡/无分时数据）、`dense_zone`（成交密集区）
- 分时开盘价来自开市时点的真实 `opens`，最高、最低价及首次出现时刻分别取逐分钟 `highs` 和 `lows`。时间错序、重复或完整复盘混入时段外记录均报告覆盖不足。缺少相应字段或该列与开收盘价矛盾时，仅该项及其涨幅和时刻留空。独立保留 `minute_closes` 内的首个、最高和最低分钟收盘观测及其时刻，`note` 和 `warnings` 明示这些观测不能替代开盘价或日内极值。前收无法核验时不判断高低开。
- **结合矩阵 `combo_pattern`**（**优先级刻意如此**）：

| 优先级 | 条件 | pattern |
|---|---|---|
| 1 | `volume_pattern == 放量滞涨` | 派发嫌疑（量价背离最该警惕，压过一切） |
| 2 | `volume_pattern == 缩量回调` | 缩量回调（多为洗盘，看支撑） |
| 3 | `ma_state == 多头排列` 且分时弱（收 VWAP 下 + 尾盘走弱） | 顶部预警 |
| 4 | `ma_state == 空头排列` 且分时强 | 超跌反弹 |
| 5 | `ma_state ∈ {多头排列, 缠绕}` 且分时强 | 趋势健康 |
| 6 | 其余（含无分时数据时按日K定性） | 中性观望 |

- **`key_levels`**：支撑取收盘价下方、压力取上方，各按**由近到远**排序取 3 个；
  候选 = MA5/10/20/60 + 60 日高低 + 分时均价 + 分时密集区上下沿 + 当日高低；同价去重
- **计划层复用**：`plan_verdict` / `plan_summary` 由 `plan_review.review_plan` 产出
  （**不自己解析计划措辞** —— 源码断言锁住"不出现 `parse_plan_triggers`"）
- **快照落库**：`review_stock_daily(trade_date, stock_code)` 唯一，`ON DUPLICATE KEY UPDATE` 幂等；
  额外存 `stock_name`/`industry`（**供板块榜高亮持仓行业用**）、`pattern_reason`、`narrative`
- **降级**：日K缺失 → `daily={}` + `pattern="无日K数据"`；分时抓取失败/日期不匹配 → `intraday` 走空态 + `warnings`；
  计划缺失 → `plan_verdict=""`；全部只记 `warnings`，不整条失败

API：`GET /review/stocks?date=`、`POST /review/stocks/run?date=&narrate=`；
`POST /review/run` 返回体再增 `stocks`（与 `market` 同级，失败互相不阻断）。
手动综合预览把同日计划核对结果传给 `review_stock_day`，以 `save=False` 读取个股分项。`/plans` 承接独立的计划核对与历史提醒。

## 3. 验收标准

**Phase 1（已落地，2026-09-24）**
- [x] `limit_pct_for` 常规参考限幅为主板 10%、创业板与科创板 20%、主板 ST 5%、北交所 30%。[创业板股票](https://investor.szse.cn/knowledge/t20200729_580056.html)覆盖 `30` 开头的股票，含中航成飞变更后的 `302132.SZ`。前收 10 元时，涨跌至 11 元或 9 元均未封板，至 12 元或 8 元才封板。
- [x] `compute_breadth`：涨跌家数、中位数、等权、|涨跌|≥5% 家数、成交额 5 日对比；**停牌/新股剔除**并计入 `excluded`
- [x] `compute_sentiment`：涨停/跌停/炸板（high 触板但收盘未封）判定；**连板高度跨日计算**；昨日对比与趋势
- [x] `compute_sectors`：等权涨幅、`up_ratio`、5 日动量、龙头（涨幅最大）、降序排名 + `top`/`bottom`
- [x] `tone_of`：五态（普涨/普跌/结构分化/指数失真/缩量整理）各有测试；**指数失真**用「指数与中位数背离」
- [x] `tone_of` **不被假 0.00% 污染**：指数缺前收（`change_pct=None`）时忽略该指数（实测 09-18 曾因此被误判指数失真）
- [x] `collect_index_daily`：写入 `review_index_daily` 且**幂等**（`ON DUPLICATE KEY UPDATE`，重复跑行数不增）
- [x] 指数当日与前一交易日行情由通达信导入准备，读库时核对前收实际日期。
- [x] `read_index_daily` **基准校验**：表内有空洞（只落过 09-18 与 09-23）时不给涨跌幅（否则 09-23 显示 +0.63%，真实 -0.39%）
- [x] `review_market_day`：`day` 缺省取最新交易日；子项异常降级不整条失败（`errors` 留痕）
- [x] `save_market_review` / `get_market_review`：`trade_date` 主键幂等覆盖；**无数据/异常返回空结构不抛**
- [x] `narrate_market`：LLM 不可用/超时 → 返回 `""`（不抛、不阻断入库）；prompt 内含"不得编造或修改任何数字"
- [x] API 三端点 200 + 结构；**断言已挂在 `create_app()`**
- [x] `POST /review/run` 含 `market` 字段，且市场复盘失败时计划复盘仍成功（1 例）
- [x] 原版定时任务曾串接市场复盘。当前调度与公开归档的职责见 §2.4 及 Spec 112。
- [x] **真实环境可回溯实测**：历史日 `2026-09-18` 跑出完整复盘（普涨，涨 5214/跌 1135，中位数 +1.088%，涨停 80/炸板 44，129 个行业，耗时 2.86s）
- [x] **真实环境当日实测**：`2026-09-23` 定调「普跌」（上证 -0.39%、上涨占比 28%、中位数 -0.607%、跌停 20）
- [x] **幂等实测**：同一日重复跑 `review_market_daily` 行数 2 → 2；`review_index_daily` 每日 7 条不重复
- [x] **LLM 叙述实测**：285 字，全部数字与 metrics 一致（28.11% / -0.61% / 22318.89 亿 / 0.91 倍 / 51-20-4 板 / 连板股 000910.SZ）
- [x] 前端 `/review`：大盘条 + 板块排名（前10/后10 切换）+ tone 徽标 + 叙述渲染 + 空态引导 + 子项降级提示；`MarketReviewPanel` 12 例 + `ReviewPage` 新增 5 例
- [x] 测试：`tests/test_market_review.py` **56 例**全绿；`client/ui` 全量 vitest + `vue-tsc` 通过
- [x] 文档同步：spec/README.md 索引 + 55-SPEC 标注"被 61 重构（计划部分保留）"

**Phase 2（已落地 2026-09-24）**

- [x] `daily_metrics`：均线/排列/60日位置/量比/振幅/实体影线/缺口/收盘位置/量价形态/5·20日趋势；不足 → `None` 不崩
- [x] `intraday_metrics`：**日内高低点出现时间**、开盘方式、收盘 vs VWAP、尾盘方向、早盘/尾盘量能占比、路径、成交密集区
- [x] `combo_pattern` 六态各有测试（含"放量滞涨压过强分时"的优先级、"无分时数据按日K定性"）
- [x] `key_levels`：支撑全在收盘下、压力全在上、由近到远排序、同价去重、无数据不崩
- [x] **计划 verdict 复用 55-SPEC**（源码断言：`review_plan` 在、`parse_plan_triggers` 不在）
- [x] `review_stock_day`：组装 + 落库 + 计划止损/触及判定正确（止损 13.0 / 当日最低 12.5 → `triggered`）
- [x] **分时日期守卫 + 逐只回退**：批量结果日期不符 → 回退 `get_intraday_by_date`；仍不符才丢弃并 `warnings`（2 例）
- [x] 降级：日K缺失 / 分时抓取异常 / 无计划 → 各自留痕不整条失败（3 例）
- [x] `save_stock_reviews` / `get_stock_reviews`：`ON DUPLICATE KEY UPDATE` 幂等、无数据不抛（3 例）
- [x] API 两端点 + 断言已挂 `create_app`；`/review/run` 含 `stocks`；任务串接 `review_stock_day` 且任务数仍 9
- [x] **真实环境实测**：`2026-09-23` 四只持仓（600756/603178/002409/002580）产出完整日K+分时+支撑压力+pattern；
      `2026-09-10`（历史）**回补成功**，分时真实（603178 高开 +5.73%、最高 0930、最低 1003、收 -3.59%）
- [x] 幂等实测：`review_stock_daily` 行数 8 → 8
- [x] 测试：`tests/test_stock_review.py` **39 例**全绿
- [x] 前端个股卡片：`StockReviewCards.vue`（日K一行 / 分时一行 / 支撑压力 / pattern + 计划 verdict 徽标 / 可选叙述）+ 17 例组件测试
- [x] 板块榜高亮持仓行业：`MarketReviewPanel` 加可选 `highlightIndustries`（不传=Phase 1 行为），`/review` 页把个股 `industry` 去重后传入（+3 例）
- [x] **真实浏览器验证**（headed，真实 5858 后端，非 mock）：`/review` 渲染 定调「普跌」/ 7 指数卡 / 10 行行业 / **4 张个股卡** / 4 条计划明细；console 仅 1 个既有 `favicon.ico` 404，无 JS 异常
- [x] **顺带修掉两处真实排版缺陷**（浏览器实测 `scrollWidth > clientWidth` 发现）：
      ① 板块表 7 列在右栏（AI 助手）展开时溢出，**「成交额」列被静默裁掉且无滚动条** → 加 `.tbl-wrap` 横向滚动；
      ② 计划明细表 6 列 nowrap 把**整个 `.review-page` 撑到 788px**（右栏展开时可视 478px）→ 同样加 `.tbl-wrap`；
      修后整页与两个卡片均 `scrollWidth == clientWidth`，无「无滚动容器却溢出」的元素

**Phase 1 遗留（已随 Phase 2 交付）**

- [x] 板块排名中**高亮持仓所在行业**：`review_stock_daily.industry` 提供行业 → `/review` 页把个股行业作为
      `highlightIndustries` 传给 `MarketReviewPanel`

## 4. 风险与前置依赖

- **前置依赖**：通达信写入的 `trade_stock_daily`、`review_index_daily`、`trade_stock_minute`，以及 `trade_stock.industry`、`plan_review`（55）、`db_pool`（19）。
- **风险等级**：中
- **主要风险**：
  1. **历史分时不可回补**（Phase 2 的硬限制）→ 只能从上线日积累，页面必须标注
  2. **行业口径漂移**：`trade_stock.industry` 是当前东财分类，长周期回溯成分会变 → 页面标注口径
  3. **涨停自算 ≠ 交易所口径**：ST 5%/北交所 30% 已特判，但新股上市首日、退市整理期等仍会有偏差 → 标注"自算口径"
  4. **全市场聚合性能**：单日 6889 行 + 5 日区间约 3.4 万行；须**一次区间拉取再分组**，禁止逐日全表扫
  5. LLM 叙述可能"编数字" → prompt 硬约束 + 数字全部来自 metrics，叙述与 metrics 分列显示
- **缓解措施**：查询函数可注入（纯函数化）；子项独立降级；阈值常量集中可配
- **预计工作量**：Phase 1 ≈ 2.5 人天（服务 1 / API+任务 0.5 / 前端 0.5 / 测试与实测 0.5）；Phase 2 ≈ 3 人天

## 5. 实现锚点

- 服务（Phase 1 大盘板块）：`client/services/market_review.py`
- 服务（Phase 2 个股）：`client/services/stock_review.py`
- LLM 叙述：`client/services/llm_client.py`（共享薄封装：读 settings.yaml + httpx 直连 + content/reasoning_content 兜底；**任何失败返回空串**）
- 建表：`Mysql/QTrader.sql` + `client/services/local_db.py`
- API：`client/app/review_api.py` + `server.py` 注册
- 任务：`client/services/task_registry.py::_fn_plan_review`
- 前端：`client/ui/src/pages/ReviewPage.vue` + `client/ui/src/components/reviews/MarketReviewPanel.vue` + `client/ui/src/api/reviews.ts` + `types`
- 测试：`tests/test_market_review.py`（56）+ `tests/test_stock_review.py`（39）

## 6. 兼容性影响

- **新增**：`market_review` / `stock_review` / `llm_client` 三个服务、3 张新表、5 个新端点（`/review/market{,/run,/dates}`、`/review/stocks{,/run}`）、`/review` 页顶部与个股区
- **不改动**：`plan_review.py` 现有函数签名与 `plan_reviews` 表（55-SPEC 契约保持）；`review_plan` 被 Phase 2 复用为个股层字段
- **弃用**：无（55-SPEC 的四态明细保留，视觉降级到市场/板块/个股之下）

## 7. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-09-24 | 初稿：诊断 55-SPEC 实为"计划合规审计"；确立三层重构与"数字规则化 / 叙述 LLM 化"口径；勘察实测三条硬约束（在线扫描不可回溯、历史分时不可靠、全市场日K可回溯 904 日）；拆 Phase 1（大盘+板块）/ Phase 2（个股日K×分时） | 用户反馈："当前的计划复盘对我完全没有帮助" |
| 2026-09-24 | **Phase 1 落地**：`market_review.py` + `review_index_daily`/`review_market_daily` + 3 端点 + `/review` 顶部 `MarketReviewPanel` + LLM 叙述层 + 任务串接。落地中修掉**两个真实的指数基准缺陷**（只落当天 → `change_pct` 退化 0.00% 把普涨日误判成"指数失真"；JOIN 取"表内最近更早一天"遇空洞算错基准，09-23 曾显示 +0.63% 真实 -0.39%） | 56 例测试；实测 09-18 普涨 / 09-23 普跌 |
| 2026-09-24 | **Phase 2 落地**：`stock_review.py`（日K侧/分时侧 metrics + 结合矩阵 + 关键价位）+ `review_stock_daily`（补 `stock_name`/`industry`/`pattern_reason` 列）+ `/review/stocks{,/run}` + 任务串接（`stocks_reviewed`）。**更正 §0.1 约束 2**：历史分时实测**可取**（回溯到 2026-04-01），但 `get_intraday_batch(date=)` 按 `now()` 过滤会静默回落 → 加"逐只按日校验 + 回退 `get_intraday_by_date`" | 39 例测试；实测 09-23 四只持仓 + 09-10 历史回补 |
| 2026-09-24 | **Phase 2 前端 + 浏览器验证**：`StockReviewCards.vue`（日K/分时/价位/pattern/verdict，17 例）+ `MarketReviewPanel` 加 `highlightIndustries`（+3 例，不传即 Phase 1 行为）+ `/review` 页接线（个股行业去重 → 板块榜高亮；「立即复盘」回显含个股并把**本次运行的 `warnings` 贴回页面状态**，因 GET 不返回 warnings）。**headed 真实浏览器验证**（真实后端非 mock）：定调/7 指数/10 行业行/4 张个股卡/4 条计划明细全部渲染，console 无 JS 异常。**顺带修掉两处真实排版缺陷**：板块表「成交额」列在右栏展开时被静默裁掉无滚动条；计划明细表把整页撑到 788px（可视 478px）→ 两处均加 `.tbl-wrap` 横向滚动。全量：vue-tsc 0 错误、vitest **54 文件 / 524 例**、pytest **1797 passed** | 前端 `vue-tsc`+vitest；Playwright headed 实测 |
