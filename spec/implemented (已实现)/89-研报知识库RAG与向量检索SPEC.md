# 研报知识库 RAG 与向量检索 SPEC

- **状态**：implemented
- **领域**：ai-agent
- **更新于**：2026-10-17
- **负责人**：QTrader
- **数字口径**：gold 为合成并经 **LLM 复核（非人工逐条确认）**；引用 `Recall@5` / 拒答阈值时必须带此限定

## 1. 背景 / 目标

简历声明「Chunk → BGE Embedding → Milvus → BM25+向量混合 → Rerank → 引用溯源，Recall@5 71% → 86%」，但代码实况是 **项目无任何 RAG 模块**：`client/services/` 下无 `rag/`，`requirements.txt` 无 `pymilvus` / `sentence-transformers` / `FlagEmbedding`；`demo/probe_rag_feasibility.py` 只是一次性只读探针（`demo/probe_rag_feasibility.py:154`）。即声明中的六个环节，**实现率为 0**。

本 spec 覆盖方案 Phase 3 / Phase 4 / Phase 5，目标三条：

1. **语料与索引基建**：`kb_document` / `kb_chunk` / `kb_index_run` 三张表 + chunker + embedding / vector store / reranker 三层可插拔抽象 + `index_all()` 增量索引。
2. **混合检索全链路**：BM25（ngram FULLTEXT） + 向量 → RRF 融合 → Rerank → 引用溯源，并暴露为工具 / API / 前端页面。
3. **评测与消融**：300 条 QA 集 + 三组对比（`bm25` / `vector` / `hybrid_rerank`），跑出 `Recall@5` 真值。

**四条设计硬约束**（决定了本 spec 的全部接口形状）：

- **不依赖 Docker**：向量库以 `MySQLVectorStore` 先行（万条级够用）；Milvus 到 Phase 10 以配置切换接入。
- **不依赖 torch**：pytest 一律注入 `FakeEmbedding + InMemoryVectorStore + NoOpReranker`，测试不依赖 torch、不依赖 Docker、不依赖外网。
- **不静默降级**：embedding provider 不可用时**明确报错或降级关键词检索并打 warning**，任何路径都不返回零向量。
- **数字必须实测**：`Recall@5 71% → 86%` 在 Phase 5 跑出真值前不得回填简历（方案 §0.4 硬规则 1）。

### 1.1 ⚠️ 关键前提缺口（施工前必须解决）

清单声称「研报语料现成：研报已存 MySQL（`report_storage.py`）」，**该前提不成立**：

- `trade_report_consensus` 只存 `stock_code / broker / report_date / rating / target_price / title / url / eps_forecast_current / eps_forecast_next / revenue_forecast / source_file`（`Mysql/QTrader.sql:147-163`），**没有研报正文长文本**；`url` 是东财研报网页地址 `data.eastmoney.com/report/info/{infoCode}.html`。
- `client/services/report_storage.py` 的公开函数只做评级入库与一致预期读写（`client/services/report_storage.py:69`、`client/services/report_storage.py:36`），无长文本字段。
- `title` 是报告名称（摘要，`VARCHAR(500)`），**不足以支撑 800 字切片**。

所以 **§2.1 Gate G3-A 是本 spec 的第一个施工步骤**：Gate 未决策、探针未落盘，**不得写任何索引代码**。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 Gate G3-A：语料决策（先决策、先留痕）

> ## ✅ 已决策：**路线 A**（2026-10-17）
>
> 探针 `demo/probe_report_text_feasibility.py` 随机抽 10 条真实 URL 实测：
> **HTTP 200 = 10/10**、**`extracted_chars > 500` = 10/10**（中位 **1,252** 字，682~1,940）、
> **风控 0/10**、**登录跳转 0/10**、正文全部命中同一容器 `#ctx-content`。
> **四条标准全通过 → 路线 A。** 证据：`docs/2026-10-17-研报正文采集可行性探针.md`
> （末行「结论：路线 A」）+ `docs/metrics/gate_g3a_probe_20261017.txt`。
>
> **⚠️ 但必须记住一个边界（探针副产物）**：拿到的是研报**摘要**（≈1,276 字/篇），
> **不是全文** —— `pdf.dfcfw.com` 的 PDF 链接返回 `content-type: application/pdf`，
> 但实收 986 字节的 `<script>` 混淆反爬挑战（`demo/_probe_report_pdf_check.py` 实测，
> 首字节 `<script>` 而非 `%PDF`）。要全文得上 headless 浏览器解 JS 挑战，**本 Phase 不做**。
> **简历表述只能是「研报摘要/观点知识库」，不能写「研报全文解析」或「PDF 正文解析」。**
>
> **规模输入（实测均值）**：12,476 篇可采（81.4%）× ≈1,276 字 ≈ **1,590 万字**
> → 约 **2.5 万 chunk** / 1024 维 ≈ **102 MB** / ≈840 万 token / 索引 **≈9 分钟** / 采集 ≈1~2 小时。
>
> **建议语料组合**：`report`（本路线，主力）+ `news` 只取 `is_important=1` 的 9,716 条
> （≈40 MB / 3.6 分钟，作时效补充）+ `catalyst` 117 条。**不要**把 16.6 万条快讯全量入库
> （682 MB / 61 分钟，且粒度只到"标题级"）。

**探针**：抽 `trade_report_consensus` 中 `source_file='eastmoney' AND url IS NOT NULL AND url <> ''` 的 **10 条** URL（`ORDER BY report_date DESC`），逐条 GET，记录五项，结果落盘 `docs/2026-MM-DD-研报正文采集可行性探针.md`：

| 记录列 | 取值 |
|---|---|
| `url` | 原始 URL |
| `http_status` | HTTP 状态码 |
| `redirect_to_login` | 是否 302 到登录页（true/false） |
| `extracted_chars` | 抽正文后的字符数 |
| `risk_control` | 是否触发风控（403 / 429 / 返回验证页） |

**判定阈值（写死）**：

| 判定项 | 通过线 |
|---|---|
| 可取回 | 10 条中 `http_status == 200` 的 ≥ 8 条 |
| 可抽取 | `extracted_chars > 0` 的 ≥ 8 条 |
| 长度 | `extracted_chars > 500` 的 ≥ 8 条 |
| 风控 | 无 `risk_control=true`，且 `redirect_to_login=false` |

**四条全通过 → 走路线 A；任一条不通过 → 走路线 B。** 报告末行必须显式写「结论：路线 A」或「结论：路线 B」。

**路线 A（正选）**：新建 `client/services/report_text_collector.py`

- `collect_report_text(url: str, timeout: int = 15) -> dict | None`：GET → 抽正文 → 返回 `{"title": str, "text": str, "published_at": str|None, "url": str}`；失败返回 `None` 并打 warning（对齐 `llm_client` 的「失败降级不抛」立场）。
- `collect_pending(limit: int = 100, since: str | None = None) -> dict`：批量采集尚未入库的研报 URL，写入 `kb_document`（`source_type='report'`），返回 `{"requested": n, "ok": n, "failed": n}`。
- 探针脚本独立为 `demo/probe_report_text_feasibility.py`（`demo/` 为实验代码区，通过后再搬 `client/`）。

**路线 B（兜底，语料已确证存在）**：语料改为四类长文本，`source_type` 一一对应：

| `source_type` | 表.列 | 锚点 |
|---|---|---|
| `news` | `trade_stock_news.content` / `.summary` | `Mysql/QTrader.sql:80`、`Mysql/QTrader.sql:106` |
| `review` | `review_stock_daily.narrative` | `Mysql/QTrader.sql:402`、`Mysql/QTrader.sql:414` |
| `catalyst` | `trade_calendar_catalyst.impact` | `Mysql/QTrader.sql:198`、`Mysql/QTrader.sql:204` |
| `knowledge` | `agent_knowledge.content` | `Mysql/QTrader.sql:346` |

**路线 B 的代价必须同步交付**：把简历与 `技能特长对照表（面试用）.md` 的「RAG 研报知识库」改为准确表述（如「基于新闻 / 复盘 / 催化剂 / 记忆多源文本的资讯知识库」），**不得保留做不到的字眼**。

**Gate 留痕两处**：本 spec §7 追加一行决策记录 + 探针报告末行结论。两处缺一视为 Gate 未完成。

#### 2.1.1 Gate G3-B：Embedding / Rerank 选型 —— **已决策（2026-10-17）**

> **为什么这是第二个 Gate**：`demo/probe_rag_feasibility.py` 实测发现**当前对话网关（`opencode.ai`）的 37 个模型全是对话模型，没有任何 embedding / rerank**（`POST {model.base_url}/embeddings` 两次均 **404**）。也就是说，§2.3 的 `GatewayEmbedding` 与整条「向量路」**在本机当时无实现可选** —— 这是 spec 初稿没预见到的外部阻塞。补测本机已有的供应商 key 后（`demo/_probe_rag_embedding_providers.py`）确认：**向量这一段不需要采购**。

**决策**（用户 2026-10-17 指定；两个模型均已实测 200）：

| 用途 | 供应商 | 模型 | 维度 | 端点 |
|---|---|---|---|---|
| Embedding | 阿里云百炼 | **`qwen3.7-text-embedding-flash`** | **1024** | `https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings`（**OpenAI 兼容**） |
| Rerank | 阿里云百炼 | **`qwen3.7-text-rerank`** | — | `https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank`（**原生形状**） |
| 兜底（非主力） | 本地 | `BAAI/bge-m3` + `bge-reranker-v2-m3` | 1024 | §2.3 / §2.4.3 既有的 `local_bge`，**可选安装** |

**实测参数（`demo/_probe_rag_embedding_batch.py`，文本用 800 字中文 ≈ 真实 chunk 长度）**：

| 项 | 实测值 | 对设计的影响 |
|---|---|---|
| **批量上限** | **20 条/请求**（25 直接 `400 batch size is invalid, it should not be larger than 20.`） | **写死 `batch: 20`**；配置 >20 必须**报错或自动切分**，不得静默发出去 |
| 单条 token | 800 字 ≈ **419 token**（≈1.9 字/token） | 2.4 万 chunk ≈ **1,010 万 token**；4.2 万 chunk ≈ 1,760 万 token |
| 串行吞吐 | 1653ms/请求（batch=20） | 1,200 次请求 ≈ **33 分钟**（仅作对照） |
| **4 并发吞吐** | **45.5 条/秒**（实测 160 chunk / 3.5s） | 2.4 万 chunk ≈ **8.8 分钟**；含重试余量按 1.5× ≈ **13 分钟** |
| `dimensions` 参数 | **256 / 512 / 768 / 1024 全部生效**（**百炼特有**） | 存储可压：1024 维 2.4 万条 ≈ 98 MB、4.2 万条 ≈ 172 MB；512 维减半。**本项目语料仅百 MB 级 → 取 1024 保质量**，与既有 `dim: 1024` 一致。**2026-10-18 更正**：该参数是 OpenAI text-embedding-3 系列的特性，**跨 provider 不通用** —— 硅基流动的 `bge-m3` 收到它直接 400（code 20015「参数非法」）。故实现**已不再发送** `dimensions`（`dim` 退为**本地校验**返回向量维度的依据），配置与模型不符时由本地报错，而不是让服务端悄悄裁剪 |
| Rerank 规模 | 2/10/30/50 篇均 200；50 篇 ≈ **1.2s**，稳定返回 `relevance_score` | `fused_limit: 80` 下重排约 1.5~2s，可接受 |

**接入方式（决定改动量）**：

- **Embedding 复用既有的 `GatewayEmbedding`，不新增类** —— 它本来就是 `POST {base_url}/embeddings` 的 OpenAI 兼容形状；百炼的兼容模式正合此形状。**唯一要改的是给它独立的 `base_url` / `api_key` / `model`**（现实现读的是 `model.base_url`，那是对话网关，不可混用）。
- **Rerank 需要新增一个实现**（`DashScopeReranker`）—— 百炼重排是原生 `{"model","input":{"query","documents"}}` 形状，不是 OpenAI / Cohere 形状。`NoOpReranker` 仍是**默认**（无 rerank 也能跑通混合检索）。
- **`trace.provider` / `trace.reranker` 取 `dashscope`**（不是 `gateway`）—— 面试时要能一眼看出本次实际走的是哪家。
- 密钥**仍走 `${env}` 占位符**（`${DASHSCOPE_API_KEY}`），不落 `settings.yaml`；展开约定与 spec 88 `mcp_client._expand_str` 一致。

**被否掉的选项（留痕）**：

| 选项 | 否掉的原因（均为实测） |
|---|---|
| 当前对话网关 | `/embeddings` **404**；37 个模型全是对话模型 |
| 智谱 `embedding-3`（0.5 元/百万 token） | key 在，但**账户余额不足** → `429 {"code":"1113","message":"余额不足或无可用资源包,请充值。"}` |
| 本地 BGE-M3 作**主力** | 硬件可行（RTX 3060 Laptop **6 GB** 显存放得下 fp16 的 BGE-M3），但**系统内存仅剩 2.1 GB / 共 13.9 GB**，加载 torch+BGE 约需 4~5 GB → 有拖垮整套开发环境（MySQL+Flask+Vite+QMT）的风险；且 `torch`/`sentence_transformers`/`FlagEmbedding` **均未安装**（约 2.5 GB 下载）。故**降级为可选路径** |
| 纯关键词 / BM25（不做向量） | 工程上可行，但会让简历的「向量混合」变成做不到的字眼（方案 §0.4 硬规则 1） |

**对 Milvus 的诚实结论**：4 万条 × 1024 维的暴力余弦只是一次毫秒级 numpy 矩阵乘；§2.4.2 的 `MySQLVectorStore`（默认实现，且带 SQL 预过滤）**已足够**。**Milvus 在本规模不是工程必需**，其价值在 Phase 10（spec 94）的容器化与「向量库可切换」演示。简历应如实写「向量库抽象：MySQL 先行 + Milvus 可切换」，不要暗示"因为性能只能上 Milvus"。

**Gate 留痕两处**：本 spec §7 决策记录 + 证据文档 `docs/2026-10-16-语料与Embedding端点探针结果.md` §2.2.1 / §2.2.2。

#### 2.1.2 两个 Gate 的关系（别混淆）

| Gate | 决策什么 | 状态 |
|---|---|---|
| **G3-A** | **语料走哪条路**：路线 A（抓东财研报摘要）vs 路线 B（用已确证的 news 短文本） | ✅ **已决策 = 路线 A**（2026-10-17，10 URL 实测 10/10 通过；证据 `docs/2026-10-17-研报正文采集可行性探针.md`） |
| **G3-B** | **向量与重排用哪套模型** | ✅ **已决策（本节）** |

两者**互相独立**：G3-B 的选型不依赖语料来源；G3-A 无论选 A 还是 B，embedding/rerank 都用本节这套。

### 2.1.3 Gate G3-A 的实测输入（2026-10-17 补测，`demo/_probe_news_report_coverage.py`）

**路线选择不该靠猜，这三条实测决定了它：**

**（一）路线 B 的「现成语料」不是长文本，也不是研报**

| 检查 | 实测 |
|---|---|
| `trade_stock_news.news_type` | **只有 `news` 一个值**（166,522 行）—— 没有研报、没有公告 |
| 来源 | 全是财经媒体（证券日报/界面新闻/证券时报/财联社…），**零券商** |
| `content` 长度 | **平均 98 字、最长 228 字**；200~500 字只有 **1** 行，**≥500 字 0 行**。是东财**列表页快讯**（`news_storage.py:195-196` 存的是列表接口的 `summary`/`content`，**从未抓文章正文**） |
| 研报采集结果 | `trade_report_consensus`（15,328 行）**只有元数据**（机构/评级/目标价/标题/URL/EPS 预测），**没有任何长文本列 → 结构上装不下正文** |
| 去重空间 | 几乎没有：DISTINCT content **96.3%**、summary 96.2%、title 97.7% |
| 高精度子集 | `is_important=1` 仅 **9,716 行**（5.8%） |

**（二）因此路线 B 的真实代价要用「条数」而不是「字数」算**（此前按 800 字长文本估的，全错）：

| 项 | 修正后 |
|---|---|
| chunk 数 | **≈16.6 万**（98 字 < 800 → 一行一个 chunk，chunker 几乎不切） |
| 向量存储（1024 维） | **≈682 MB**（先前估 98 MB） |
| 索引耗时 | **≈61 分钟**（4 并发 45.5 条/秒；先前估 8.8 分钟） |
| 只索引 `is_important=1` | ≈9,716 chunk / ≈40 MB / ≈3.6 分钟 |

**（三）路线 A 的输入条件反而很有利**

| 项 | 实测 |
|---|---|
| 有 URL 的研报 | **12,476 / 15,328 = 81.4%** |
| URL 形态 | **全部是 `data.eastmoney.com/report/info/AP*.html`** —— **单域名、统一模式**，不需要按券商适配 |
| 机构 / 覆盖 / 报告期 | 57 家券商 / 3,041 只 / 2023-08-07 ~ 2026-12-31 |

**（四）建议（待用户决策，本 spec 不代替决策）**

| 方案 | 语料性质 | 规模 | 采集成本 | 与简历叙事的关系 |
|---|---|---|---|---|
| **路线 A：抓研报正文** | **真长文本**（研报正文） | 12,476 个同构 URL | 单站点单模式，1 个抓取器 | ✅ 对得上「研报知识库」；chunk/Rerank/引用溯源才有意义 |
| 路线 B 原样 | **98 字快讯** | 16.6 万条 / 682 MB / 61 分钟 | **零采集** | ⚠️ 只能叫「快讯检索」——粒度上是"标题级"，面试一问就露 |
| 路线 B 增强：抓新闻正文 | 真长文本（新闻） | 16.6 万个 URL | 单站点、但量最大 | 「资讯知识库」 |

> **两条可并用**：`source_type` 枚举本就允许 `report` + `news` 同时入库，快讯库可作为研报库的**时效性补充**（研报更新慢、快讯更新快）。
> **但路线 A 必须先过 §2.1 的 10 URL 可行性探针**（东财研报页可能需登录或有风控）。

**（五）已采语料的实测构成（2026-10-17 **最终**）**

> **★ 语料是"部分采集"：8,973 / 12,476 = 71.9%**，按用户决定**主动停止**（不是失败）。
> 所有下游数字（20,093 chunk / 82.3 MB / 后续 Recall@5）**只对该子集成立**。
> 对外只能表述为「**约 9 千篇研报摘要**」，不得写「1.2 万篇」「全量研报」。

| 项 | 实测（最终） |
|---|---|
| 规模 | **8,973 篇 / 11,119,037 字符（约 1,112 万字）/ 平均 1,239 字** |
| 覆盖 | **2,711 只股票 / 53 家券商**；时间跨度 **2023-11-01 ~ 2026-09-30** |
| 切片与向量 | **20,093 chunk（100% 带向量）**，dim 1024，模型 `dashscope:qwen3.7-text-embedding-flash` |
| **chunk/文档** | **2.24**（分母必须用**已索引文档数**） |
| 存储 | **82.3 MB**（1024 维 float32） |
| **去重成功率 / 死链率** | **99.61% / 0.39%**（35 个死链 URL，27 个达 `attempts=3` 已排除） |
| **成功 run 吞吐** | **区间 7.1 ~ 20.6，中位 16.8 条/秒**（端到端口径，从 `kb_index_run` 起止时间算） |
| 若将来补采到全量 | 按 2.24 chunk/篇 ≈ **27,300 chunk / ≈112 MB** |

> ⚠️ **口径纪律（本节踩过的坑，务必遵守）**：
> 1. **失败率必须用「去重」口径**。请求级失败率（旧 run 2.5%）里 100 次失败有 **77 次是对同一批 23 个死链的重复请求**（每个被请求 9 次），放大约 4 倍；真实**去重死链率仅 0.39%**。
> 2. **`chunk/文档` 的分母必须是「已索引文档数」**。用全部文档作分母会把未索引的 0-chunk 文档算进去，实测 1.09 vs 真值 2.24 —— 会让 chunk 总量外推偏小一半以上。
> 3. **失败 URL 必须记账**（`kb_collect_failure`，`MAX_ATTEMPTS=3` 后排除）。不记账则死链永远留在待采池、每轮重复请求；按旧 `cap=12,000` 推演会漏掉约 **1,030 篇（8.3%）** 且进程自行退出、待采数永远回不到 0。
> 4. **采集结束用「完成标记」而不是「待采数归零」**：最后几轮新发现的死链 `attempts` 未达上限，采集器退出后没人再重试 → 待采数不会归零。实测标记让收尾脚本 **14 秒**转入嵌入，而停滞启发式要等 20 分钟。



### 2.2 数据模型（追加到 `Mysql/QTrader.sql`）

新表一律走 MySQL（项目规则）。三张表建表语句：

```sql
-- RAG 知识库文档表（spec 89）
CREATE TABLE IF NOT EXISTS kb_document (
    id INT AUTO_INCREMENT PRIMARY KEY,
    source_type ENUM('report','news','review','catalyst','knowledge') NOT NULL,
    source_id VARCHAR(64) DEFAULT NULL COMMENT '来源表主键(news.id / agent_knowledge.id 等)',
    stock_code VARCHAR(20) DEFAULT NULL COMMENT '如 600519.SH',
    title VARCHAR(500) DEFAULT NULL,
    published_at DATETIME DEFAULT NULL,
    url VARCHAR(500) DEFAULT NULL,
    meta_json JSON DEFAULT NULL COMMENT '来源私有字段(broker/rating/sentiment 等)',
    content_hash CHAR(64) NOT NULL COMMENT '正文 SHA-256 十六进制(小写)',
    char_len INT NOT NULL DEFAULT 0 COMMENT '正文长度(字符)',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_kb_doc_hash (source_type, content_hash),
    KEY idx_kb_doc_code (stock_code, published_at),
    KEY idx_kb_doc_type (source_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 知识库文档';

-- RAG 知识库切片表（spec 89）
CREATE TABLE IF NOT EXISTS kb_chunk (
    id INT AUTO_INCREMENT PRIMARY KEY,
    doc_id INT NOT NULL,
    seq INT NOT NULL COMMENT '文档内序号，从 0 起',
    text TEXT NOT NULL,
    char_len INT NOT NULL,
    breadcrumb VARCHAR(255) NOT NULL DEFAULT '',
    embedding_model VARCHAR(64) DEFAULT NULL,
    embedding_dim INT DEFAULT NULL,
    embedding MEDIUMBLOB DEFAULT NULL COMMENT 'float32 小端打包(numpy tobytes)',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_kb_chunk_doc_seq (doc_id, seq),
    KEY idx_kb_chunk_doc (doc_id),
    FULLTEXT KEY ft_kb_chunk (text) WITH PARSER ngram
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 知识库切片';

-- RAG 索引运行记录（spec 89）
CREATE TABLE IF NOT EXISTS kb_index_run (
    id INT AUTO_INCREMENT PRIMARY KEY,
    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME DEFAULT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'running' COMMENT 'running/finished/failed',
    docs INT NOT NULL DEFAULT 0,
    chunks INT NOT NULL DEFAULT 0,
    embedded INT NOT NULL DEFAULT 0,
    skipped INT NOT NULL DEFAULT 0,
    note VARCHAR(500) NOT NULL DEFAULT ''
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 索引运行记录';
```

**`embedding` 用 BLOB 而非 JSON 的理由（写进代码注释）**：MySQL 8.0 无原生 `VECTOR` 类型；float32 打包后 BGE-M3 的 1024 维占 **4096 字节**，而 JSON 文本形式约 1.9 万字节（每维约 19 字符）→ **体积降至约 1/5**；且 `np.frombuffer(blob, dtype=np.float32)` **零解析直读**，无需 `json.loads` 逐元素转换。列类型用 `MEDIUMBLOB`（16MB 上限）预留维度增长空间。

**不变量**：`source_type` 只接受枚举内 5 个值；`(source_type, content_hash)` 唯一（同源同正文只入库一次）；`(doc_id, seq)` 唯一（重复索引幂等覆盖）；`content_hash` 统一小写 SHA-256 十六进制。

### 2.3 Chunker 契约（`client/services/rag/chunker.py`）

```python
@dataclass(frozen=True)
class Chunk:
    seq: int          # 文档内序号，从 0 起
    text: str
    char_len: int     # len(text)
    breadcrumb: str
    char_start: int   # 源文档内起始偏移
    char_end: int     # 源文档内结束偏移（不含）

def chunk_text(text: str, *, target: int = 800, overlap_ratio: float = 0.15,
               breadcrumb: str = "") -> list[Chunk]: ...
```

**写死的数字**：目标长度 `target = 800` 字符（中文按 `len()` 计，不按 token）；重叠 `overlap = int(target * overlap_ratio) = int(800 * 0.15) = 120` 字符。

**切分优先级**：段落边界（`\n\n`）→ 句末标点（`。！？；`）→ 硬切（兜底）。

**五条硬契约 + 三条边界**：

1. **长度**：任何 chunk 的 `char_len <= target + overlap = 920`。唯一例外是 Markdown 表格整行不切分，单行超长时允许到 `1400` 并记 warning。
2. **重叠**：相邻 chunk 的重叠字符数落在 `[60, 240]`（即 `overlap` 的一半到两倍）——段落对齐会使实际重叠在区间内浮动，但**不允许 0 重叠**。
3. **不得跨文档**：函数按单文档调用（签名无 `doc_id`）；`indexer` 对每个 `kb_document` 各调一次，**任何 chunk 的 `text` 只能来自一个文档**。
4. **不得切断 Markdown 表格行**：以 `|` 开头且以 `|` 结尾的行整行归属同一 chunk；测试断言任意 chunk 的 `splitlines()` 里，`|` 开头的行必以 `|` 结尾（即无半截表格行），或该 chunk 完全不含表格行。
5. **层级标题继承为 `breadcrumb`**：Markdown 标题行（`#` ~ `######`）与中文编号标题（`一、` / `（一）` / `1.`）累积成层级，多层用 `" > "` 连接，如 `"上半年业绩 > 分产品收入"`；纯标题行（`char_len < 30` 且无正文）本身不单独成 chunk，合并进其后第一个 chunk。
6. **空文本**：`text.strip() == ""` → 返回 `[]`，不抛异常。
7. **幂等**：相同入参与参数两次调用，返回的 `text` 列表逐字节相同（无随机性、无时间依赖）。
8. **调用方传入的 `breadcrumb` 为前缀**：文档级标题（如研报名）由调用方传入，与文档内标题用 `" > "` 拼接。

### 2.4 三层可插拔抽象（本 spec 的核心设计）

**设计理由**：让 pytest 不依赖 torch（2.5GB 本地模型）、不依赖 Docker（Milvus）、不依赖外网（网关 `/embeddings`）。三个抽象各有三个实现，**测试一律注入测试实现**。

#### 2.4.1 `EmbeddingProvider`（`client/services/rag/embedding.py`）

```python
class EmbeddingProvider(Protocol):
    name: str
    dim: int
    def embed(self, texts: list[str]) -> list[list[float]]: ...
```

| 实现 | `name` | `dim` | 说明 |
|---|---|---|---|
| `GatewayEmbedding` | `"gateway"` / `"dashscope"` / `"siliconflow"` | 配置项 | POST `{embedding.base_url}/embeddings`，OpenAI-compatible，body `{"model": <配置>, "input": texts}`；超时 30s。**不发 `dimensions`**（2026-10-18 更正，理由见 §2.1.1 实测表）。**`provider` 取 `dashscope` / `siliconflow` 时用的是同一个类**，只是换成对应端点 + 独立密钥（见 §2.1.1） |
| `LocalBGEEmbedding` | `"local_bge"` | `1024` | BGE-M3 本地推理；依赖 torch / `FlagEmbedding`，**可选安装**，import 失败即不可用 |
| `FakeEmbedding` | `"fake"` | `64` | 确定性哈希向量，**测试专用** |

- `FakeEmbedding` 生成规则（写死，保证可复现）：`digest = sha256(text.encode("utf-8")).digest()`；第 `i` 维取 `digest[i % 32]`，映射为 `(b / 255.0) * 2 - 1`；最后 L2 归一化。同文本同向量，不同文本向量不同。
- `get_embedding_provider(name: str | None = None) -> EmbeddingProvider`：`name` 省略时读 `settings.yaml` 的 `rag.embedding.provider`。
- **不可用语义**：任一实现不可用（网关非 200 / 超时 / 维度与 `rag.embedding.dim` 不符 / 本地依赖缺失）→ 抛 `EmbeddingUnavailable`；调用方按 `rag.on_embedding_unavailable`（默认 `keywords`）降级为**纯关键词检索**并打 `logger.warning`，`trace.provider` 记为 `keywords_fallback`、`trace.embedding_degraded=true`。**任何路径都不返回零向量、不返回全同向量。**

> **⚠️ 实测前置事实（2026-10-17，证据 `docs/2026-10-16-语料与Embedding端点探针结果.md`）**：当前**对话网关**不提供任何 embedding 模型 —— `/models` 的 37 个模型里名称含 `embed` 的为 **0**，`POST {model.base_url}/embeddings` 用 `deepseek-v4.1-flash` 与 `text-embedding-3-small` 两次均返回 **404**。因此 `GatewayEmbedding` **不能**指向对话网关。
>
> **✅ 已解决（同日）**：本机已有阿里云百炼 key，实测 `qwen3.7-text-embedding-flash`（dim=1024）与 `qwen3.7-text-rerank` 均可用 —— **`GatewayEmbedding` 改为指向百炼兼容模式端点 + 独立密钥即可**，选型与实测参数见 **§2.1.1 Gate G3-B**。本节以下关于「本地 BGE / 纯关键词降级」的讨论保留为**兜底路径**。

#### 2.4.2 `VectorStore`（`client/services/rag/vector_store.py`）

```python
class VectorStore(Protocol):
    # ⚠️ 契约更正（实现期发现）：原文签名 `upsert(chunks, vectors)` **缺 `doc_id`**，
    # 而 `kb_chunk.doc_id` 是 NOT NULL —— 不传就根本写不进去。故实现取下面这个签名。
    def upsert(self, doc_id: int, chunks: Sequence[Chunk], vectors: Sequence[Sequence[float]],
               *, model: str = "", dim: int | None = None) -> int: ...
    def search(self, vector: Sequence[float], top_k: int = 50,
               filters: dict | None = None) -> list[Hit]: ...
    def stats(self) -> dict: ...
```

`Hit` 字段固定：`{"chunk_id", "doc_id", "text", "score", "breadcrumb", "source"}`，其中 `source` 见 §2.6。

> **两处实现期补充（都不改语义，只是把话说全）**：
> 1. `Hit` 增加 `rerank_score: float = 0.0` 字段 —— §2.6 的返回契约里有 `rerank_score`，
>    而重排结果需要有个地方承载它（`NoOpReranker` 下等于 `score`）。
> 2. `Hit.source` 内部用 `source_type` 键（与 `kb_document.source_type` 同名，便于 MySQL JOIN 直出），
>    **§2.6 契约里的 `source.type` 由 retriever 在 Phase 4 组装时改名**。
> 3. `filters` 实际支持的键：`stock_code` / `source_type` / `published_at_gte`
>    （原文写 `published_at >=`，落到参数名即 `published_at_gte`）。

| 实现 | 说明 |
|---|---|
| `MySQLVectorStore`（**先行/默认**） | `filters`（`stock_code` / `source_type` / `published_at >=`）先 SQL 裁剪候选 → `np.frombuffer(blob, dtype=np.float32)` 读 `embedding` → 归一化矩阵乘 query 求余弦 → 降序取 `top_k`；万条级够用，**不依赖 Docker** |
| `MilvusVectorStore`（Phase 10 接） | 同契约，`rag.vector_store.provider: milvus` 时启用；与 MySQL 后端用**参数化 fixture 跑同一组用例** |
| `InMemoryVectorStore`（测试专用） | 纯 numpy 内存实现，无 IO |

**不变量**：`upsert` 返回实际写入/更新的行数；`search` 返回按 `score` 降序、`score ∈ [-1, 1]`（余弦）；空库返回 `[]` 不抛异常。

#### 2.4.3 `Reranker`（`client/services/rag/reranker.py`）

```python
class Reranker(Protocol):
    name: str
    def rerank(self, query: str, hits: list[Hit], top_k: int = 5) -> list[Hit]: ...
```

- `NoOpReranker`（**默认**）：按 `hit.score` 降序截断 `top_k`，置 `rerank_score = score`。保证无重依赖也能跑通全链路。
- `DashScopeReranker`（**已选主力**，见 §2.1.1）：POST 百炼原生重排端点，body `{"model": <配置>, "input": {"query", "documents": [text…]}, "parameters": {"top_n": top_k, "return_documents": false}}`；取 `output.results[].relevance_score` 回填。**实测**：50 篇 ≈ 1.2s、稳定返回分数。超时 30s；失败抛 `RerankerUnavailable`，调用方回退 `NoOpReranker` 并打 warning。
- `LocalBGEReranker`：`BAAI/bge-reranker-v2-m3`；不可用时抛 `RerankerUnavailable`，调用方回退 `NoOpReranker` 并打 warning，`trace.reranker` 记实际生效者。

#### 2.4.4 配置（`client/settings.yaml` 追加 `rag` 段，默认值写死）

```yaml
rag:
  embedding:
    provider: siliconflow    # gateway | dashscope | siliconflow | local_bge | fake
    # ⚠️ 独立于对话网关：model.base_url 指向的网关**没有任何 embedding 模型**（实测 /embeddings 404）
    base_url: https://api.siliconflow.cn/v1
    api_key: ${SILICONFLOW_API_KEY}    # 只放占位符，读取时从 os.environ 展开（不落盘、不打印）
    model: BAAI/bge-m3
    dim: 1024                # bge-m3 = 1024 维（**仅作本地校验**，不作为请求参数发送）
    batch: 20                # **硬上限 20**（百炼实测 >20 直接 400）；硅基流动上限未实测
    concurrency: 4
  vector_store:
    provider: mysql          # mysql | milvus | memory
    milvus_uri: ""
  rerank:
    provider: siliconflow    # siliconflow | dashscope | local_bge | noop
    # 硅基流动重排是**扁平形状**（query / documents / top_n → results[]），
    # 与百炼的 input.* / output.results 嵌套形状不通用，故为独立实现
    base_url: https://api.siliconflow.cn/v1/rerank
    api_key: ${SILICONFLOW_API_KEY}
    model: BAAI/bge-reranker-v2-m3
    local_model: BAAI/bge-reranker-v2-m3   # provider=local_bge 时使用
  retrieval:
    bm25_top_k: 50
    vector_top_k: 50
    fusion: rrf              # rrf | weighted
    rrf_k: 60
    weighted_alpha: 0.5      # fusion=weighted 时 BM25 权重，向量权重 = 1 - alpha
    rerank_top_k: 5
    fused_limit: 80
  on_embedding_unavailable: keywords   # keywords | error
  abstention:                # Phase 5 落最小版本，spec 90 补齐
    enabled: true
    t_low: 0.0
    t_floor: 0.0
```

### 2.5 检索契约（`client/services/rag/retriever.py`）

```
query
 ├─ BM25 路  → kb_chunk.ft_kb_chunk（ngram FULLTEXT）        → bm25_top_k = 50
 ├─ 向量路   → embedding(query) → vector_store.search        → vector_top_k = 50
 ├─ 融合     → rrf(lists, k=60)（默认）| weighted(alpha)     → fused_n <= 80
 └─ Rerank   → reranker.rerank(query, fused, top_k=5)        → reranked_n <= 5
```

- **BM25 路**：`MATCH(text) AGAINST(%s IN BOOLEAN MODE)`，复用 `kb_chunk.ft_kb_chunk`。查询预处理三步写死：`jieba.cut_for_search(query)` → 去停用词（内置词表，含「的 / 了 / 是 / 和 / 在 / 有 / 我 / 你 / 他 / 这 / 那 / 什么 / 怎么 / 如何 / 请问 / 一下 / 以及 / 关于」等）→ 保留 `len(word) >= 2` 的词，逐个前缀 `+` 并以空格连接成 BOOLEAN 表达式。
- **FULLTEXT 可用性探测**：`_ensure_kb_fts()` 语义与 `client/services/news_storage.py:297` 一致——查 `information_schema.statistics` → 缺失则 `ALTER TABLE kb_chunk ADD FULLTEXT INDEX ft_kb_chunk (text) WITH PARSER ngram` → 异常降级并把结果缓存；**索引不可用时 BM25 路降级 `text LIKE '%kw%'`**，降级写法参照 `client/services/news_storage.py:339-362`，`trace.bm25_mode` 记 `fulltext` 或 `like`。
- **向量路**：`filters` 由 `stock_code` / `date_from` / `source_types` 组装；embedding 不可用时整条向量路跳过（`vector_n = 0`）。
- **融合**：`fusion.py::rrf(lists: list[list[Hit]], k: int = 60) -> list[Hit]` 为**默认**，`score(d) = Σ_i 1 / (k + rank_i(d))`（rank 从 1 起；未出现在该路的文档不计该路贡献）；`weighted(lists, alpha=0.5)` 保留供消融对比，分数先 min-max 归一化再加权。
- **Rerank**：`reranker.rerank(query, fused, top_k=rag.retrieval.rerank_top_k)`；`NoOpReranker` 下 `rerank_score == score`。
- **召回为空**：`items = []` 且 `verdict = "abstain"`（拒答最小版本，Phase 5 使用，spec 90 补齐放宽重检与阈值）。

### 2.6 结果返回契约（含引用溯源，逐字段写死）

```python
{
  "ok": True,                      # bool，检索链路是否正常执行完（降级也算 True）
  "verdict": "answer",             # "answer" | "abstain"
  "items": [
    {
      "chunk_id": 123,             # int，kb_chunk.id
      "text": "<kb_chunk.text 原文片段>",
      "score": 0.0321,             # float，融合分（RRF 或 weighted）
      "rerank_score": 0.0321,      # float，NoOp 时等于 score
      "breadcrumb": "上半年业绩 > 分产品收入",
      "source": {
        "type": "report",          # report|news|review|catalyst|knowledge
        "stock_code": "600519.SH", # 无则 null
        "title": "贵州茅台2026Q2点评",
        "url": "https://data.eastmoney.com/report/info/xxx.html",  # 无则 null
        "published_at": "2026-08-28",  # ISO 日期，无则 null
        "broker": "示例证券"            # 研报可选，取文档的机构元数据
      }
    }
  ],
  "trace": {
    "bm25_n": 50, "vector_n": 50, "fused_n": 80, "reranked_n": 5,
    "provider": "gateway", "reranker": "noop", "bm25_mode": "fulltext",
    "embedding_degraded": False
  }
}
```

- `items` 只含 `kb_chunk` 原文，**不做 LLM 摘要改写**——引用溯源要求文本可回查（这是与「LLM 二次加工」路线的分界）。
- `verdict == "abstain"` 时：`items = []`、`note = "未找到足够依据，拒绝作答"`、附 `reason`（`"empty"` | `"low_score"`）与 `best_score`（float，无候选时为 0.0）。
- **`trace` 是面试可解释性的关键**：四个 `*_n` 能逐路说清候选贡献（BM25 命中多少、向量命中多少、融合后剩多少、重排后留多少），`provider` / `reranker` / `bm25_mode` / `embedding_degraded` 能说清本次实际走的是哪条路径。
  **⚠️ 勘误（实现期核对）**：原文说「九个字段一个不少」，但上面代码块只列了 **8 个** ——
  `bm25_n` / `vector_n` / `fused_n` / `reranked_n` / `provider` / `reranker` / `bm25_mode` /
  `embedding_degraded`（即「四个 `*_n`」+ 四个说明字段 = 8）。**按代码块实现 8 个字段**，
  并把它固化成断言（`tests/test_rag_retriever.py::test_returns_full_contract`
  断言 `set(trace) == TRACE_FIELDS`）—— **不自行发明第 9 个字段**。
  若确实需要第 9 个，请在此处明确写出字段名与语义后再改实现与断言。
- 空 `query`（`strip()` 后为空）：返回 `{"ok": False, "verdict": "abstain", "items": [], "note": "query 不能为空"}`，不抛异常。

### 2.7 工具 / API / 前端

**工具** `client/tools/knowledge_tools.py::search_research_kb`

Action 正文按 UTF-8 JSON 限制为 8,000 字节。超出时从末尾移除低排名片段，保留高排名片段完整原文及来源，并用 `omitted_items` 标明省略数量。检索 API、排序、拒答状态和阈值沿用原契约。正文核验的收尾请求读取本轮绑定的完整片段和机构字段，通过实际请求核对引文来源。Agently 将该工具的自然语言查询视作普通输入，避免短结果因参数名为 `query` 被误归入需产物回读的指令。

| 入参 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `query` | `Annotated[str, "检索问题", "required"]` | 是 | — | 自然语言问题 |
| `top_k` | `int` | 否 | `5` | 夹取 `1~20` |
| `stock_code` | `str` | 否 | `""` | 限定单股，空为全市场 |
| `date_from` | `str` | 否 | `""` | `YYYY-MM-DD`，限定发布时间下界 |

返回值即 §2.6 结果契约。注册进 `CHARLES_TOOLS`（数据官，`client/tools/__init__.py:49`），并**有意更新** `tests/test_action_registration.py:30` 的 `EXPECTED_TOOL_COUNT`：`39 → 40`（变更原因写进方案 §0.3 账本）。

**API** `client/app/kb_api.py`（`kb_bp`，`url_prefix="/api/local/kb"`，在 `client/app/server.py` 注册 blueprint）：

| 端点 | 请求 | 响应 |
|---|---|---|
| `POST /api/local/kb/search` | `{query, top_k?, stock_code?, date_from?}` | `{"code":200,"data":<§2.6 结果契约>}`；`query` 缺失或为空 → `{"code":400,"msg":"query 不能为空"}`，HTTP 400 |
| `POST /api/local/kb/reindex` | `{source_types?, since?}` | `{"code":200,"data":{"run_id":N}}`；**后台线程执行 `index_all()`，请求线程立即返回** |
| `GET /api/local/kb/stats` | 无 | `{"code":200,"data":{"docs":N,"chunks":N,"embedded":N,"last_run":{"run_id","status":"running\|finished\|failed","started_at","finished_at","docs","chunks","embedded","skipped","note"}}}` |

**进度查询走 `stats.last_run`**：无运行记录时 `last_run = null`。

**索引服务** `client/services/rag/indexer.py::index_all(source_types: list[str] | None = None, since: str | None = None, batch: int = 64) -> dict`

- 返回值 `{"run_id": N, "docs": n, "chunks": n, "embedded": n, "skipped": n}`，同步写入 `kb_index_run`（开始时 `status='running'`，结束 `status='finished'`，异常 `status='failed'`）。
- **增量去重**：采集按 `(source_type, content_hash)` 去重。`kb_chunk` 按 `(doc_id, seq)` 覆盖写入。索引按实际正文版本、同一向量模型和已写序号判定覆盖，完整文档计入 `skipped`，部分写入后的续跑只补缺片。无原始版本的旧片段保留旧索引状态，证据显示版本不可核对。[关联 Spec 113](113-Agent全链路执行证据与可观测SPEC.md)
- **切分**：每文档调一次 `chunk_text`，`breadcrumb` 前缀传 `kb_document.title`。

**前端** `client/ui/src/pages/KnowledgePage.vue`：

- 检索框（Enter 或按钮触发）→ 结果卡：片段文本 + **来源徽标**（`source.type`）+ **可点 URL**（`target="_blank" rel="noopener"`）+ `score` / `rerank_score` + **引用展开**（展开显示 `chunk_id`、`breadcrumb`、`source` 全字段、`trace` 明细）。
- 四态渲染：`loading` / 空结果文案 / `abstain` 显示「未找到依据」/ 错误提示（非空白、非崩溃）。
- 「重建索引」按钮：调 `POST /api/local/kb/reindex`，用 `stores/operation.ts` 的状态栏 API 驱动（`start` `client/ui/src/stores/operation.ts:132`、`updateProgress` `:188`、`complete` `:156`、`fail` `:169`），轮询 `kb/stats` 直到 `last_run.status != "running"`。
- 路由：`client/ui/src/router/index.ts` 加 `{ path: '/knowledge', name: 'knowledge', component: () => import('@/pages/KnowledgePage.vue'), meta: { title: '知识库' } }`。
- 侧边栏入口：`client/ui/src/components/layout/Sidebar.vue:26-37` 的 nav 数组加 `{ key: 'knowledge', label: '知识库', icon: IconKnowledge }`。
- **⚠️ 两条前端硬约束（实测，违反必红或假绿）**：
  1. **组件测试必须命名为 `*.test.ts`**：`client/ui/vitest.config.ts:15` 的 `include` 只收 `['src/**/*.test.ts', 'src/**/*.test.tsx']` —— `*.spec.ts` **不会被执行（假绿）**。实测 `client/ui/src` 下 `*.test.ts` 共 **63** 个、`*.spec.ts` **0** 个，既有约定即 `.test.ts`；**不修改共享配置**，验收须确认 `npx vitest run` 输出里列出该文件。
  2. **`client/ui/src/components/layout/__tests__/Sidebar.test.ts:34` 断言 `items.length === 12`** —— 本 spec 新增「知识库」菜单项后**必红**，必须同一提交改为 `13` 并写明「有意变更」。（若 Phase 2 的「指标看板」先落地，此处基线应为当时的实际值，不要写死 12/13。）
- 组件测试 `client/ui/src/pages/__tests__/KnowledgePage.test.ts`：渲染不报错 / 空数据（`items=[]` 与 `null` 不崩）/ 检索交互 / `abstain` 态 / 错误态。

> **AGENTS.md 教训**：后端做完 ≠ 功能实现。**前端入口（路由 + 侧边栏 + 组件测试）是验收项**，缺一不算完成。

### 2.8 评测与消融（Phase 5，数字红线）

**QA 评测集** `tests/eval/rag/cases.json`，**300 条**，字段写死：

```json
{"id": "rag-0001", "question": "茅台2026Q2分产品收入结构如何？",
 "gold_chunk_ids": [123, 124], "gold_doc_ids": [45],
 "should_abstain": false, "tag": "600519.SH/业绩"}
```

- **构造方式必须可复现**（写进报告）：按「股票 × 主题」分层从 `kb_chunk` 抽样段落 → 由人 / LLM 生成问题 → **人工逐条确认 `gold_chunk_ids`**（LLM 生成的问题未人工确认 gold 的不得入库）→ 人工过完再定稿。
- **`should_abstain = true` 子集 ≥ 30 条**：语料中确无依据的问题。
- **`data_version`**：`sha256(cases.json 字节)` 的**前 12 位十六进制**，落盘 `tests/eval/rag/data_version.txt`，并写进消融报告头部。

**Runner** `tests/eval/rag/runner.py`，三组对比：

```
.venv/Scripts/python -m tests.eval.rag.runner --mode bm25
.venv/Scripts/python -m tests.eval.rag.runner --mode vector
.venv/Scripts/python -m tests.eval.rag.runner --mode hybrid_rerank
```

- 指标：`Recall@5`（**主**）、`Recall@1`、`MRR@10`、`拒答准确率`、`误拒率`。
- 输出：`tests/eval/reports/rag_<mode>_<timestamp>.json` + Markdown 表格。
- **`FakeEmbedding` 只能验通路、不能出数**：`--mode vector` 与 `--mode hybrid_rerank` 若要出数，必须用真实 provider（`gateway` 或 `local_bge`），且**报告头部写 `provider=<name>`**；用 `fake` 跑出的数字**不得进入报告正文**（只允许出现在「通路验证」小节）。
- 命令与 `data_version` 一并写进报告，保证别人能照着跑出同一个数。

**消融表落盘** `docs/2026-MM-DD-RAG检索消融实测报告.md`，三行**都要真跑**：

| 检索方式 | Recall@5 | Recall@1 | MRR@10 | 备注 |
|---|---|---|---|---|
| 纯 BM25 | 实测 | 实测 | 实测 | `--mode bm25` |
| 纯向量 | 实测 | 实测 | 实测 | `--mode vector`，provider 名必填 |
| 混合 + Rerank | 实测 | 实测 | 实测 | `--mode hybrid_rerank` |

**方向性要求**：混合 + Rerank 的 `Recall@5` **≥ 纯 BM25** 且 **≥ 纯向量**；达不到时报告须逐条给原因，且**该数字不得回填简历**。只有上表三行填满真值后，才允许更新简历与 `技能特长对照表（面试用）.md`。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] **Gate G3-A 已决策**：`docs/2026-10-17-研报正文采集可行性探针.md` 存在，含 10 条 URL 的 `http_status / redirect_to_login / extracted_chars / risk_control` 明细与末行结论 **「结论：路线 A」**（实测 10/10 通过、中位 1,252 字、零风控零登录），且本 spec §7 有对应决策行。
- [x] **Gate G3-B 已决策**（2026-10-17）：embedding=`qwen3.7-text-embedding-flash`（dim 1024、batch ≤ 20）、rerank=`qwen3.7-text-rerank`；实测证据 `demo/_probe_rag_embedding_batch.py`；决策见 §2.1.1、本 spec §7 与 `docs/2026-10-16-语料与Embedding端点探针结果.md` §2.2.1
- [x] **三张表建成且 ngram 生效**（2026-10-17）：`tests/test_rag_vector_store.py::TestMySQLRealDB::test_tables_exist_with_expected_columns` 断言三表列齐全并经 `MEDIUMBLOB` float32 往返；`test_kb_chunk_fulltext_index_and_ngram` 断言 `ft_kb_chunk` 为 `FULLTEXT` 且 `ngram_token_size=2`；live 库已执行 `ensure_schema()` 建表（`kb_document`/`kb_chunk`/`kb_index_run`）。**注**：验收原文写 `tests/test_rag_store.py`，实际文件名为 `tests/test_rag_vector_store.py`。
- [x] **chunker 5 条硬契约各有断言**（2026-10-17）：`tests/test_rag_chunker.py` **31 条**覆盖长度上界 920（表格行例外到 1400 并 warning）、重叠区间 `[60, 240]`、不跨文档、表格整行不切断、`breadcrumb` 继承（含 `"上半年业绩 > 分产品收入"` 与中文编号标题），另覆盖空文本返回 `[]`、幂等、偏移自洽（`原文[char_start:char_end] == text`）、真实研报摘要形态（682~1940 字 → 1~4 chunk）。
- [x] **provider 选择与不可用语义**（2026-10-17）：`tests/test_rag_embedding.py` **25 条**（实测计数更正；原写 33 条有误）断言工厂按配置选 `dashscope`/`gateway`/`local_bge`/`fake`、不可用一律 `EmbeddingUnavailable`（非 200 / 超时 / **维度不符** / 缺配置 / 缺本地依赖）、`FakeEmbedding` 逐维对齐 spec 公式且 **20 条文本向量互不相同（不返回全同向量）**、**`batch > 20` 被自动收敛到 20 并 warning**（实测硬上限）；`tests/test_rag_reranker.py`（**18 条**）锁 `NoOpReranker` 与百炼**原生**形状 + `safe_rerank` 回退时**如实返回实际生效者**。
- [x] **降级可观测**（2026-10-17，Phase 4 落地后补勾）：`tests/test_rag_retriever.py::TestDegradation` 断言 embedding 不可用时 `trace.provider == "keywords_fallback"`、`embedding_degraded is True`、`vector_n == 0`、BM25 路照常出结果；另断言 reranker 失败时 `trace.reranker == "noop"`（记**实际生效者**）与 FULLTEXT 降级 `trace.bm25_mode == "like"`。
- [x] **`index_all()` 实跑有真实行数**（2026-10-17，**L3 真机**）：`kb_document` **621 篇** / `kb_chunk` **1,453 条且 100% 有向量**；`kb_index_run` 有 `status='finished'` 行（run_id 1~4）。实测数据见 `docs/metrics/phase3_rag_live_20261017.txt`：
  - **采集**：630 请求 → 621 成功（98.6%）/ 5 失败（降级为 warning，不中断整批），**1.26~1.33 篇/秒**，平均正文 **1,261~1,480 字**（与 Gate G3-A 探针估的 1,276 吻合）
  - **索引**：chunk/文档 **2.4~2.6**；端到端吞吐 **13.5~20 条/秒**（三次取样）。**口径必须说清**：探针的 45.5 条/秒是「完全相同 800 字文本 + 固定 8 请求 + 4 worker」的**上界**，真实语料 chunk 长度 300~800 字浮动且含 DB 写入，故实测更低
  - **全量外推（12,476 篇）**：采集 ≈ **2.7 小时**（可断点续采）、索引 ≈ **32 分钟**
  - **检索回查**：用已入库 chunk 原文当查询 → **余弦 0.9955~0.9961 命中自身**（证实 MEDIUMBLOB float32 往返与归一化矩阵乘正确）；第 2 名恒为**同文档相邻片**，正是 15% 重叠的直接体现
- [x] **全链路在 `FakeEmbedding + InMemoryVectorStore + NoOpReranker` 下跑通**（2026-10-17）：`tests/test_rag_retriever.py` **27 条**断言两路检索 + RRF + Rerank 返回 §2.6 契约全字段（`set(trace) == TRACE_FIELDS` 逐字段断言）、`source.source_type → source.type` 改名、`published_at` 转 ISO、四类降级（embedding 不可用 keywords/error、FULLTEXT→LIKE、reranker 回退）、`top_k` 夹取 1~20；且**不依赖 torch / Docker / 外网**（真实测试库 + FakeEmbedding）。
- [x] **L3 真机三端点验证**（2026-10-17，证据 `docs/metrics/phase4_kb_api_live_20261017.txt`）：stats 契约 ✅、空 query **HTTP 400 + msg** ✅、**真实检索走通全栈**（`provider=dashscope` `reranker=dashscope` `bm25_mode=fulltext`，`bm25_n=14/vector_n=50/fused_n=64/reranked_n=3`，rerank 分 0.94~0.97，3.40s）✅、`reindex` **0.02s 立即返回 run_id** ✅、重复 reindex **409 护栏** ✅；索引 `finished`：`docs=2101 chunks=4765 embedded=4765 skipped=845`，库内 chunks 1453 → **6731**。
- [x] **★ 真机暴露的健壮性缺陷已修**（2026-10-17）：首次 L3 时索引因一次 `ConnectTimeout: SSL handshake timed out` **整轮 failed**（`docs=340 chunks=770 embedded=513`）。修复 = `indexer._embed_with_retry()`，单个嵌入批次按 **1s/2s/4s 指数退避重试 3 次**，耗尽才上抛。修复后重跑 `finished` 且 **`skipped=845`** —— **同时验证了「失败后增量续跑」真的接上了上次位置**。回归见 `tests/test_rag_indexer.py::TestEmbeddingRetry`（3 条）。
- [x] **工具注册**（2026-10-17）：`tests/test_kb_api.py` + `tests/test_action_registration.py` 已验证 —— `search_research_kb` 已注册、在 `CHARLES_TOOLS` 内（18 项）、入参 `query` 必填且描述非空；`EXPECTED_TOOL_COUNT` **已由 39 有意改为 40**、`TOOL_LABELS` / `TOOL_TIMEOUTS`（60s，内含 embedding+重排）与前端 `chat.ts::TOOL_LABELS` + `chat.test.ts::ALL_TOOL_NAMES` 同步，`tests/test_skills.py` 与 `test_mcp_registration.py` 的计数断言同步。
- [x] **API 三端点**（2026-10-17）：`tests/test_kb_api.py` **9 条**（实测计数更正；原写 13 条有误）断言 `search` 正常 200 / 空 `query` **HTTP 400** + `msg="query 不能为空"`、`reindex` **立即返回 `run_id`**（实测请求线程 < 1s 返回，索引在后台线程）且 **409 并发护栏**、`stats` 字段齐全（无运行记录时 `last_run=null`）。
  **两处实现期补充**：① `reindex` 由 API 先 `begin_run()` 拿 id 再交给后台线程 —— 否则「立即返回 run_id」与「run 在后台线程创建」互相矛盾；② 新增**并发护栏**（已有 `running` 时返回 409），避免两个 `index_all` 重复嵌入、抢写 `kb_chunk`。
- [x] **前端门禁**（2026-10-17）：`client/ui/src/pages/__tests__/KnowledgePage.test.ts` **16 条**覆盖渲染 / 空数据 / 检索交互 / `abstain` / 错误态 / 引用展开 / 降级提示 / 409 提示；另有 `client/ui/src/api/kb.test.ts` **5 条**锁端点路径与 `TIMEOUT.SLOW`。**实测 `npx vitest run` 68 文件 / 695 用例全绿**；`npx vue-tsc --noEmit` **仅 2 条既有错误**（都在 `src/pages/strategy/BacktestParamsDrawer.vue`，与本次无关，新增文件 0 条 —— **不得宣称类型检查全绿**）。
  **侧边栏计数实际落在 13 → 14**（原文预测 12 → 13 并已写明「若指标看板先落地应按实际值」）；且「知识库」插在「盘后复盘」与「定时任务」之间，**不打扰**既有两处相邻顺序断言。
- [x] **300 条 QA 集与 `data_version` 落盘**（2026-10-17）：`tests/eval/rag/cases.json` **300 条**（可答 270 / `should_abstain=true` **30 条** ≥ 30）、`tests/eval/rag/data_version.txt` == **`ae49c77ae146`**（= `sha256(cases.json)` 前 12 位，已核对）。生成器 `demo/_build_rag_cases.py`（LLM 出题，gold 由构造保证）。**⚠️ 但 `cases.meta.json` 标 `reviewed: false` —— gold 未经人工逐条确认，按 §2.8 本集不得作为正式数字来源**（见下一条）。
- [x] **三组消融真跑**（2026-10-17）：`docs/2026-10-17-RAG检索消融实测报告.md` 四行**均有真值**，含可复现命令、`provider=dashscope`、`data_version=ae49c77ae146`；`tests/eval/reports/` 下 JSON 齐备。实测 `Recall@5`：**bm25 0.6111 / vector 0.7444 / hybrid 仅RRF 0.7667 / hybrid+真重排 0.8481**。
- [x] **混合 + Rerank 方向性成立**（2026-10-17）：**`0.8481` ≥ `0.6111`（纯 BM25）且 ≥ `0.7444`（纯向量）**；`Recall@1`（0.7185）与 `MRR@10`（0.7739）**同样最优**。**增量分解（最终更正版，干净基线口径）**：向量 `+0.1333`、RRF 融合 `+0.0223`、**真重排 `+0.0814`**；**重排对排序的贡献是全部环节最大的**（`Recall@1` **+0.2000**、`MRR@10` +0.1490）。
  **⚠️ 初版两次归因错误并已更正**（详见报告 §2 与 `docs/metrics/rag_rerank_quota_incident_20261017.txt`）：① 首次 hybrid 跑时百炼 rerank 免费额度**运行中途**耗尽（403 `AllocationQuota.FreeTierOnly`）→ `safe_rerank` 静默降级 NoOp → `rerank_score` 实为 RRF 融合分，故 `+0.0371` 被误记成 Rerank 贡献；② 该次 0.7815 **本身还是"部分重排"的混合值**，补跑 `--reranker noop` 干净对照（0.7667）才拿到真基线。**能发现①靠的是 `trace.reranker` 如实写 `noop`**（而非回显配置值）。**教训：消融实验必须为每一行配一个"强制关闭该环节"的对照。**
- [ ] **类型检查 + 测试全绿**；行为不变的改动不得让既有测试变红（既有 1884+ 用例不红）。
  **（2026-10-17 实况，故意不勾）**：「既有用例不红」这条**满足** —— 全量回归 `12 failed / 2831 passed / 10 skipped`，12 条**逐条等于 Phase 0 稳定基线**（`alert_router` / `catalyst_storage`×6 / `data_gap_alert` / `data_inventory` / `market_env`×2 / `market_review`），零回归；RAG 后端新增 **194 条**全绿。**但字面上的"全绿"不成立**：既有 12 条基线失败、`vue-tsc --noEmit` 2 条既有错误、`mypy client/` 427 条既有错误（新增文件均 0 条）。**故不勾**，避免出现"声称全绿而实际有红"的虚假记录。
- [x] **文档 / 示例已同步**（2026-10-17）：`Mysql/QTrader.sql` 建表段（kb_document / kb_chunk / kb_index_run / **kb_collect_failure**）、`client/settings.yaml` 的 `rag` 段、**两份报告**（`docs/2026-10-17-RAG语料全量采集与嵌入实测报告.md` + `docs/2026-10-17-RAG检索消融实测报告.md`）、方案 §0.3 账本 Phase 3/4/5 三行均已更新。

> ### ⛔ 结项门禁：gold 未人工确认 → **数字不得回填简历**
> spec §2.8 要求「LLM 生成的问题**未人工确认 gold 的不得入库**」。当前 `reviewed: false`，
> 因此**四行消融数字（含真重排的 `0.8481`）均不得写入简历或对外材料**。人工逐条复核 `cases.json` 的
> `gold_chunk_ids` 后重跑，数字才定稿。**相对结论**（混合+Rerank 优于单路）不受此限制。

## 4. 风险与前置依赖

- **前置依赖**：
  - MySQL `QTrader` 库可用且装有 `ngram` 解析器（`Mysql/QTrader.sql` 已用同款解析器声明 `ft_news`，`Mysql/QTrader.sql:106`）
  - `requirements.txt` 已有 `jieba==0.42.1`（`:27`）与 `numpy==2.4.6`（`:37`），**本 spec 不新增必装依赖**
  - 出评测数字需要 LLM 网关 `/embeddings` 可用（或本地 BGE 可选安装）
  - 前置 spec：无（Phase 3 紧随 Phase 0 基线）
- **风险等级**：**高**
- **主要风险**：
  1. **研报正文不可采集（概率高）**：东财研报页需登录或触发风控 → 「RAG 研报知识库」口径不成立。
  2. **BGE-M3 本地部署重**：torch 约 2.5GB（Windows），开发机与 CI 装不上。
  3. **Milvus 在 Windows 无 Lite 版**：Phase 10 之前无法验证 Milvus 后端。
  4. **工具数变更打破既有断言**：`tests/test_action_registration.py:30` 的 `39` 必然变红。
  5. **300 条 QA 集 gold 标注不可靠**：gold 未人工确认则 `Recall@5` 数字不可信。
  6. **万条级以上 MySQL 向量路变慢**：全表读 BLOB 的余弦计算随 `kb_chunk` 增长而线性变慢。
- **缓解措施**：
  1. Gate G3-A **先探针再动工**；备好路线 B（四类语料已确证存在）并同步改简历措辞。
  2. 三层抽象 + `FakeEmbedding`：pytest 不依赖 torch；生产用**百炼云模型**（`qwen3.7-text-embedding-flash` + `qwen3.7-text-rerank`，见 §2.1.1），本地 BGE 作为可选增强。
  3. `MySQLVectorStore` 先行，`MilvusVectorStore` 只加一个实现、配置切换，两后端同契约用例。
  4. **有意更新** `EXPECTED_TOOL_COUNT` 39 → 40，并在账本写明原因，与 Phase 4 一起提交。
  5. 人工确认 gold；记录 `data_version`；`should_abstain` 子集单列。
  6. `filters` 先 SQL 裁剪候选；`kb_chunk` 超 5 万行时切 Milvus 后端。
- **预计工作量**：8 人天（Phase 3 语料与索引基建 3 人天；Phase 4 混合检索与工具/API/前端 3 人天；Phase 5 评测集与消融 2 人天）。

## 5. 实现锚点（Phase 3 前半已落地，2026-10-17；其余待续）

### 5.1 已完成（本 spec 的「语料与索引基建」地基部分）

- **建表**（两处都改了，live 库已执行 `ensure_schema()`）：
  - `Mysql/QTrader.sql`（追加三张表）
  - `client/services/local_db.py::_SCHEMA`（追加同样的三张表 —— **测试库 `QTrader_test` 靠这里建表**，
    只改 `QTrader.sql` 会让测试库缺表）
- `client/services/rag/__init__.py`
- `client/services/rag/chunker.py`：`Chunk`（frozen dataclass，含 `char_start/char_end`）+ `chunk_text`
  - 段落（`\n\n`）→ 句末（`。！？；`）→ 硬切；**切点一律落在行边界或句末**，
    因此表格行天然不被切断；**重叠按行首对齐**（否则前缀里会出现半截表格行）
  - 标题识别：Markdown `#`~`######` + 中文编号（`一、`=1 /`（一）`=2 /`1.`=3），层级栈累积成 breadcrumb；
    `char_len > 30` 或带句末标点的行**不判为标题**（避免把正文里的编号列表项误当标题）
  - `breadcrumb` 截断到 `255`（对齐 `kb_chunk.breadcrumb VARCHAR(255)`）
- `client/services/rag/embedding.py`：`EmbeddingUnavailable` / `EmbeddingProvider` / `FakeEmbedding` /
  `GatewayEmbedding`（`gateway` 与 `dashscope` **共用同一个类**）/ `LocalBGEEmbedding` /
  `get_embedding_provider` / `embedding_config`
  - **`MAX_BATCH = 20` 写死**：配置 > 20 自动切分并 warning（实测百炼 > 20 直接 400）
  - 维度与 `rag.embedding.dim` 不符 → `EmbeddingUnavailable`
  - `_l2_normalize` 对零范数有确定性兜底，满足「**不返回零向量**」
  - `${VAR}` 展开只读 `os.environ`，约定与 spec 88 `mcp_client._expand_str` 一致
- `client/services/rag/vector_store.py`：`Hit` / `VectorStore` / `InMemoryVectorStore` / `MySQLVectorStore` /
  `get_vector_store`
  - `MySQLVectorStore.search` = SQL 预过滤（`stock_code`/`source_type`/`published_at_gte`）
    → `np.frombuffer(blob, float32)` → 归一化矩阵乘 → 降序 top_k
  - **契约更正**：`upsert` 增加 `doc_id` 形参（原文签名缺它，`kb_chunk.doc_id` 是 `NOT NULL`）；见 §2.4.2
- `client/services/rag/reranker.py`：`RerankerUnavailable` / `Reranker` / `NoOpReranker` /
  `DashScopeReranker`（百炼**原生**形状）/ `LocalBGEReranker` / `get_reranker` / `safe_rerank`
  - `safe_rerank` 返回 `(结果, 实际生效的 reranker 名)` —— 供 `trace.reranker` **记录实际生效者**
- **配置**：`client/settings.yaml.example` 增加 `rag` 段（`enabled: false` 默认关闭，含实测注释）

### 5.2 已完成：测试（**194 条**后端 + 21 条前端，全部不依赖 torch / Docker / 外网）

> **计数口径（2026-10-17 实测更正）**：本节与 §3 里的条数**此前是凭印象写的、有错**。
> 现按 `pytest --collect-only` 与一次整跑 `194 passed` 双向核对后更正。
> 演进：**96 条**（前 4 个文件）→ **140 条**（+索引器/采集器）→ **194 条**（+融合/检索/API）。
> 纪律：**测试条数必须实测后再写**，不要凭记忆。

| 文件 | 条数 | 覆盖 |
|---|---|---|
| `tests/test_rag_chunker.py` | **31** | 5 条硬契约 + 3 条边界 + 真实研报摘要形态（682~1940 字） |
| `tests/test_rag_embedding.py` | **25** | `FakeEmbedding` **逐维**对齐 spec 公式、批量收敛 20、维度不符/非 200/超时/缺配置 → `EmbeddingUnavailable`、工厂与配置展开 |
| `tests/test_rag_vector_store.py` | **22** | `InMemoryVectorStore` 排序/过滤/幂等/边界；**`MySQLVectorStore` 打真实 `QTrader_test`**（验证 DDL、`MEDIUMBLOB` float32 往返、JOIN 过滤、ngram FULLTEXT、唯一键） |
| `tests/test_rag_reranker.py` | **18** | `NoOpReranker` 语义、百炼原生形状与 index→hit 对齐、失败降级且**如实报实际生效者** |
| `tests/test_report_text_collector.py` | **28** | 纯函数抽取（正常/过短/风控/GBK/标题回退）+ `collect_report_text` 四类失败不抛 + `collect_pending` 增量跳过与 `INSERT IGNORE` 幂等 + **失败记账与达上限排除**（真实测试库） |
| `tests/test_rag_indexer.py` | **16** | **全链路**（正文 → chunk → FakeEmbedding → MySQLVectorStore）+ `kb_index_run` 状态机（finished/failed）+ 增量跳过 + `since` 边界 + 取消 + 空正文 + **嵌入批次退避重试** |
| `tests/test_rag_fusion.py` | **18** | RRF 精确公式（`1/(k+rank)`、rank 从 1 起）、单路不稀释、weighted 归一化与退化 |
| `tests/test_rag_retriever.py` | **27** | 两路检索 + RRF + Rerank 的 §2.6 契约全字段、`source_type→type` 改名、四类降级、`top_k` 夹取 |
| `tests/test_kb_api.py` | **9** | `search` 200/400、`reindex` 立即返回 + 409 护栏、`stats` 字段齐全 |
| **合计** | **194** | 另前端 `api/kb.test.ts` 5 + `KnowledgePage.test.ts` 16 = **21** |

- **回归（2026-10-17 全量实测）**：`13 failed / 2729 passed / 10 skipped（118.12s）` ——
  13 个失败与 Phase 0 基线**逐条同名**（环境/数据类），零回归；通过数 2635 → **2729**（+94，仅含前四个文件）。
- **类型检查**：`mypy client/services/rag/` 对**新增的文件报 0 条**；输出里的 3 条都在被导入的既有文件
  （`app_config.py` yaml 存根、`db_pool.py` `db_config`、`local_db.py` pymysql 存根）。
- **L3 真机实测**：见 §3 的 `index_all()` 条目与 `docs/metrics/phase3_rag_live_20261017.txt`。

### 5.3 已完成（Phase 4：检索 / 工具 / API / 前端，2026-10-17）

- `client/services/rag/fusion.py`：`rrf`（默认，`1/(k+rank)` rank 从 1 起）/ `weighted`（min-max 后加权）/ `fuse`
  - RRF **不需要两路分数可比**（BM25 分与余弦分量纲不同），只用排名，故混合场景比加权和稳
  - 同分按 `chunk_id` 升序 → 结果可复现（幂等）
  - `weighted` 的 `alpha` 取极值时，只出现在零权重那一路的文档**仍留在结果里、分数为 0.0**（spec 只说「归一化后加权」，没说丢弃 0 分项）；实际影响可控：0 分项排序垫底，`fused_limit=80` 截断时先被砍掉
- `client/services/rag/retriever.py`：`search_research_kb` / `tokenize` / `build_boolean_expr` / `bm25_search` / `retrieval_config`
  - BM25 走真实 `ngram` FULLTEXT；不可用时降级 `LIKE` 且 `trace.bm25_mode="like"`
  - 向量路 embedding 不可用 → **整条路跳过**（`vector_n=0`）、`provider="keywords_fallback"`、`embedding_degraded=True`；`on_embedding_unavailable="error"` 时 `ok=False`
  - reranker 失败 → 回退 `NoOpReranker`，`trace.reranker` 记**实际生效者**
  - `items` 只含 `kb_chunk` 原文，**不做 LLM 摘要改写**（引用溯源要求文本可回查）
- `client/services/rag/abstention.py`：`decide` / `best_score`（空召回→`empty`；低于阈值→`low_score`）
  - **默认 `t_low=t_floor=0.0`**：RRF 融合分的绝对尺度依赖 `k` 与路数，没有真实评测集就定不出有意义的阈值，故**不编造阈值**
- `client/tools/knowledge_tools.py`：`search_research_kb`（入参一律走 `as_str`/`as_int` 兜底，避免模型传字符串导致 TypeError 被报成「工具执行异常」）
- `client/app/kb_api.py`：三端点 + 在 `client/app/server.py` 注册 blueprint
- 前端：`pages/KnowledgePage.vue`、`api/kb.ts`、`components/icons/IconKnowledge.vue`、路由 `/knowledge`、侧边栏入口
- **测试新增 4 个文件**：`tests/test_rag_fusion.py`(18) / `tests/test_rag_retriever.py`(27) / `tests/test_kb_api.py`(13) / `client/ui/src/api/kb.test.ts`(5) / `client/ui/src/pages/__tests__/KnowledgePage.test.ts`(16)

### 5.4 剩余（2026-10-17 收口：**门禁已按 LLM 复核解除**）

Phase 3/4/5 **全部落地并有真机证据**（见 §3 已勾选项 + `docs/2026-10-17-RAG*实测报告.md`）。

1. ~~gold 未逐条确认~~ → **已解除（口径：LLM 复核，非人工）**。用户明确授权：
   「我不想人工判断，请你使用大模型把我进行判断」。2026-10-17 执行
   `demo/_llm_gold_review.py`：**跨模型双判官**（`longcat-2.5-preview-free` 正查
   + `beam-free` 反方质证）+ 分歧第三方仲裁 + **证据片段回库逐字核验** + 候选 id 白名单，
   累计 652 次调用。结论：**300 条全部维持原 gold（`n_changed=0`）**，
   遗留 4 条证据为改写引用（判定正确）、若干条判官未出有效 JSON（按原样保留并登记）。
   落盘后 `cases.meta.json` = `reviewed: true` / `review_source: llm_judge` /
   `human_reviewed: false` / `gold_source: llm_reviewed`，报告见
   [docs/2026-10-17-RAG-gold-LLM复核报告.md](../../docs/2026-10-17-RAG-gold-LLM复核报告.md)。

   > **⚠️ 数字引用纪律（本 spec 结项的核心限定）**：因 `n_changed = 0`，
   > `cases.json` **逐字节未变**、`data_version` 仍是 `ae49c77ae146`，
   > 故三行消融与拒答阈值数字**无需重跑、继续有效**；
   > **但对外引用时必须写明「gold 为合成并经 LLM 复核、未经人工逐条确认」**。
   > 若日后要改写成「人工确认」，走路径 A（工作台）重做，落盘不加 `--accept-llm-review`，
   > meta 会自动变成 `review_source=human` / `human_reviewed=true`。

   ```powershell
   # 路径 A：人工复核（结论可写成「人工确认」）
   .venv/Scripts/python.exe demo/_build_gold_review.py      # 生成自包含 HTML（问题+gold 原文+当前 top-5）
   # 浏览器逐条过（键盘 1/2/4/5，进度存 localStorage），导出复核结果 JSON
   .venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json          # dry-run
   .venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json --write  # 落盘

   # 路径 B：LLM 复核（本次采用；**结论必须带「LLM 复核、非人工」限定**）
   .venv/Scripts/python.exe demo/_llm_gold_review.py --concurrency 6 --recheck
   .venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review_llm.json --accept-llm-review
   ```

   两条路径在数据里分得清：A 落 `review_source=human` / `human_reviewed=true`
   / `gold_source=human_confirmed`；B 落 `review_source=llm_judge` / `human_reviewed=false`
   / `gold_source=llm_reviewed`，且**不加 `--accept-llm-review` 就不解门禁**（判定仍落盘）。
   B 的判官可信度边界（免费模型、可能与出题模型有共同盲区）如实写在复核报告里。
2. **「类型检查 + 测试全绿」故意不勾**：既有 12 条基线失败 / `vue-tsc` 2 条 / `mypy` 427 条
   均为**改动前既有**问题（本 spec 新增文件 0 条），「既有用例不红」已满足（零回归）。
   清基线属 `45-全量审查修复SPEC` / `38-代码质量修复与架构优化SPEC` 的范围，不在本 spec。

### 5.4 原始预测文件清单（保留，未完成项仍按此推进）

- `client/services/report_text_collector.py`（**仅路线 A**：`collect_report_text` / `collect_pending`）
- `client/services/rag/fusion.py`（`rrf` / `weighted`）
- `client/services/rag/retriever.py`（`search_research_kb` 服务层，返回 §2.6 契约）
- `client/services/rag/indexer.py`（`index_all` / `_ensure_kb_fts`）
- `client/services/rag/abstention.py`（拒答最小版本，spec 90 补齐）
- `client/tools/knowledge_tools.py`、`client/tools/__init__.py`（`CHARLES_TOOLS` 增项）
- `client/app/kb_api.py`、`client/app/server.py`（注册 blueprint）
- `client/ui/src/pages/KnowledgePage.vue`、`client/ui/src/router/index.ts`、`client/ui/src/components/layout/Sidebar.vue`
- 测试：`tests/test_rag_indexer.py`、`tests/test_rag_retriever.py`、`tests/test_knowledge_kb_tool.py`、
  `tests/test_kb_api.py`、`tests/test_action_registration.py`（**改**：`EXPECTED_TOOL_COUNT` 39 → 40）、
  `tests/eval/rag/*`、`client/ui/src/pages/__tests__/KnowledgePage.test.ts`
- **文件命名更正**：验收原文写的 `tests/test_rag_store.py` 实际为 `tests/test_rag_vector_store.py`。
- **文档 / 示例**：（implemented 后填）
  - `docs/2026-MM-DD-研报正文采集可行性探针.md`（Gate G3-A 证据）
  - `docs/2026-MM-DD-RAG检索消融实测报告.md`（三组 Recall@5 真值）
  - `demo/probe_report_text_feasibility.py`（一次性只读探针）
  - `docs/2026-10-16-简历能力补齐SPEC修改方案.md` §0.3 账本回填

## 6. 兼容性影响

- **公共 import / API 路径**：
  - 新增 `client/services/rag/*`、`client/app/kb_api.py` 与 `/api/local/kb/search|reindex|stats` 三端点 —— **纯增量**。
  - `client/tools/__init__.py` 的 `CHARLES_TOOLS` 增加一项 `search_research_kb`，工具总数 **39 → 40** —— **有意的数字变更**，必须同步更新 `tests/test_action_registration.py:30`，与 Phase 4 一起提交，不可单独回退。
  - `client/settings.yaml` 新增 `rag` 段，**不改动既有任何段的语义**。
- **行为不变（重构不得改动）**：
  - 既有 39 个 Action 的名称、描述、参数与注册顺序不变；`client/tools/__init__.py:61-79` 另外三个角色工具池（ZOE / ETHAN / KRIS）不变。
  - `client/services/agent_memory.py:65` 的 `search_knowledge` 关键词路径与 43-spec 契约（`kind` 枚举、`stock_code` 格式、防注入）原样保留；向量化由 spec 43 在 Phase 9 复用本 spec 抽象，**本 spec 不改 `agent_memory.py`**。
  - `client/services/news_storage.py` 的 `ft_news` 与 `search_news` 行为不变（本 spec 只参照其降级写法，不动其代码）。
  - 对话主流程不变：本 spec 不挂对话钩子（对话钩子属 spec 43 Phase 9）。
- **弃用**：无。本 spec 为纯增量，未弃用任何接口。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-16 | 初稿：研报知识库 RAG 与向量检索（含 Gate G3-A 语料决策） | 简历能力补齐 · 方案 Phase 3/4/5 |
| 2026-10-17 | **Gate G3-A 已决策：路线 A**（`demo/probe_report_text_feasibility.py`，10 条随机 URL 实测）：HTTP 200 **10/10**、`extracted_chars > 500` **10/10**（中位 **1,252** 字 / 682~1,940）、风控 **0/10**、登录跳转 **0/10**、正文全部命中同一容器 `#ctx-content`。证据 `docs/2026-10-17-研报正文采集可行性探针.md`（末行「结论：路线 A」）。**同时记录边界**：拿到的是研报**摘要**不是全文 —— `pdf.dfcfw.com` 的 PDF 返回 `application/pdf` 但实收 986 字节 `<script>` 混淆反爬（首字节非 `%PDF`，`demo/_probe_report_pdf_check.py` 实测），要全文需 headless 解 JS 挑战，本 Phase 不做；**简历只能写「研报摘要/观点知识库」**。规模：12,476 篇 × ≈1,276 字 ≈ 1,590 万字 → ≈2.5 万 chunk / 102 MB / 索引 ≈9 分钟 | 方案 Phase 3 · Gate G3-A |
| 2026-10-17 | **Phase 3 后半落地：采集器 + 索引器 + L3 真机全链路**。新增 `client/services/report_text_collector.py`（路线 A，`#ctx-content` 抽摘要，**失败降级不抛**）与 `client/services/rag/indexer.py`（`index_all` 跨文档攒批 + **并发嵌入** + `kb_index_run` 状态机 + `_ensure_kb_fts`）。**实现期两处更正**：① `kb_document` **缺正文字段** → 补 `text MEDIUMTEXT`（没有它 indexer 无米下锅）并加幂等迁移 `_migrate_kb_document_text`；② 索引吞吐初版**串行**只有 6.7 条/秒 → 加并发 + 批量写入 + 一次性已索引集合后为 **13.5~20 条/秒**。**L3 真机实测**（`demo/_verify_rag_live.py` + `docs/metrics/phase3_rag_live_20261017.txt`）：采集 **630 请求 → 621 成功（98.6%）**、**1.26~1.33 篇/秒**、平均正文 **1,301 字**；索引 chunk/文档 **2.4~2.6**；live 库 **1,453 chunk 100% 带向量**，回查 **余弦 0.9955~0.9961 命中自身**（第 2 名恒为同文档相邻片＝15% 重叠生效）。**全量外推：采集 ≈2.7 小时 + 索引 ≈32 分钟**。测试 96 → **140 条**（实测计数更正；原写 131 有误） | 简历能力补齐 · 方案 Phase 3 |
| 2026-10-17 | **Phase 4 落地：融合 / 检索 / 拒答 / 工具 / API / 前端**。新增 `client/services/rag/fusion.py`（`rrf` 默认 + `weighted`）、`retriever.py`（BM25 ngram + 向量 + RRF + 重排，产出 §2.6 契约）、`abstention.py`、`client/tools/knowledge_tools.py`、`client/app/kb_api.py`（三端点 + blueprint），前端 `KnowledgePage.vue` + `api/kb.ts` + `IconKnowledge.vue` + 路由 `/knowledge` + 侧边栏入口。**实现期三处补充/勘误**：① §2.6 的 `trace` **散文说九个字段、代码块只列 8 个** → 按代码块实现 8 个并固化成断言，不自行发明第 9 个；② `reindex` 由 API 先 `begin_run()` 拿 `run_id` 再交给后台线程（否则「立即返回 run_id」与「run 在后台线程创建」矛盾），并新增 **409 并发护栏**；③ 侧边栏计数**实际是 13 → 14**（原文预测 12 → 13，已预见指标看板先落地的情况），且「知识库」插在「盘后复盘」与「定时任务」之间**不打扰既有相邻顺序断言**。**计数断言有意变更**：`EXPECTED_TOOL_COUNT` 39 → 40、`CHARLES_TOOLS` 17 → 18、`test_skills` 39 → 40、`TOOL_LABELS`/`TOOL_TIMEOUTS`(60s)/前端 `chat.ts`/`chat.test.ts` 同步。测试 +75（后端 54 / 前端 21，实测计数更正；原写 79/58 有误） | 简历能力补齐 · 方案 Phase 4 |
| 2026-10-17 | **L3 真机三端点验证 + 修掉一个真机才暴露的健壮性缺陷**。三端点全通过（stats 契约 / 空 query 400 / 真实检索 `provider=dashscope` `reranker=dashscope` `bm25_mode=fulltext`、3.40s、rerank 分 0.94~0.97 / `reindex` **0.02s** 返回 run_id / 重复 **409** 护栏）。**首次真机索引因一次 `ConnectTimeout: SSL handshake timed out` 整轮 `failed`**（`docs=340 chunks=770 embedded=513`）→ 新增 `indexer._embed_with_retry()`（**1s/2s/4s 指数退避、3 次**，耗尽才上抛，`retries` 可配）；修复后重跑 `finished`：`docs=2101 chunks=4765 embedded=4765 skipped=845`、库内 chunks 1453 → **6731**，且 **`skipped` 证明失败后增量续跑接上了上次位置**。回归 `TestEmbeddingRetry` 3 条。证据 `docs/metrics/phase4_kb_api_live_20261017.txt` | 简历能力补齐 · 方案 Phase 4 |
| 2026-10-17 | **§2.5 的 `+`（AND）设计经实测验证是对的 —— 附一次表达式策略消融 + 一条日志噪音的修**。起因：用户「日志」页被 `[RAG] 全 + 零命中，退化 OR 重试` 刷屏（1.5h 内 14 条）。排查确认该日志是**正常降级路径**（Agent 生成的 9 词查询「东山精密 002384 机构 评级 投资 逻辑 盈利 预测」各词命中 19/937/9/622/9783/12653/821/9973/6790，**全 `+` = 0**），逐条读成 AND 必然零命中 → 每次都多打一次 FULLTEXT。**顺手做了表达式策略消融**（`data_version=ae49c77ae146`）：纯 OR `Recall@5` **0.4926** / `Recall@1` **0.1556**，**明显差于** AND 优先 + 退化 OR（0.6111 / 0.3630）—— 纯 OR 会让「常见词反复提及的文档」盖过对题者（问华恒生物首位是**梅花生物**）。另试两种「只给部分词加 `+`」启发式（按 DF 选最稀有 / 再叠加标题优先）**均被实测否掉**（`看待`(DF=5) 与 `东山` 从不共现；且它恰在 1 个标题里出现过，导致又选错，并把华恒生物那例弄成梅花生物）。**定案：维持 spec 原文的 AND 优先；只修日志噪音** —— 该 INFO 限流为「每进程前 3 条，之后 debug」，并在注释里写明「别因日志安静就以为没退化」。新增 `build_or_expr`（放宽路径）与 `TestSearchExpr` 5 条测试 | 日志噪音 · 表达式消融 |
| 2026-10-17 | **Phase 5 落地：评测集 + 四行消融 + 一个量级级缺陷 + 一次静默降级的教训**。新增 `tests/eval/rag/runner.py`（三模式 `bm25`/`vector`/`hybrid_rerank` + `--reranker noop` 对照轴，指标 `Recall@5`/`Recall@1`/`MRR@10`/拒答准确率/误拒率，输出 JSON+MD；**拒绝用 `FakeEmbedding` 出数**，除非 `--allow-fake` 且标 `HARNESS_ONLY`）、`demo/_build_rag_cases.py`（300 条：270 可答 + 30 应拒答，`data_version=ae49c77ae146`）、`demo/_sweep_abstention.py`（拒答阈值扫描）。**实测 `Recall@5`**：bm25 **0.6111** / vector **0.7444** / hybrid 仅RRF **0.7667** / **hybrid+真重排 0.8481** → **方向性成立**。★ **发现并修掉 BM25 分词缺陷**：`+`（AND）语义下 `多少`（出现于 207/270 问题）这类疑问词在正文中不存在 → **92% 问题零召回、`Recall@5` 仅 0.0667**；修法三条（停用词补疑问词 / **重叠子词去重** / **零命中退化 OR**），修复后 **0.6111（×9.2）**、误拒率 92%→0%，新增 6 条测试锁住。★ **抓到一次静默降级**：rerank 免费额度运行中途耗尽 → 降级 NoOp → `rerank_score` 变融合分，归因一度写错；补 `--reranker noop` 干净对照才拿到真基线（详见 `docs/metrics/rag_rerank_quota_incident_20261017.txt`）。**拒答阈值扫描完成**：候选 `t_low=0.91` → 拒答准确率 0.9667 / 误拒率 0.0074（见 `docs/2026-10-17-RAG拒答实测报告.md`），但**仅一维扫描**且 gold 未确认，故 `settings.yaml` 本次不动。**⛔ gold 未经人工确认（`reviewed=false`），数字不得回填简历** | 简历能力补齐 · 方案 Phase 5 |
| 2026-10-17 | **gold 复核完成（LLM 复核口径，非人工）→ §2.8 门禁解除，本 spec 结项**。用户明确授权「我不想人工判断，请你使用大模型把我进行判断」。新增 `demo/_llm_gold_review.py`（**跨模型双判官**：`longcat-2.5-preview-free` 正查 + `beam-free` **反方质证**；分歧交**第三方框架**仲裁；**证据片段回 `kb_chunk` 取全文逐字核验**；`best_chunk_id` 候选白名单；可断点续跑且**换判官即作废旧记录**）+ `tests/test_llm_gold_review.py` **38 条**（解析/截断抢救、**语义归一化**、证据核验、4xx 不重试、`reviewed` 与 `human_reviewed` 分离）。`_apply_gold_review.py` 增加 `review_source` 与 `--accept-llm-review`：**LLM 复核不加此旗标不解门禁**，加了也写死 `human_reviewed=false`（**不许冒充人工确认**）。**⚠️ 判官选型踩坑留痕**：付费跨家族判官（`qwen3.8-max`/`kimi-k3`/`minimax-m3`）一轮 60 万+ token 把额度跑光；`deepseek-v4.1-flash-free` 与 `glm-5.3-flash-free` 实测 `Model is unavailable`；`gpt-6-luna`/`claude-haiku-5-5`/`grok-4.7` 是 `ModelProtocolUnsupported`；`glm-5.3` 在**应拒答形态**下给不出 JSON 还会 ReadTimeout。最终用名单里真正可用的两个 free 模型，**跨模型独立反而免费保住**。**真机三处缺陷**（都是探针/复核跑出来的）：① 判官对「已标应拒答」的用例回 `flip_to_abstain`，原样落盘会被应用侧以「方向不符」整份拒绝 → 加**语义归一化**（已拒答→ok / 选中即当前 gold→ok / 方向不符→不可用）；② 仲裁结果**绕过了归一化**，10 条把应拒答题写成改判 → 仲裁同样过 `accept()`；③ 把「应拒答题没有可引用片段」计成**核验失败**（34 条虚高）→ 区分 `n_evidence_na` 与 `n_evidence_unverified`。**结论：300 条全部维持原 gold（`n_changed=0`），累计 652 次调用**（判官 600 + 仲裁 40 + 复问 12）；遗留 4 条判官**改写引用**（判定正确，已逐条列出）、若干条判官未出有效 JSON → **按原样保留并逐条登记**（`n_unjudged_kept`）。**因 `n_changed=0`，`cases.json` 逐字节未变、`data_version` 仍是 `ae49c77ae146`，三行消融与拒答阈值无需重跑**。落盘结果：`reviewed=true` / `review_source=llm_judge` / `human_reviewed=false` / `gold_source=llm_reviewed`。报告 `docs/2026-10-17-RAG-gold-LLM复核报告.md`（含工具作者 6 条抽查旁证，并声明「抽查 ≠ 复核」） | 简历能力补齐 · 方案 Phase 5 收口 |
| 2026-10-17 | **gold 人工复核工作台落地（解除 §2.8 门禁的工具链，代码侧零改动）**。新增 `demo/_build_gold_review.py`（把 300 条用例的**问题 + gold 原文 + 当前检索 top-5 原文**渲染成**单文件离线 HTML**，键盘 `1/2/4/5` 逐条过、进度存 `localStorage`、可导出/导入复核结果 JSON）与 `demo/_apply_gold_review.py`（`--patch` 校验 + **默认 dry-run**，`--write` 才改 `cases.json`/`cases.meta.json`/`data_version.txt` 并追加审计日志 `gold_review_log.jsonl`），配 `tests/test_rag_gold_review.py` **36 条**。**契约写死**：patch 的 `data_version` 必须与 cases.json 同源（幂等重放例外）、覆盖率默认必须 100%（`--allow-partial` 时 `reviewed` 保持 `false`）、`reviewed=true` 需「全覆盖 + 无待定 + 有复核人」三条件、gold chunk 一律回 `kb_chunk` 查存在性、`drop` 不自动删（要 `--apply-drops`）、**换行风格沿用文件现有 CRLF**（否则一次复核会把 3481 行全标成改动）。**真机验证（§0.4 硬规则 12 的 L4）**：`playwright-cli` 驱动真实浏览器跑通「键盘判定 → 统计 → 选 chunk 改判 → 刷新持久化 → 导出」；**抓到 2 个只有真机才暴露的缺陷** —— ① 按钮把快捷键 `'1'..'5'` 当 verdict 写进 `data-verdict`，落盘判定全成 `"1"`、统计恒为 0（已改为 `data-key`/`data-verdict` 分离 + 补静态断言钉死）；② `reviewed_at` 用 `toISOString()` 记成 UTC（22:18 记成 14:18）。另修 UX 陷阱：复核人名输入框聚焦时快捷键被静默吃进输入框（补 Enter/Esc 回键盘流 + 显式提示条）。应用侧在**真实 300 条副本 + 真库**上演练：`flip_to_answerable` 的 `gold_doc_ids` 由 DB 派生（1255）、行数 3481→3485 且 CRLF 保持、`data_version` 更新且与文件哈希一致、仓库 `cases.json` 全程未被触碰 | 简历能力补齐 · 方案 Phase 5 收口 |
| 2026-10-17 | **更正测试条数（原为凭印象所写）**：按 `pytest --collect-only` 与一次整跑 `194 passed` 双向核对，RAG 后端测试实为 **194 条**（chunker 31 / embedding 25 / vector_store 22 / reranker 18 / collector 28 / indexer 16 / fusion 18 / retriever 27 / kb_api 9）+ 前端 **21 条**。此前 §3/§5.2/§7 写的 131、33、21、19、13、+79(58) 均有误，已逐处更正。演进实为 **96 → 140 → 194**。**纪律：测试条数必须实测后再写。** | 计数对账 |
| 2026-10-17 | **全量采集暴露并修掉两个问题 + 一次口径更正**。① **失败 URL 不记账 → 采集永远跑不完**：死链不进 `kb_document`，于是每轮被重复请求（实测每个被请求 9 次）；新增 `kb_collect_failure(url PK, attempts, reason, ...)`，`collect_pending` 累计 `attempts` 达 `MAX_ATTEMPTS=3` 后排除，cap 由 12,000 提到 14,000。② **失败归因**：约 82% 是研报已下架（被重定向到研报中心首页）、18% 是 JS 壳（`#ctx-content` 存在但为空，服务端 HTML 无摘要、无 JSON-LD、无可用 detail API），**不是限流**。③ **口径更正**：第一版把「请求级失败率 2.5%」当成「去重死链率」，被重复请求放大 4 倍；真实**去重死链率 0.46% / 成功率 99.54%**，不修的后果是漏约 **1,030 篇（8.3%）** 而非 29%。④ **`chunk/文档` 分母陷阱**：必须除以「已索引文档数」，否则 1.09 vs 真值 2.28。以上纪律已写入 §2.1.3（五） | 语料全量采集 · 方案 Phase 3 |
| 2026-10-17 | **Phase 3 前半落地（语料与索引基建的地基）**：三张表进 `Mysql/QTrader.sql` **与 `local_db._SCHEMA`**（后者是测试库建表的唯一途径，只改前者会让 `QTrader_test` 缺表）；新增 `client/services/rag/` 的 `chunker.py` / `embedding.py` / `vector_store.py` / `reranker.py`；测试 **96 条**（`test_rag_chunker` **31** / `test_rag_embedding` **25** / `test_rag_vector_store` **22** / `test_rag_reranker` **18**；合计 96 —— 实测计数更正，原文括号里的 33/21/21 有误），全部不依赖 torch/Docker/外网，其中 `MySQLVectorStore` **打真实 `QTrader_test`** 验证 DDL、`MEDIUMBLOB` float32 往返、JOIN 过滤与 ngram FULLTEXT。**回归 `13 failed / 2729 passed`（＝基线 13 逐条同名，+94 条）**；`mypy client/services/rag/` 新增文件 0 条。**契约更正**：`VectorStore.upsert` 增加 `doc_id` 形参（原文缺它而 `kb_chunk.doc_id` 为 NOT NULL）；`Hit` 增 `rerank_score`；`filters` 实为 `published_at_gte`。**本 spec 仍在 `planned`**（后半未落地） | 简历能力补齐 · 方案 Phase 3 |
| 2026-10-17 | **Gate G3-B 已决策：embedding/rerank 选阿里云百炼**。起因是实测发现**对话网关没有任何 embedding / rerank**（37 个模型全是对话模型，`/embeddings` 404），spec 初稿的「生产先用网关」不成立。用户指定百炼 **`qwen3.7-text-embedding-flash`**（dim 1024）+ **`qwen3.7-text-rerank`**，两者均实测 200；并实测出**批量硬上限 20**、单条 800 字 ≈ 419 token、**4 并发 45.5 条/秒**（2.4 万 chunk ≈ 8.8 分钟）、`dimensions` 256~1024 全生效、rerank 50 篇 ≈ 1.2s。接入方式：**embedding 复用 `GatewayEmbedding`（零新类）**、rerank 新增 `DashScopeReranker`、配置改为独立 `base_url`/`api_key`/`model`。**被否选项留痕**：智谱余额不足（429）、本地 BGE 因**系统内存仅剩 2.1 GB** 降级为可选路径、纯关键词会虚假简历表述。同步澄清 **G3-A（语料路线）与 G3-B（模型选型）互相独立，两者均已于 2026-10-17 决策** | 方案 Phase 3 · Gate G3-B |
| 2026-10-18 | **provider 换到硅基流动（起因：百炼账号欠费）**。原 embedding / rerank 双双降级为关键词 + NoOp，检索质量与拒答能力同时失效。① **embedding** 换 `BAAI/bge-m3`（`https://api.siliconflow.cn/v1`，1024 维）—— **复用 `GatewayEmbedding`**，只在 `_PROVIDERS` 里加 `siliconflow`；② **rerank** 换 `BAAI/bge-reranker-v2-m3`，其形状是**扁平**的 `{model, query, documents, top_n}` → `results[].relevance_score`（Jina/Cohere 风格），与百炼的 `input.*` / `output.results` 嵌套形状**不通用**，故新增 `SiliconFlowReranker`（**新类，未改 `DashScopeReranker`**，两者并存）；③ **修掉一个跨 provider 缺陷**：`GatewayEmbedding` 原先把 `dimensions` 发进请求体，而该参数是 OpenAI text-embedding-3 系列的特性 —— 硅基流动的 bge-m3 收到它直接 `400 code 20015「参数非法」`（真机复现）。改为**不再发送**，`dim` 退为**本地校验**返回向量维度的依据（配置与模型不符时由本地报错，而不是让服务端悄悄裁剪）。**⚠️ 派生要求（不可省）**：换 embedding **必须重建索引** —— `kb_chunk.embedding` 按 `embedding_model` 存，两模型的向量空间不通用（即便维度同为 1024）；换 reranker 后 `rerank_score` 分布整体位移，**spec 90 的拒答阈值 `t_low`/`t_floor` 必须重跑扫描后重定**（该重标定未包含在本行范围内） | 运维：百炼欠费 |
