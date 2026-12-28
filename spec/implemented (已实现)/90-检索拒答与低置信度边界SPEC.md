# 检索拒答与低置信度边界 SPEC

- **状态**：implemented
- **领域**：ai-agent
- **更新于**：2026-10-18
- **负责人**：QTrader

## 1. 背景 / 目标

RAG 落地（spec 89）以后，**最大的失败模式不是「检索不到」，而是「检索不到却硬编一个答案」**。顶层模型拿到 `items=[]` 时不会自动说"不知道"，它倾向于用参数化记忆补一段看似合理的话——研报知识库的引用溯源（`source.url`）在这种情况下反而成了幻觉的背书，比不接 RAG 更危险。

简历 / 清单第二章 2.3 的硬要求有两条：**检索失败要有 fallback；低置信度要拒答而不是硬编**（宁可说不知道）。这两类行为不能只靠 prompt 提醒，必须落成**可测的代码契约 + 评测断言**，否则无法证明"确实没编"。

本 spec 目标：

1. 把「结果为空 / 低置信度」的处置**写死成一条顺序确定的决策链**（放宽重检 → 仍低则拒答），不留下"模型自己看着办"的空间；
2. 让拒答成为**返回值里的一等状态**（`verdict=abstain`），工具层、API、前端三处都能如实透传；
3. 用 **spec 89 的 300 条 QA 评测集反推阈值**，并测出**拒答准确率 / 误拒率**真值（不允许拍脑袋定阈值）；
4. 把拒答接入 spec 93 的评测断言维度，形成跨 spec 的一致性闭环。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 决策链（顺序与条件写死）

入口签名（spec 89 的检索结果 → 本模块判定 → spec 89 的结果契约）：

```python
# client/services/rag/abstention.py
def decide(evidence: dict, cfg: AbstentionConfig) -> Verdict: ...
```

`evidence` = spec 89 的检索返回（`{"ok", "verdict", "items", "trace"}`），`items[i]` 含 `rerank_score`。**判定顺序固定为四步，不得调换**：

| 步 | 条件 | 动作 |
|---|---|---|
| ① | `items == []` 或 `top1.rerank_score < cfg.t_low` | 进入 ②「放宽重检」 |
| ② | 放宽重检（见 §2.3） | 用放宽后的 query / 门槛 / 时间窗**重跑一次检索**；`relax_rounds=0` 时直接跳到 ③ |
| ③ | 重检后 `items == []` 或 `top1.rerank_score < cfg.t_floor` | **拒答**：`verdict=abstain` |
| ④ | 重检后 `top1.rerank_score >= cfg.t_floor` | **作答**：`verdict=answer` |

**核心不变量（写死，不得改动）**：

- **`top1.rerank_score >= cfg.t_low` 的首次检索结果直接进入 ④ 作答**，不触发放宽重检（避免"答得出来的也被重检搅乱"）；
- **拒答时 `t_floor` 是绝对下限**：`relaxed_min_score`（放宽门槛）**不得低于** `t_floor`，即放宽只允许把门槛降**到** `t_floor` 为止；
- **`verdict=abstain` 时 `items` 必须为 `[]`**：宁可丢掉候选片段，也不把低分片段交给模型"自己看着办"；
- **拒答时绝不生成任何新文本**：`note` 是固定常量（§2.4），除 `note` 外不得写入任何自然语言内容；
- 判定过程**纯函数、无 IO**：放宽重检的检索调用由调用方（`retriever`）注入，`decide` 本身只做条件判定，便于单测。

### 2.2 阈值配置（可配 + 护栏；默认值必须由评测反推）

`client/settings.yaml` 新增段（位置：与既有顶层段并列，`model` 段语义不变）：

```yaml
rag:
  abstention:
    enabled: true              # 默认 true：拒答是本 spec 的交付要求，关掉即回退旧行为
    t_low: 0.96                # 定稿（二维扫描 765 格点最优点）
    t_floor: 0.95              # 定稿（本决策链的 binding 约束，见报告 §3.3）
    relax_rounds: 1            # 最多放宽重检次数，硬上限 2
    relax_min_score_step: 0.10 # 每次放宽下调的门槛幅度
```

> **定稿值来源**：`docs/2026-10-17-RAG拒答实测报告.md` 的二维扫描表
> （拒答准确率 **1.0000** / 误拒率 **0.0296**，两项达标）。
> 初稿这里写的 `0.55 / 0.35 / 0.05` 只是扫描的候选区间，**不作数**。

**阈值定值纪律（本 spec 的验收项，不是建议）**：

- `t_low` / `t_floor` 的**默认值必须由 spec 89 的 300 条 QA 评测集反推**：在 `should_abstain` 子集与正例子集上扫描阈值，取**拒答准确率 ≥ 0.95 前提下误拒率最低**的取值，扫描结果落盘进 §3 要求的实测报告；
- 上表 `0.55 / 0.35` **只是扫描的候选初值区间，不作数**，定稿值以报告中的扫描表为准，并在 §7 变更记录追加一行；
- **禁止在未跑评测的情况下改这两个值的语义**（可以调数字，但每次调整必须在报告里附新的扫描表）。

护栏（`load_abstention_config()` 必须实现，越界即夹取 + 打 warning，**不抛异常**——对齐 `client/app/chat_budget.py:38-55` 的 `_parse_int` 降级风格）：

| 项 | 约束 | 越界行为 |
|---|---|---|
| `t_low` | `0.0 < t_low <= 1.0` | 夹到 `[0.01, 1.0]` |
| `t_floor` | `0.0 <= t_floor < t_low` | **夹到 `min(t_floor, t_low - 0.01)`**，并 warning |
| `relax_rounds` | 整数 `0..2` | 夹到 `[0, 2]`，warning |
| `relax_min_score_step` | `0.0 < step <= 0.2` | 夹到 `[0.001, 0.2]`，warning |
| `enabled` | 布尔；缺失/非法 → `true` | 回落 `true` |

`t_floor` 必须严格小于 `t_low`：**放宽容忍的下限高于触发条件时，决策链会退化成"要么直接作答、要么永远拒答"**，这是必须被护栏挡住的配置错误。

### 2.3 放宽重检（relax）契约

```python
def relax_queries(query: str, stock_code: str | None, cfg: AbstentionConfig) -> list[RelaxAttempt]
```

`RelaxAttempt` = `{"query": str, "min_score": float, "date_from": str | None, "strategy": str}`，`strategy ∈ {"strip_stopwords", "extract_entities", "lower_threshold", "widen_window"}`（**实现取生效项的 `+` 连接**，见 §7 变更记录 2026-10-18 一行）。**四个策略在同一次放宽中全部生效**，产出一个 `RelaxAttempt`（不是四次串行检索）：

| 策略 | 行为 | 复用既有实现 |
|---|---|---|
| `strip_stopwords` | jieba 分词后剔除停用词与疑问词（"请问/怎么/如何/是什么/吗"），保留实词 | spec 89 的查询预处理 |
| `extract_entities` | 抽取 6 位股票代码 + 语料词表内的公司名/行业名，命中即作为独立检索词；代码用 `client/tools/deps.py:73 normalize_code` 归一为 `600519.SH` | `normalize_code` |
| `lower_threshold` | `min_score = max(t_floor, cfg.t_low - step × 放宽轮次)`，**不得低于 `t_floor`** | 本 spec |
| `widen_window` | `date_from` 向前扩展（默认 3 个月/轮，实现时按语料 `published_at` 分布取分位数定稿） | spec 89 的时间过滤参数 |

放宽后的候选词**去重且不为空**；若放宽后 query 与原始 query 等价（实体与实词均未变化），则跳过本次检索直接判定 `abstain`——**不为等价查询浪费一次检索**。

### 2.4 返回契约（只增不改，兼容 spec 89）

`decide` 的返回值与 `search_research_kb` 的返回值**同一形状**，在 spec 89 契约上**只增字段**：

```python
Verdict = {
  "ok": True,
  "verdict": "answer" | "abstain",   # 唯一权威状态位（spec 89 已预留该字段）
  "items": [ ... ],                  # abstain → 必为 []
  "note": str,                       # abstain → 固定 "未找到足够依据，拒绝作答"；answer → ""
  "reason": str,                     # abstain 必填；answer → 省略或 ""
  "best_score": float | None,        # 参与判定的最高 rerank_score；无候选 → None
  "relaxed": bool,                   # 本结果是否来自放宽重检
  "trace": { ... },                  # 沿用 spec 89 的 trace，另加 "abstain" 子块
}
```

- `reason` **取值闭集**（不得自造）：`empty_results`（首次为空且放宽后仍空）、`below_low`（首次低分、放宽后仍未达 `t_floor`）、`below_floor`（重检分数低于 `t_floor`）、`config_disabled`（`enabled=false` 时不产生该值，仅在调用方强制判定时出现）；
- `answer` 时 `items` 必须非空，且 `best_score == max(items[].rerank_score)`；
- `abstain` 时 `trace.abstain` = `{"t_low", "t_floor", "relax_rounds_used", "attempts": [{"strategy", "query", "top1"}...]}`——**面试可解释性**：能说清"放宽做了什么、为什么还是拒答"；
- **删字段即破坏契约**：spec 89 已定义的 `ok` / `verdict` / `items` / `trace` 一个都不许删或改名；`items[]` 的元素结构（`chunk_id` / `text` / `score` / `rerank_score` / `source`）不变。

`rerank_score` 的量纲契约：**必须归一化到 `[0, 1]`**（`NoOpReranker` 也须归一，见 spec 89 的 `reranker` 抽象）。若某 provider 返回未归一分数，本模块**不做二次归一**，直接按 `t_low` 判定并在 `trace.abstain` 记 `score_scale_warning=true`——**不猜测量纲**。

### 2.5 工具层契约

`client/tools/knowledge_tools.py::search_research_kb`：

- 返回值**如实回传** `verdict` / `note` / `reason` / `best_score`；`abstain` 时 `items=[]` 且**不得追加任何解释性正文**；
- 函数体内**不得出现任何硬编答案分支**（不存在"查不到就返回某某默认文案/默认股票列表"的路径）；`abstain` 的 `note` 只能是 §2.4 的固定常量；
- `note` 必须原样进入工具返回体（模型据此说"没找到"），**不得改写成更委婉或更断言的措辞**；
- 工具自身的异常（embedding 不可用 / 检索抛错）**不得转化为 `abstain`**：这类是 `{ok: False, error: ...}`（spec 89 契约），与"检索到了但没依据"是**两种不同语义**，不许混淆。

`client/prompts/skills/charles-data/SKILL.md` 的「约束 → 必须遵守」补一条（现有约束见该文件 `:29-32`）：

> - 检索知识库（`search_research_kb`）返回 `verdict=abstain` 时，**直说"未找到依据"，不得推测、不得用常识补齐**；`items` 为空就是没有依据。

并在 `tools:` 前置声明与「与 Action 的配合」中同步 `search_research_kb`（spec 89 负责注册工具名，本 spec 负责补这条约束句）。

### 2.6 API / 前端契约

- `POST /api/local/kb/search`（spec 89）**透传** `abstain` 状态：HTTP 仍为 `200`，`ok=true`，`verdict=abstain`——**拒答不是错误**，不得返回 4xx/5xx，也不得返回 `ok=false`；
- `client/ui/src/pages/KnowledgePage.vue` 新增拒答态渲染：
  - `verdict === "abstain"` → 显示**「未找到依据」**空状态卡片，附 `note` 与「已尝试放宽检索」提示（依据 `relaxed` / `trace.abstain.relax_rounds_used`）；
  - **不得显示为空白、不得显示为红色错误态、不得显示任何片段卡片**；
  - `ok === false`（检索故障）才走错误态，与拒答态**视觉上必须可区分**（不同文案 + 不同样式类）；
  - `items` 为 `null` / `[]` / `undefined` 时**不崩溃**（对齐 `spec/governance (治理)/前端测试治理SPEC.md` 的空数据边界要求）；
  - 拒答态**不显示「重建索引」引导之外的操作按钮**（不允许用户"再点一次假装有结果"）。

### 2.7 跨 spec 一致性（必写进契约的联动）

1. **spec 93（评测 harness）** 必须把拒答作为**断言维度之一**：`cases/agent_cases.json` 的 `expect.should_abstain` 与 host 侧确定性断言 `abstain_matches`（实际 `verdict` 与期望一致；`should_abstain=true` 时断言**回答文本中不出现 `source` 之外的具体数字/结论**）；
2. **spec 89** 的评测 runner 复用本模块的 `decide`，不得在 runner 里另写一份阈值判断（**单一真源**）；
3. **spec 59 / `client/app/chat_budget.py`**：拒答的 `note` 计入工具结果字符预算，但**不受截断影响**（`note` 为 20 字以内常量，不得被 `tool_result_limit()` 裁掉）。
4. **降级立场对齐**：本模块所有失败路径（配置非法、检索抛错、`rerank_score` 缺失）一律**降级为"不拒答、返回原检索结果"或"拒答"二者之一，绝不抛异常**——对齐 `client/services/llm_client.py:7-8` 的「任何失败都降级、绝不抛」与 `client/app/chat_budget.py:15` 的「永不抛异常」。具体分支：
   - `enabled=false` → 完全不介入，返回 spec 89 原样结果（**默认回退路径**）；
   - `rerank_score` 字段缺失 → 视为 `None` 并触发低分分支（**宁可拒答，不给未评分结果开绿灯**），`trace.abstain.missing_score=true`；
   - **重排降级为 NoOp**（`trace.reranker == "noop"`）→ 此时 `rerank_score` 实际是 RRF 融合分
     （量级 0.016~0.033），与 `[0,1]` 量纲**不可比** → **跳过基于分数的门禁**，
     只保留「空召回即拒答」，并记 `trace.abstain.scale_mismatch=true`。
     否则一次重排额度耗尽 = 一次「**全面拒答**」的线上故障（2026-10-17 真实发生过，见实测报告 §5）。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `client/services/rag/abstention.py::decide` 与 `relax_queries` / `load_abstention_config` 存在，签名与 §2.1 / §2.3 一致；决策链四步顺序有测试锁定（`tests/test_rag_abstention.py`）
- [x] 阈值来自评测数据而非拍脑袋：`docs/2026-10-17-RAG拒答实测报告.md` 含**二维**阈值扫描表 + `data_version` + 可复现命令，且 `settings.yaml` 默认值与 `abstain_sweep.json` 的 `chosen` 一致（`tests/test_rag_abstention.py::TestThresholdsComeFromReport` 断言逐字段相等）
- [x] 配置护栏生效：`t_floor >= t_low` 被夹取、`relax_rounds` 超 2 被夹取、非法/缺失值回落，且**均不抛异常**（`tests/test_rag_abstention.py`）
- [x] 四态全覆盖：空结果 → `abstain`；低分 → `abstain`；低分但放宽后命中 → `answer`；高分 → `answer`（`tests/test_rag_abstention.py`）
- [x] `abstain` 时**绝不返回编造文本**：`items == []`、`note` 等于固定常量、返回体除 `note`/`reason` 外无自然语言字段（`tests/test_rag_abstention.py::test_abstain_never_returns_fabricated_text`）
- [x] `verdict=answer` 时 `items` 非空且 `best_score == max(rerank_score)`；`verdict=abstain` 时 `items == []`（`tests/test_rag_abstention.py`）
- [x] 工具层如实回传：`search_research_kb` 在 `abstain` 下返回 `verdict=abstain` 且无硬编答案分支，`note` 原样透传（`tests/test_knowledge_kb_tool.py`）
- [x] `charles-data/SKILL.md` 已补「无依据时直说没找到，不得推测」约束句（`SKILL.md:47`），并在 `tools:` 前置声明补 `search_research_kb`
- [x] API 透传：`POST /api/local/kb/search` 在 `abstain` 下返回 `200 + ok=true + verdict=abstain`；链路故障返回 `ok=false`（`tests/test_kb_api.py`）
- [x] 前端拒答态有渲染测试：`KnowledgePage.test.ts` 覆盖「拒答态显示『未找到依据』而非空白/报错」「`items` 为 null/[]/undefined 不崩」「拒答态与错误态文案与样式类不同」
- [x] 前端门禁通过：`npx vue-tsc --noEmit`（仅 `BacktestParamsDrawer.vue` 2 条**既有**错误，与本次无关）+ `npx vitest run`
- [x] 拒答准确率 / 误拒率有真值：在 spec 89 的 300 条 QA 集（应拒答 30 条）上跑出，报告 `docs/2026-10-17-RAG拒答实测报告.md` 含 `data_version` 哈希与原始结果 JSON（`abstain_sweep.json` / `abstain_relax_probe.json`）
- [x] 指标达标：拒答准确率 **1.0000**（≥ 0.95）、误拒率 **0.0296**（≤ 0.10）
- [x] 回退可用：`rag.abstention.enabled=false` 时行为回到「总是返回 spec 89 的 top_k」，有回归测试锁定（`tests/test_rag_abstention.py::test_disabled_returns_upstream_result`）
- [ ] **跨 spec 联动（部分达成）**：spec 93 的 `assertions.py` 含 `abstain_matches` 断言（`tests/eval/assertions.py` + `tests/test_eval_assertions.py` 已交付并全绿）；**用例文件 `tests/eval/cases/agent_cases.json` 及其 `should_abstain` 字段属 spec 93 的交付物**（该 spec 尚未实现，文件不存在），由 spec 93 落地时接入本断言
- [ ] **类型检查 + 测试全绿 —— 故意不勾**（同 spec 89 口径）：`pytest tests/ -q` 为 **28 failed / 2981 passed**，全部为**既有基线**：12 条 DB/环境类（与 spec 89 记录的基线同名）+ 16 条工具计数类（`settings.yaml` 的 `mcp.enabled=true` 使导入时即注册 `mcp_tavily_tavily_search`，`manager.count()` 由 40 变 41，计数类测试未同步 —— 属 spec 88 启用 MCP 后的欠账，非本 spec 引入）；`vue-tsc` 2 条（`BacktestParamsDrawer.vue`）。**本 spec 相关测试 0 失败**（74 pytest + 19 vitest 全绿）
- [x] 文档已同步：本 spec 的 §5 实现锚点、`spec/README.md` 索引、实测报告

## 4. 风险与前置依赖（建议填写）

- **前置依赖**：
  1. **spec 89（研报知识库 RAG）**——本 spec 依赖它的三样东西，缺一不可：
     - **检索返回契约**：`verdict` 字段（`answer | abstain`）、`items[].rerank_score`（归一化 `[0,1]`）、`items[].source`（`{type, stock_code, title, url, published_at}`）——本 spec 的判定完全建立在这三个字段上，字段缺失时按 §2.7-4 降级；
     - **Embedding / VectorStore 抽象**：`EmbeddingProvider` / `VectorStore` / `reranker`（`NoOpReranker` 归一化分数）——`relax_queries` 的向量路检索与 `FakeEmbedding + InMemoryVectorStore` 注入式测试均复用该抽象，故 `tests/test_rag_abstention.py` **不依赖 torch / Docker / 外网**；
     - **300 条 QA 评测集与 `should_abstain` 子集**（spec 89 Phase 5 交付）——阈值扫描与拒答准确率/误拒率的**唯一真值来源**；评测集未就绪时本 spec 只能落代码与通路测试，**阈值不得定稿**。
  2. `client/services/rag/retriever`（放宽重检的检索入口，spec 89 §2.5）；
  3. `client/tools/deps.py::normalize_code`（实体抽取的代码归一，`:73`）；
  4. `jieba`（查询分词，已在 `requirements.txt`）。
- **风险等级**：**中**
- **主要风险**：
  1. **阈值过严 → 误拒率高**：答得出来的问题也被拒答，用户体感"这知识库没用"；
  2. **阈值过松 → 幻觉回来**：低分片段被放行，模型据此编答案，等于白做拒答；
  3. **阈值量纲漂移**：换 embedding provider / reranker 后 `rerank_score` 分布整体移动，旧阈值失效（`NoOpReranker` 与真实 reranker 的分数分布差异尤其大）；
  4. **放宽重检放大延迟**：多一次检索 + 多一次 embedding，直接推高 P95（与 spec 92 的看板指标相关）；
  5. **`should_abstain` 子集标注质量**：子集本身如果掺入"其实有依据"的问题，拒答准确率会被系统性低估，指标不可信（与 spec 89 R7 同源）。
- **缓解措施**：
  1. **用 spec 89 的评测集回归定阈值**（§2.2 定值纪律）：在 `should_abstain` 子集 + 正例子集上做二维扫描，取「拒答准确率 ≥ 0.95 前提下误拒率最低」点；扫描表落盘，**每次改阈值都重跑扫描**；
  2. **换 provider 必须重跑扫描**：`rerank_score` 量纲变化时阈值一并重定，并把新扫描表追加进报告（不允许"沿用旧阈值"）；
  3. **放宽重检有硬预算**：`relax_rounds <= 2`，且等价 query 直接跳过；放宽耗时纳入 spec 92 的 P95 观测，超预算优先降 `relax_rounds` 而不是放宽阈值；
  4. **拒答状态可观测**：`trace.abstain` 记录 attempts 与 top1 分数，`reason` 进日志；拒答率异常升高时能立刻定位是"语料缺失"还是"阈值漂移"；
  5. **`should_abstain` 子集人工复核**：评测集标注（spec 89 Phase 5）必须人工过一遍，报告里写明子集条数与构造方式。
- **回退**：
  1. **下调阈值**（`t_low` / `t_floor` 走 `settings.yaml`，改配置不改代码，**无需重启以外任何动作**）；
  2. **彻底关闭拒答**：`rag.abstention.enabled=false` → 默认行为回到「总是返回 spec 89 的 top_k」，本模块完全不介入，等价于本 spec 未合入（有回归测试锁定）；
  3. **代码回退**：`abstention.py` 为纯新增模块，`verdict` / `note` / `reason` / `best_score` 均为**新增字段**，旧调用方（只读 `items`）不受影响；`enabled=false` 时旧路径逐字段等价。
- **预计工作量**：1 天（代码 + 测试）+ 0.5 天（阈值扫描与报告，依赖 spec 89 评测集就绪）

## 5. 实现锚点

- 实现：
  - `client/services/rag/abstention.py` —— `decide`（四步决策链；纯函数，重检由 `retry` 回调注入）、
    `relax_queries`（四策略在同一次放宽里全部生效；等价即跳过）、`load_abstention_config` +
    `AbstentionConfig`（越界夹取 + warning，绝不抛）、`_reranker_is_noop`（**降级护栏**：
    重排降级为 NoOp 时跳过分数门禁，只保留「空召回即拒答」）
  - `client/services/rag/retriever.py` —— 抽出 `_retrieve`（新增 `min_score` 参数）供放宽重检复用；
    `search_research_kb` 改为「检索 → `abstention.decide(..., retry=_retry)`」，放宽重检走同一条检索路径；
    `_failure()` 与拒答分离（`ok=False/error` vs `ok=True/verdict=abstain`）
  - `client/tools/knowledge_tools.py::search_research_kb` —— 如实回传 `verdict` / `note` / `reason` /
    `best_score` / `relaxed`，无硬编答案分支；链路故障 → `{ok: False, error}`，不再报成 `abstain`
  - `client/app/kb_api.py::kb_search` —— 天然透传结果体（**无需改动**，由测试锁定）
  - `client/settings.yaml`（`rag.abstention` 段，定稿 `t_low=0.96` / `t_floor=0.95`）
  - `client/prompts/skills/charles-data/SKILL.md`（`tools:` 声明补 `search_research_kb` + 约束句）
  - `client/ui/src/pages/KnowledgePage.vue`（拒答态卡片 + 与错误态可区分的样式类）
- 测试：
  - `tests/test_rag_abstention.py`（四态 + 护栏 + 不编造 + 关闭回退 + NoOp 降级护栏 +
    默认值与报告一致 + 报告为二维且带 `data_version`）
  - `tests/test_knowledge_kb_tool.py`（工具层如实回传）、`tests/test_kb_api.py`（拒答态 HTTP 契约、
    故障与拒答可区分）
  - `client/ui/src/pages/__tests__/KnowledgePage.test.ts`（拒答态 / 空数据 / 与错误态区分）
  - `tests/eval/assertions.py` + `tests/test_eval_assertions.py`（`abstain_matches`，spec 93 的断言维度）
- 文档：
  - `docs/2026-10-17-RAG拒答实测报告.md`（二维阈值扫描表 + 拒答准确率 / 误拒率 + 放宽重检实测 +
    降级护栏 + 取舍分析 + `data_version` + 可复现命令）
  - 原始结果：`tests/eval/reports/abstain_sweep.json`（二维网格）、
    `tests/eval/reports/abstain_relax_probe.json`（放宽探测）
  - `spec/README.md`（索引）

## 6. 兼容性影响

- **公共 import / API 路径**：
  - **新增** `client.services.rag.abstention`——无既有 import 受影响；
  - `search_research_kb` 返回值**只增字段**（`reason` / `best_score` / `relaxed` / `trace.abstain`），既有字段 `ok` / `verdict` / `items` / `trace` 不变（spec 89 契约）；
  - `POST /api/local/kb/search` 响应体**只增字段**，HTTP 状态码语义不变（`abstain` 仍是 `200`）；
  - `charles-data/SKILL.md` 的 `tools:` 前置声明新增 `search_research_kb`（由 spec 89 引入），约束段新增一句——技能加载契约不变。
- **行为变更点（需在实现时单独声明）**：
  1. `search_research_kb` 在低置信度下**不再返回低分片段**（返回 `items=[]`）——这是**有意变更**，是简历要求的核心行为；若既有测试断言"任何检索都有 items"，需同步修订并在提交信息里写明原因；
  2. `KnowledgePage.vue` 的检索结果区新增拒答态分支；
  3. `rag.abstention.enabled` 默认 `true`，即**默认就有拒答行为**（不同于 spec 88 MCP 的"默认关闭"）——因为拒答本身就是本 spec 的交付物，关闭即等于未交付；**但开关存在，回退成本为一次配置修改**。
- **弃用**：无。本 spec 不弃用任何既有接口；未改动 `client/` 下任何业务代码以外的契约。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-16 | 初稿：检索拒答与低置信度边界（依赖 89-spec 检索契约） | 简历能力补齐 · 方案 Phase 5/6 |
| 2026-10-17 | 代码落地（`abstention` / `retriever` 改造 / 工具层 / SKILL / 前端拒答态）+ 一维阈值扫描首测；**发现「重排降级 → 永远拒答」的线上风险**（首测报告 §4.2） | spec 89 Phase 5/6 |
| 2026-10-18 | 阈值**定稿** `t_low=0.96` / `t_floor=0.95`（二维 765 格点扫描，拒答准确率 1.0000 / 误拒率 0.0296）+ 放宽重检 95 条真机实测 + 降级护栏落地 + spec 转 implemented | 本 spec 收尾 |
| 2026-10-18 | 澄清 §2.3 的字面冲突：`strategy` 取**生效项的 `+` 连接**（如 `strip_stopwords+extract_entities+lower_threshold`），每个分量仍在 §2.3 的闭集内 —— 因为「四策略全部生效」与「`strategy` 是四单值之一」无法同时满足，取**可执行**的那一种 | 本 spec 收尾 |
| 2026-10-18 | 记录一条**待优化项**：放宽重检的 `lower_threshold` 在本评测集上净负收益（误拒率 0.0074 → 0.0296，换来少漏拒 1 条）。本次不改定稿，改动需重跑全套扫描（报告 §4.1） | 本 spec 收尾 |
