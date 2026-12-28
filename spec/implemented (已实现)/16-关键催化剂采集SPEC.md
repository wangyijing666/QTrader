# 关键催化剂采集 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / ai
- **更新于**：2026-11-15
- **负责人**：QTrader

> 参考实现：`本地参考资料（路径略）`（Qwen Max 联网搜索未来 6 个月催化剂事件 → MySQL）
>
> 本 spec 是 [05-行情数据与交易计划SPEC.md](<../archived (已归档)/deprecated (废弃)/05-行情数据与交易计划SPEC.md>) §18.3「AI 催化剂分析」的落地细化：用 LLM 联网搜索识别未来 6 个月对 A 股有重大影响的催化剂事件，**独立入库**，供 AI 市场判断与事件驱动分析使用。

---

## 现行采集契约（2026-11-15）

旧链路由模型搜索并直接生成日期，生产库抽查发现无 11 月议息会议却保存两条“11 月利率决议”，且同一 12 月决议有多个日期。未来事件存在也不能说明更新正常：最近一次成功运行是 10-19，之后三个周一无运行记录。以下契约取代本文旧版采集流程。

- 自动采集直接读取美联储议息会议日历、bauma CHINA 与 SEMICON China 主办方公开日程。窗口为北京时间今天至未来 180 天；日期按公告当地日期记载，多日展会用开幕日，FOMC 用公告当地决议日（标题标明美东日期；仅讨论策略的会议单独标记）。不以历史惯例推算排期，不以模型生成补缺。
- 只使用确切事件日期；没有官方排期的政策、解禁、IPO 等暂不保证覆盖。单条经人工核实的发布机构公告也可入库，保留原文。市场影响和分析提问为可选字段，不凭空填充。
- 保留旧模型记录供审计。生产查询及数据中心库存只计算带原文且未归档的记录。按来源更新未来排期：只有该来源成功解析后，才将同一来源本轮撤回或改期的旧记录归档；失败保留上次已核实记录并记明原因。
- 每个交易日周一 09:10；手动与定时复用同一任务及历史，数据中心展示采集范围、通过的来源数、处理条数及失败原因。没有事件和没有读到来源是两种结果。
- 验收：真实三来源均能读取；与原文逐项核对；连续运行不重复，同来源改期后旧条目退出查询，失败来源不动；生产 API 和数据中心不展示旧模型日期。
- 2026-11-15 生产回补：自动从[美联储议息日历](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)、[bauma CHINA](https://bauma-china.com/en/discover/)和[SEMICON China 2027](https://portal2027.semiconchina.org/home)读到 6 条；从[外交部公告](https://www.fmprc.gov.cn/wjdt_674879/wsrc_674883/202611/t20261113_12058548.shtml)及[美联储 11 月日历](https://www.federalreserve.gov/newsevents/2026-november.htm)另补 3 条。通过 `source_url` 记录原文，`retired_at` 标记撤回及改期。SEMICON 当前源是主办方 2027 届官网，下一届需确认新入口。

## 旧版设计与历史

以下是 2026-08-06 的历史设计与验收记录，来源、模型配置、生成流程和查询口径以顶部现行契约为准。

## 1. 背景 / 目标

AI 助手目前能回答"未来有什么重要事件"——但答案只覆盖 `trade_calendar_event` 里的**已排期经济数据**（百度财经日历：CPI/PPI/FOMC/非农等）。这些是"确定性公布日历"，缺少需要**分析判断**的催化剂：

- 业绩预告 / 年报 / 季报披露截止日期
- 政策窗口期（两会 / 政治局会议 / 中央经济工作会议 / 行业政策落地）
- 限售解禁高峰 / IPO 高峰
- 重大国际事件（美国大选 / 地缘冲突 / 贸易政策）

这些事件没有现成结构化数据源，需用 LLM 联网搜索 + 分析能力识别。参考代码已验证可行链路：

```
LLM 联网搜索（未来 180 天）→ 解析 JSON 事件数组
  → 为每个事件生成 AI 提问 prompt
  → 去重（标题归一化 + 日期 5 天窗口）→ 幂等写入 MySQL
```

本 spec 将参考代码**项目化适配**：LLM 通道改用项目 Agently 框架（`settings.yaml` 配置模型 + `web_search` Action 联网），存储按 [14-财经日历数据采集SPEC.md](../implemented%20(已实现)/14-财经日历数据采集SPEC.md) 决策独立建表，接入定时守护线程 + 手动触发 API + AI 工具。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 与参考代码的适配差异

| 参考代码（CASE-7） | 本项目适配 | 原因 |
|-------------------|-----------|------|
| Qwen Max + `enable_search` 内建联网 | **MiMo-V2.5 模型内置联网**（opencode zen/go，OpenAI 兼容 `/chat/completions` 传 `tools: [{type:"web_search"}]` + `webSearchEnabled: true`，服务端自动搜索、结果经 `message.annotations` 返回） | 催化剂采集走**独立模型源 `catalyst_model`**（settings.yaml，MiMo-V2.5 支持联网）；deepseek 场景回退 `web_search` Action |
| OpenAI SDK 直连 | `_call_llm` 读 settings.yaml `catalyst_model`（优先）/`model`，httpx 调 OpenAI 兼容 `/chat/completions` | 与 chat_api 同源（OpenAI 兼容协议）；deepseek 推理模型需 `thinking: {type:"disabled"}`，MiMo 需联网参数 |
| 复用 `trade_calendar_event`（source=`qwen_search`，含 `ai_prompt` 列） | **独立表 `trade_calendar_catalyst`** | 05 §18.3 / 14 spec 决策：催化剂含"预期影响/ai_prompt"等分析字段，不复用日历表（其 `impact`/`ai_prompt` 列已删） |
| 手动运行 | 定时守护线程（每周一 09:10）+ `POST /catalyst/collect` 手动触发 | 项目采集均接守护线程（参照财经日历/宏观） |
| 标题归一化去重（去 `/` 和空格） | 保留 + 日期 5 天窗口去重 | 同一逻辑，防止 LLM 反复生成近似事件 |
| importance 钳位 2~3 | 1~3，`high/medium/low` → 3/2/1 | 与日历表重要性语义一致 |

### 2.2 数据模型（MySQL `trade_calendar_catalyst`）

建表语句待入 `Mysql/QTrader.sql`：

```sql
CREATE TABLE IF NOT EXISTS trade_calendar_catalyst (
    id INT AUTO_INCREMENT PRIMARY KEY,
    event_date DATE NOT NULL,
    title VARCHAR(200) NOT NULL,
    category VARCHAR(30) NOT NULL DEFAULT 'policy',
    importance TINYINT NOT NULL DEFAULT 2,   -- 1低/2中/3高
    impact TEXT,                             -- 对 A 股市场的预期影响（LLM 生成，供 AI 引用）
    ai_prompt TEXT,                          -- 事件分析提问 prompt（LLM 生成，供 AI 深入分析该事件）
    source VARCHAR(20) NOT NULL DEFAULT 'llm_catalyst',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_catalyst_date_title (event_date, title),
    KEY idx_catalyst_date (event_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

**唯一键**：`(event_date, title)` —— 同一事件重复采集不产生重复行（幂等）。

**category 枚举**（催化剂事件类型，区别于日历表的经济数据分类）：

| category | 含义 |
|----------|------|
| `policy` | 政策会议/文件（两会/政治局/中央经济工作会议/行业政策） |
| `earnings` | 业绩预告/年报/季报披露截止 |
| `lockup` | 限售解禁高峰 |
| `ipo` | IPO 申购/上市高峰 |
| `economy` | 重要经济数据公布（与日历表互补，日历表已覆盖则不必生成） |
| `industry` | 行业事件（行业会议/展览/招标） |
| `international` | 国际事件（FOMC/美国大选/地缘冲突/贸易政策） |
| `other` | 兜底 |

### 2.3 采集流程（`CatalystCollector`）

`CatalystCollector.collect()` 五步：

**① 联网（多级真实源兜底，非模拟数据）** — `collect()` 按「模型轴 × 联网轴」降级：

- **模型轴**：MiMo（catalyst_model）→ deepseek（model）
- **联网轴**：MiMo 模型内建联网 → Tavily HTTP API → ddgs（短超时）

```
1. 配置了 catalyst_model(MiMo)：尝试 MiMo 联网采集，失败重试共 2 次（MiMo 服务不稳定，
   连续失败概率高，不无限重试）
2. 2 次失败 → 降级 deepseek + _tavily_search()（TAVILY_API_KEY 环境变量，
   api.tavily.com/search，专业搜索稳定）
3. Tavily 失败/无 key → 最后 deepseek + _search()（ddgs，独立线程 15s 短超时快速跳过）
4. 全部失败 → 返回空结果（不崩）
```

deepseek 场景的 `search_context` 由 Tavily / ddgs 提供（各取 top N）：
```
"未来6个月 A股 重大事件 政策会议 解禁 业绩预告 日历"
"2026年下半年 中国 重要经济政策 时间表"
```

**② 生成事件清单** — `_call_llm` 读 `catalyst_model`（MiMo，带联网）或 `model`（deepseek，带 `thinking: disabled`），OpenAI 兼容一次性请求（非 SSE），prompt 模板：

```
你是资深 A 股策略分析师。基于以下联网搜索结果 + 你的知识，
列出未来 6 个月（{start_date} ~ {end_date}）对 A 股市场有重大影响的催化剂事件，包括：
1. 重要经济数据公布   2. 央行政策会议/利率决议   3. 重要政治会议
4. 业绩预告/年报/季报披露截止   5. 重大行业政策窗口   6. 限售解禁/IPO 高峰
7. 国际事件（FOMC/美国大选/地缘冲突）

[联网搜索结果]
{search_context}

对每个事件严格输出 JSON 数组，元素格式：
{"date": "YYYY-MM-DD", "title": "事件名", "category": "policy|earnings|lockup|ipo|economy|industry|international|other",
 "importance": "high|medium|low", "impact": "对A股市场的预期影响（1-2句）"}
```

**③ 解析** — 从 LLM 输出提取 JSON 数组（容错 markdown 代码块/前后杂文：取首个 `[` 到末尾 `]`，`json.loads` 失败则返回空并记录），单条字段缺失丢弃。

**④ 生成事件提问 prompt** — 为事件批量生成 `ai_prompt`（每批 ≤ 20，二次模型请求）：传入 `[{date, title, country}]` 简表，让 LLM 为每个事件生成"分析该事件对 A 股影响"的提问 prompt，按标题映射回事件。

**⑤ 入库** — 去重 + 幂等写入：
- 归一化标题（去空格/斜杠/破折号/括号），与库中现有 `source='llm_catalyst'` 事件比较：**标题相同且日期相差 ≤5 天**视为重复，跳过；
- 其余 `INSERT ... ON DUPLICATE KEY UPDATE impact/importance/category/ai_prompt`。

### 2.4 调度与 API

```
GET  /api/local/market/catalyst?days_ahead=180&importance=   # 查询催化剂事件
POST /api/local/market/catalyst/collect                      # 手动触发采集（后台线程，防重入）
```

- **定时采集**（`task_scheduler.py`）：**交易日的周一 09:10** 触发 `catalyst` 任务，滚动更新未来 180 天。上一轮未结束时，任务中心拒绝重复启动。
- **查询**：默认返回未来 `days_ahead` 天事件，按 `importance DESC, event_date` 排序，返回含 `impact`/`ai_prompt`。
- **手动采集**：行情页调用任务中心的同一任务，返回是否成功启动，执行历史可在任务中心查看。所有采集尝试均未生成事件时，任务标记失败并保留最后一次尝试的原因。

### 2.5 AI 工具集成

注册 `get_catalyst_events`（`client/tools/market_tools.py`）：

| 参数 | 说明 |
|------|------|
| `days_ahead` | 未来天数，默认 180 |
| `importance` | high / medium / low 过滤，不传返回全部 |

`desc` 覆盖："获取 AI 分析识别的 A 股催化剂事件（业绩预告截止/政策会议/解禁高峰/国际事件等，含预期影响），适合回答未来几个月有什么可能影响市场的大事、哪些事件值得关注。"与 `get_calendar_events`（确定性排期数据）互补——催化剂是分析型事件清单。

### 2.6 已知边界 / 待验证点

- **联网多级降级**：联网顺序 = MiMo 模型内建联网（`tools: web_search` + `webSearchEnabled`）→ Tavily HTTP API（`TAVILY_API_KEY` 环境变量，`api.tavily.com/search`，**实测稳定主力**：deepseek+Tavily 27 事件/7 prompt、63s）→ ddgs（独立线程 15s 短超时快速跳过）。web_search Action（ddgs 引擎）仅作最后兜底（当前网络 DuckDuckGo 不可达，os error 10060）。
- **LLM 推理模型坑（真实验证发现）**：deepseek-v4-flash 是推理模型，`max_tokens` 是**总输出上限（含 reasoning）**。复杂事件生成任务会让模型思考很长，全部输出 token 被 `reasoning_content` 吃掉（实测 `reasoning_tokens: 3000/8000` 时 `finish_reason=length`、`content` 为空）。`_call_llm` **必须传 `thinking: {type: "disabled"}` 禁用思考**（实测 content 正常生成，`finish_reason=stop`），否则 collect 返回 generated=0。
- **MiMo 联网方式（流式修复，2026-08-06）**：MiMo-V2.5 经 opencode zen/go 联网（`tools: web_search` + `webSearchEnabled`）实测生效——返回 50 条 `url_citation`、真实行情数据（如 2026-08-05 上证 3878.43 点）。**必须用流式**（`stream: true`，SSE 解析见 `_request_sse`）：非流式联网请求会 content null（答案写入 reasoning）或超时（长 reasoning 实测单次 3~4 分钟，timeout 需 360s）。**关键修复**：content 空时**不回退拼接 reasoning**（思维链不是可用答案，`_parse_events` 提取不出 JSON），改返回空串触发 `_call_llm` 降级无联网重试（MiMo 无联网稳定，实测 14 事件 23s）。**多级降级仍保留**：MiMo 失败重试 2 次 → deepseek + Tavily → ddgs。
- **content 为 null 防护**：MiMo 联网时 content 可能为 null，`_call_llm` 用 `msg.get("content") or ""`（**不回退 reasoning**），content 空返回空串触发降级；`_parse_events`/`_parse_prompts` 对字段 None 值用 `str(x or "")` 防污染（避免 title 变 "None"）。`_generate_prompts` 的 briefs 用 `str(event_date)` 防 date 对象 `json.dumps` 失败。
- **LLM 结构化输出稳定性**：deepseek 输出 JSON 可能带 markdown 代码块或杂文，解析需容错；单条 `date` 非 `YYYY-MM-DD` 或 `title` 缺失则丢弃（参考代码 `datetime.strptime` 校验）。
- **事件准确性**：LLM 生成含幻觉风险，`importance`/`impact` 为模型判断，需抽查；去重窗口 5 天防近似事件堆积。
- **token 成本**：每周 1 次 + 每事件生成 prompt，单次约 2 轮模型请求，量级可控。
- **前端**：暂不设（催化剂服务 AI 问答，与宏观数据一致），Phase 2 如需可视化再评估。
- **与 `trade_calendar_event` 的关系**：日历表存确定性排期数据，催化剂表存分析型事件，**互不写入**；AI 回答"最近有什么大事"由 `get_calendar_events` 与 `get_catalyst_events` 共同支撑。

## 3. 验收标准

- [x] 采集：`collect()` 联网搜索 + LLM 生成未来 180 天催化剂事件，解析 JSON 数组，含 date/title/category/importance/impact。
- [x] 独立存储：写入 `trade_calendar_catalyst`，`(event_date, title)` 唯一键幂等，不写入 `trade_calendar_event`。
- [x] 去重：标题归一化 + 日期 ≤5 天窗口，重复事件跳过。
- [x] 事件提问 prompt：为事件批量生成 `ai_prompt`（每批 ≤20，COALESCE 更新，每轮采集天然补缺失）。
- [x] 定时：每周一 09:10 守护线程 + 防重入 + 本周已采跳过；手动 `POST /catalyst/collect` 后台触发。
- [x] 查询 API：`GET /catalyst` 按天数/重要性过滤，按重要性+日期排序，返回含 impact/ai_prompt。
- [x] AI 工具：`get_catalyst_events` 注册，可回答"未来几个月有什么可能影响市场的大事"。
- [x] 测试：`tests/test_catalyst_storage.py`（7 项）+ `tests/test_catalyst_collector.py`（14 项）mock LLM/web_search 的解析/去重/幂等/容错/编排用例，存量测试无回归（414 通过）。
- [x] 文档：本 spec、spec/README.md 索引、CLAUDE.md 进度表、tests/README.md 同步。

## 4. 实现锚点

- **参考代码**：`本地参考资料（路径略）` — `search_catalysts` / `_parse_json_array` / `generate_prompts` / `save_events` / `backfill_prompts`
- **采集器**：`client/services/catalyst_collector.py` — `CatalystCollector.collect` 串联联网搜索、事件生成与去重入库；`task_scheduler.py` 注册定时任务，`task_registry.py` 执行并记录历史。
- **LLM 通道**：`_call_llm` 读 `client/settings.yaml` — `catalyst_model`（opencode zen/go 的 MiMo-V2.5，`tools: web_search` + `webSearchEnabled` 联网，`enable_web` 参数控制）/ `model`（deepseek，`thinking: disabled`）；联网搜索：`_tavily_search`（`TAVILY_API_KEY` 环境变量，`api.tavily.com/search`）/ `_search`（ddgs 短超时兜底）
- **存储**：`client/services/catalyst_storage.py` — `save_catalyst_events` / `fetch_catalyst_existing`（去重用）/ `query_catalyst_events` / `_ensure_table`
- **API**：`client/app/market_api.py` — `catalyst_events`（GET /catalyst）/ `catalyst_collect`（POST /catalyst/collect）
- **AI 工具**：`client/tools/market_tools.py` — `get_catalyst_events`（TOOLS 注册）
- **建表**：`Mysql/QTrader.sql` → `trade_calendar_catalyst`
- **注册**：`client/app/server.py` — 启动时 `start_catalyst_collector`
- **测试**：`tests/test_catalyst_storage.py`（7 项）/ `tests/test_catalyst_collector.py`（14 项）

## 5. 兼容性影响

- **新增**：1 张表 + 2 个路由 + 1 个 AI 工具 + 1 个守护线程，无既有行为变化。
- **不触碰** `trade_calendar_event` 及其采集链路（AkShare 百度财经日历、每日 09:00、`get_calendar_events`）。
- **AI 行为**：新增 `get_catalyst_events` 工具，AI 回答"未来重大事件"类问题时多一个数据源；与 `get_calendar_events` 由 LLM 按需选用。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|------|---------|------|
| 2026-08-06 | 初版：基于参考代码（LLM 联网搜索催化剂）生成落地 spec，适配 Agently + web_search、独立表 `trade_calendar_catalyst`（符合 14 spec 决策）、周更调度 + 手动 API + AI 工具 | 05 spec §18.3 / CASE-7 |
| 2026-08-06 | 实现落地：`catalyst_storage`（幂等写入/查询过滤/惰性建表）+ `catalyst_collector`（LLM 经 OpenAI 兼容 /chat/completions 调用 + web_search 联网、JSON 解析容错、标题归一化+5天窗口去重、collect 编排、搜索失败降级、每周一 09:10 守护线程）；`get_catalyst_events` AI 工具注册；`/catalyst`（查询）/`/catalyst/collect`（采集）路由；server.py 注册定时线程；QTrader.sql 建表 `trade_calendar_catalyst`；后端 21 项新增测试全绿（414 通过，无回归） | 05 spec §18.3 |
| 2026-08-06 | MiMo-V2.5 模型源接入：settings.yaml 新增 `catalyst_model`（opencode zen/go，真实 token 走环境变量 `CATALYST_API_KEY`，settings.yaml 已 gitignore）；`_call_llm` 优先读 catalyst_model 并传 `tools: web_search`+`webSearchEnabled` 联网（实测生效，50 条 citation）；MiMo 场景跳过 `web_search` Action（ddgs 网络不通会逐个引擎超时拖慢）；content null 回退 reasoning、None 防护、collect 捕获生成异常；ai_prompt 生成改 `enable_web=False`（纯文本任务无需联网） | 本 spec §2.1 / §2.6 |
| 2026-08-06 | 联网多级降级重构（MiMo 不稳定应对）：`collect()` 改为「模型轴（MiMo→deepseek）× 联网轴（MiMo 内建→Tavily→ddgs）」——MiMo 联网失败重试 2 次后自动降级 deepseek + `_tavily_search()`（`TAVILY_API_KEY` 环境变量，`api.tavily.com/search`，实测 27 事件/7 prompt/63s 稳定）；Tavily 再失败用 `_search()`（ddgs 独立线程 15s 短超时兜底）。`_call_llm` 加 `use_mimo` 参数区分模型源；新增 `_has_mimo`/`_get_model_cfg`/`_try_collect`；测试新增 tavily/ddgs 降级用例（后端 427 用例，415 通过） | 本 spec §2.3 / §2.6 |
| 2026-08-06 | MiMo 联网改**流式**（根因定位）：MiMo 模型本身稳定（无联网 3/3 全成功 2-3s），不稳定来自联网**非流式**请求 content null/超时。`_call_llm` 联网改 `stream: true` + `_request_sse`（SSE 解析），timeout 180→360s（长 reasoning 单次 3~4 分钟）；**移除 reasoning 回退**（思维链非可用答案，拼接后 `_parse_events` 提取不出 JSON，导致联网被误判成功实际空事件）——content 空直接触发降级无联网重试（MiMo 无联网稳定，实测 14 事件 23s）。验证：MiMo 流式联网 collect 第 1 次成功，generated 14/saved 14 | 本 spec §2.6 |
| 2026-08-06 | 数据可信优先：**去掉 MiMo 无联网兜底**——无实时搜索支撑的催化剂事件是模型猜测不可信；MiMo 联网 content 空/异常不再降级无联网，由 collect() 走外部搜索。同时 `_try_collect` 增加"搜索无结果不生成"：tavily/ddgs 搜索失败或无结果时直接返回空，杜绝 deepseek 用空 context 无联网生成。所有事件必须有实时信息支撑，全部联网失败返回空结果 | 本 spec §2.3 / §2.6 |
| 2026-08-06 | AI 对话"date 类型序列化失败"修复：`query_catalyst_events` 返回的 `event_date` 是 MySQL date 对象，chat_api 工具结果 `json.dumps`（无 default）无法序列化致接口报错——`event_date` 转 str（`str()`），chat_api 工具结果序列化加 `default=str` 防御（覆盖所有工具） | 本 spec §2.4 / 14 spec §2.7 |
