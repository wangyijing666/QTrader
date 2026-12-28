# 新闻事件抽取与个股情绪聚合 SPEC

- **状态**：implemented
- **领域（feature-domain）**：news / ai-agent
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §10（P1）

## 1. 背景 / 目标

`trade_stock_news` 已有 **149,920 条 / 6,480 只股票**，但**只有"一条新闻一条情绪"**（LLM 分析过的行才有 `sentiment_score`）：

| 实测现实 | 影响 |
|---|---|
| `sentiment` 分布：neutral **114,253** / positive 22,810 / negative 12,857 | **仅约 24% 有明显情绪**，其余是关键词打标的中性 |
| `sentiment_score ∈ [-1, 1]`，全表均值 0.066 | 单条新闻分数噪声大 |
| 无结构化**事件**（回购/减持/中标/立案…） | 无法回答"这周哪些票有减持、哪些中标" |

参考项目有新闻事件抽取 + 情绪聚合。本 spec 落同一目标：
**规则化事件抽取**（可测、零成本、可解释）+ **按个股/窗口聚合**，并**如实暴露覆盖率**（不假装每条新闻都被分析过）。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 服务 `client/services/news_events.py`

```python
extract_events(text: str) -> list[dict]                     # 纯函数
stock_sentiment(code: str, days: int = 7, query_fn=None) -> dict
sentiment_ranking(days: int = 7, top_n: int = 10, min_news: int = 3, query_fn=None) -> dict
```

**`extract_events(text)`**：规则抽取（**不调用 LLM**）
- 事件表 `EVENT_RULES`：`(规范 type, 中文 label, 方向, 关键词元组)`
  - 利好：`earnings_up`(业绩预增/净利润增长/扭亏)、`buyback`(回购)、`increase_holding`(增持)、
    `win_bid`(中标/中标通知)、`contract`(签订/签署/合同)、`approval`(获批/批准/注册批件)、
    `dividend`(分红/派息)、`restructure`(重组/并购/收购)、`cooperation`(战略合作)
  - 利空：`earnings_down`(业绩预亏/净利润下降/亏损)、`reduce_holding`(减持)、`pledge`(质押)、
    `lawsuit`(诉讼/仲裁)、`penalty`(处罚/罚款)、`violation`(违规/立案/调查)、`inquiry`(问询/关注函)、
    `delisting_risk`(退市风险/暂停上市)、`goodwill`(商誉减值)、`unlock`(解禁)、`suspension`(停牌)、
    `terminate`(终止/取消)
- 输出 `{"type","label","direction","evidence","numbers":{"amount_yi":…,"pct":…}}`
  - `direction ∈ positive | negative`
  - `evidence` = 命中的原文短语（可解释性）
  - **金额归一化**：`万元/万` → `amount_yi = 值/10000`；`亿元/亿` → `amount_yi = 值`
  - **百分比**：取文本中第一个 `x%`（排除紧跟"股"的持股比例歧义时仍保留，但标注）
  - 同一 type 只出一次（按首次命中）；无命中 → `[]`
- 纯函数、无 IO、不抛（`text` 为空/None → `[]`）

**`stock_sentiment(code, days)`**：
```json
{"stock_code","stock_name","days","window_start",
 "news_count":12,"positive":3,"negative":2,"neutral":7,
 "analyzed":5,"analyzed_ratio":0.42,
 "avg_score":0.18,"score":0.18,"basis":"llm_analyzed",
 "label":"slightly_bullish",
 "important":2,
 "event_counts":{"reduce_holding":2,"win_bid":1},
 "events_by_direction":{"positive":1,"negative":2},
 "top_events":[{"type","label","direction","title","published_at"}]}
```
- **`basis` 二选一，必须诚实**：
  - `llm_analyzed`：窗口内**有 `sentiment_score`** 的新闻 ≥ `MIN_ANALYZED`(3) → `score = mean(sentiment_score)`
  - `rule_events`：不足 → `score = (positive_events - negative_events) / max(total_events, 1)`
  - 两者都没有（无新闻/无事件）→ `score = 0.0`、`basis="insufficient_data"`
- `label` 阈值：`≥0.3 bullish`／`≥0.1 slightly_bullish`／`≤-0.3 bearish`／`≤-0.1 slightly_bearish`／其余 `neutral`
- `top_events` 最多 5 条（按 `is_important` 优先、时间倒序）；无新闻 → `news_count=0` 且不报错

**`sentiment_ranking(days, top_n, min_news)`**：
- 窗口内有新闻的股票按 `score` 排序，**只保留 `news_count ≥ min_news`**（防止"1 条新闻定生死"）
- 输出 `{"days","min_news","bullish":[…],"bearish":[…],"counted":N,"skipped":M}`
- `skipped` = 因新闻数不足被排除的股票数（**如实暴露**）

### 2.2 API `client/app/news_event_api.py`（prefix `/api/local/news`）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/local/news/sentiment?code=&days=` | 个股情绪聚合（`code` 缺省 → 榜单） |
| GET | `/api/local/news/events?code=&days=` | 个股事件列表（抽自标题+摘要） |
| GET | `/api/local/news/ranking?days=&top_n=` | 情绪榜单（多/空两侧） |

- 与既有 `GET /api/local/market/news`（个股新闻列表）**不冲突**：本组是**聚合/结构化**视角
- 缺 `code` 且未要榜单 → 400

### 2.3 不做的事（明确边界）

- **不新增 AI Action**：现有 31 个工具已能取新闻；本 spec 只提供聚合视图（spec 48 已确立"不轻易动工具计数契约"的先例）
  > 更新（2026-09-24）：本 spec 的聚合视图已由 **62-AI工具集扩展SPEC** 暴露为 AI 工具 `get_news_sentiment`（31 → 36，含情绪/事件/榜单三视图，保留 `basis` 与 `analyzed_ratio` 口径字段）。当时的"不新增"只约束本 spec 自身的落地范围。
- **前端入口**：与 spec 52（Brinson 归因）、spec 55（复盘列表）**合并到一个"前端收口"批次**统一交付，避免零散入口

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `extract_events`：利好/利空/中性各自命中正确；同义关键词归一到同一 `type`；同 type 只出一次
- [x] 金额归一化：`3.5亿元 → 3.5`、`8000万元 → 0.8`；百分比抽取正确
- [x] `evidence` 为原文短语（可解释）；空/None 文本返回 `[]` 且不抛
- [x] `stock_sentiment`：`basis` 三态正确（llm_analyzed / rule_events / insufficient_data）
- [x] `label` 阈值边界（0.3/0.1/-0.1/-0.3）逐个测
- [x] `analyzed_ratio` 如实反映 LLM 覆盖比例（**不掩盖仅 24% 被分析**）
- [x] `sentiment_ranking`：`min_news` 门槛生效、`skipped` 计数正确、多空两侧不重叠
- [x] 无新闻/无事件的股票：`news_count=0`、`score=0.0`、不报错
- [x] API 三端点 200 + 结构；缺 `code` 的个股端点 400
- [x] 真实环境实测：6,480 只覆盖、聚合耗时 < 3s
- [x] 文档已同步（spec 索引 + 报告 §10 状态）

## 4. 风险与前置依赖

- **前置依赖**：`trade_stock_news`（09-02）、`db_pool`
- **风险等级**：低
- **主要风险**：① 规则词表必然漏召（新措辞）→ 输出 `evidence` 让人可核对，`type` 只做粗分类；② 金额/百分比抽取歧义（如"持股 5%"vs"增长 5%"）→ 只取首个百分比并标注，不做推断；③ 情绪分基数小（仅 24% 被分析）→ `basis` + `analyzed_ratio` 强制暴露，`min_news` 门槛防单条决定
- **缓解措施**：纯函数可注入查询；真实库冒烟
- **预计工作量**：1.5 人天

## 5. 实现锚点

- 实现：`client/services/news_events.py`（`extract_events` / `stock_sentiment` / `sentiment_ranking` / `stock_events` / `EVENT_RULES`）
- API：`client/app/news_event_api.py`（3 端点）+ `server.py` 注册
- 测试：`tests/test_news_events.py`（39 例，含 `create_app` 接线断言）

### 实测证据（2026-09-23，真实库 149,920 条 / 6,480 只）

| 项 | 数值 |
|---|---|
| 个股情绪（600519.SH，7 日） | 新闻 14 条（正 5 / 负 3 / 中 6）｜score 0.1429 `slightly_bullish`｜`basis=llm_analyzed`｜LLM 覆盖 **100%**｜事件 `{contract:5, violation:1, dividend:1}`｜**16ms** |
| 个股情绪（000001.SZ，7 日） | 新闻 6 条（全中性）｜score 0.0 `neutral`｜0ms |
| 事件列表（000001.SZ，14 日） | 1 条：`分红派息/positive`「拟实施中期分红 派发现金 48.32 亿元」 |
| 情绪榜单（7 日，min_news=3） | **188ms**｜计入 **804** 只｜门槛排除 **1401** 只｜看多榜首 沃格光电 +1.00(4条)｜看空榜首 深水海纳 -1.00(3条) |

### 实测发现的召回缺口（已修）

最近的非中性新闻**大量是「XX 在 YY 的 H 股好仓比例下降 0.77%」**这类**外资行股权变动**，
原词表完全漏召（抽不出任何事件）。已补 `stake_up`（好仓比例上升/持股比例上升/举牌/增持至）
与 `stake_down`（好仓比例下降/持股比例下降/淡仓比例上升）两类，并补回归测试；
复验真实标题现已正确抽出「股权减持(negative) pct=0.77」。

### 如实暴露的局限（写进输出与 note）

- 全库仅 **约 24%** 的新闻有明显情绪（neutral 114,253 / positive 22,810 / negative 12,857）
  → `analyzed_ratio` + `basis` 强制暴露"这个分数是基于 5 条已分析行还是规则事件"；
- LLM 分析给出的分数多为 ±1.00（粒度粗）→ 榜单满分为 1.00 属正常，非 bug；
- 规则抽取必然漏召新措辞 → 输出 `evidence` 原文片段供人工核对，`type` 只做粗分类。

- 实现：`client/services/news_events.py`（`extract_events` / `stock_sentiment` / `sentiment_ranking` / `EVENT_RULES`）
- API：`client/app/news_event_api.py` + `server.py` 注册
- 测试：`tests/test_news_events.py`

## 6. 兼容性影响

- **新增**：`client.services.news_events`、`/api/local/news/{sentiment,events,ranking}`
- **不改动**：`/api/local/market/news`（列表）、`news_analyzer`（LLM 精析）、`news_storage`
- **前端**：与 spec 52 / 55 合并到"前端收口"批次
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §10；规则化抽取不用 LLM，并如实暴露 LLM 分析覆盖率仅约 24%） | - |
