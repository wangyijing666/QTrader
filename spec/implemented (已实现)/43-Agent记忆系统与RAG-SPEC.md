# Agent 记忆系统与 RAG SPEC

- **状态**：implemented（2026-10-21 复核：仅剩真实流量观察归档质量，属运行观测项，不计为代码待办）
- **领域**：ai-agent
- **更新于**：2026-10-19
- **负责人**：QTrader

> **当前一句话**：知识表、服务层、三个 API 端点、归档判官、向量检索、3 个 Agent 工具、对话钩子与前端页面均已落地并有测试。
> 剩余是把 `memory.auto_archive` 按需打开跑一段真实流量，确认归档质量（模型是否只提取用户自己的结论）。

---

## 1. 背景与目标

AI 对话智能体仅有 JSONL 会话持久化，无法积累用户交易风格与投研结论，每次对话「失忆」。本 spec 的目标是让 Agent 能沉淀并复用历史结论：

1. **归档判官**：从对话中提取可沉淀知识；
2. **记忆知识库**：MySQL 持久化 + 检索，支撑 RAG 检索增强回答；
3. 让 Agent「越用越懂你」。

---

## 2. 项目实况（2026-10-19 复核）

### 2.1 已落地

| 模块 | 文件 | 现状 | 测试 |
|---|---|---|---|
| 数据表 | `Mysql/QTrader.sql` + `client/services/local_db.py` | `agent_knowledge` 已建，含 `idx_kind` / `idx_stock` | — |
| 服务层 | `client/services/agent_memory.py` | `save_knowledge` / `list_knowledge` / `search_knowledge` / `archive_sessions` | `tests/test_agent_memory.py` 10 条 |
| API | `client/app/memory_api.py`（`memory_bp`，`/api/local/memory`） | `GET ""` 列表、`POST ""` 新增、`GET /search` 检索 | — |

已落地的行为：

- `save_knowledge(kind, content, stock_code, tags, source_session, source) -> int`；`kind` 非法归 `summary`；空内容抛 `ValueError`；
- `list_knowledge(kind, stock_code, page, page_size)` 返回 `{total, page, page_size, items}`，按 `id DESC`；
- `search_knowledge(query, top_k, stock_code)` 为**纯关键词检索**：空格分词 → `content` / `tags` 的 `LIKE` 命中 → 命中数打分（`stock_code` 命中 +0.5）→ 取前 100 条打分 → 返回 `top_k`。

### 2.2 两处「看起来已实现、实际不可用」（2026-10-19 已修复）

这两处曾让 `archive_sessions` 在不注入 `extractor`、不 monkeypatch `_recent_sessions` 时
要么静默返回 0、要么直接抛异常。**修复后由 `tests/test_memory_archive.py` 的 6 条真实路径用例锁定**。

**缺陷一：默认提取器调用了不存在的函数**

`agent_memory.py::_llm_extract` 写的是：

```python
from client.services.llm_client import chat_completion
raw = chat_completion(prompt)
```

`client/services/llm_client.py` 中**没有 `chat_completion`**，只有 `call_llm(system, user_prompt, ...)`。结果是 `ImportError`，被 `archive_sessions` 的 `except Exception` 吞掉并打 warning「归档会话失败」，函数静默返回 0。

**修复契约**：改用 `call_llm`，system 提示词与 user 提示词分离；解析失败返回 `[]` 而不是抛；抽出的每条必须校验 `content` 非空、`kind` 合法（非法归 `summary`）。

**缺陷二：读取会话的方式拿不到消息**

`agent_memory.py::_recent_sessions` 写的是：

```python
from client.app.chat_api import list_sessions
data = list_sessions() or []
if isinstance(data, dict):
    data = data.get("sessions") or []
return list(data)[:limit]
```

但 `chat_api.list_sessions` 是 **Flask 视图函数**，返回的是 `jsonify(...)` 的 `Response`，不是 `list[dict]`；且它的 `data` 只有会话摘要（`key/title/created_at/updated_at/msg_count`），**不含消息正文**。于是：

- `isinstance(data, dict)` 为假，`list(data)` 迭代出的是 response body 的 `bytes`；
- 循环里 `_session_text(sess)` 对 `bytes` 调 `.get()` → `AttributeError`，**直接抛出**（该处不在 try 内）。

**修复契约**：改为调用 `chat_api._load_session_messages(session_id)`（返回 `(meta, messages)`，带完整消息）；会话列表由 `_ensure_sessions_loaded()` + `agent.sessions` 的键获取，或直接遍历 `_SESSION_DIR` 下的 JSONL 文件按修改时间倒序。**不得调用 Flask 视图函数**。

### 2.3 与 89-SPEC 的关系

89-SPEC（研报知识库 RAG，已实现）提供了 `client/services/rag/` 三层基建：

- `embedding.py::get_embedding_provider()` → `EmbeddingProvider.embed(texts)`
- `vector_store.py::get_vector_store()` → 但其 `MySQLVectorStore` **绑定 `kb_chunk` 表**，不能直接用于 `agent_knowledge`
- `reranker.py` / `abstention.py` / `retriever.py` 均围绕研报语料设计

因此「复用 89 的向量能力」在**嵌入层**成立，在**存储与检索层**不成立。向量检索的落法见 §3.3 的三个选项。

另注：`knowledge_tools.py` 已被 89 占用（现为 `search_research_kb`），本 spec 的 2 个 Action **不能写进同一文件**，见 §3.4。

---

## 3. 契约

### 3.1 数据模型（已落地，扩展一项）

```sql
CREATE TABLE IF NOT EXISTS agent_knowledge (
  id INT AUTO_INCREMENT PRIMARY KEY,
  kind VARCHAR(20) NOT NULL,           -- insight / rule / lesson / summary
  content TEXT NOT NULL,
  stock_code VARCHAR(20) DEFAULT NULL, -- 600519.SH
  tags VARCHAR(255) DEFAULT '',
  source_session VARCHAR(64) DEFAULT '',
  source VARCHAR(20) DEFAULT 'manual', -- manual / archivist / review
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_kind (kind), KEY idx_stock (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

**不变量**：

- `kind` 只接受 `insight` / `rule` / `lesson` / `summary`，非法值归 `summary`；
- `stock_code` 格式为 `600519.SH`（空串存 `NULL`）；
- `source` 只接受 `manual` / `archivist` / `review`。

**向量检索选方案 A 时的扩展**（见 §3.3）：

```sql
ALTER TABLE agent_knowledge
  ADD COLUMN embedding MEDIUMBLOB DEFAULT NULL,
  ADD COLUMN embedding_model VARCHAR(64) DEFAULT '',
  ADD COLUMN embedding_dim INT DEFAULT NULL;
```

改表必须**两处同步**：`Mysql/QTrader.sql` 与 `client/services/local_db.py` 的建表语句。

### 3.2 服务层（已落地，修两处 + 增一步）

| 函数 | 现状 | 本次要改 |
|---|---|---|
| `save_knowledge` | 可用 | 方案 A 时：写入后补算 `embedding`（失败不阻断保存，记 warning） |
| `list_knowledge` | 可用 | 不改 |
| `search_knowledge` | 纯关键词 | 方案 A 时：关键词召回 → 向量余弦重排；嵌入不可用回落纯关键词 |
| `archive_sessions` | **不可用**（§2.2） | 修 `_recent_sessions` 与 `_llm_extract`；新增幂等（同一 `source_session` 不重复归档） |

**`archive_sessions` 修复后的契约**：

```python
def archive_sessions(limit: int = 5, extractor: Callable[[str], list[dict]] | None = None) -> int:
    """从最近 limit 个会话提取知识并落库，返回归档条数。

    - extractor 为 None 时走默认 LLM 提取器（call_llm）；
    - 单个会话提取失败只跳过该会话，不影响其余；
    - 同一 source_session 已归档过则跳过（幂等，避免每次对话重复入库）；
    - 任何异常不得冒泡到调用方（后台线程）。
    """
```

**幂等实现**：`SELECT 1 FROM agent_knowledge WHERE source_session=%s LIMIT 1`，命中即跳过。

### 3.3 向量检索：已选方案 A（2026-10-19 落地）

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A（已采纳）** | `agent_knowledge` 加 `embedding` 列；复用 89 的 `get_embedding_provider()` 算向量；检索时 SQL 粗筛 + Python 余弦 | 语义分离清楚；改动局限在本模块；万条以内性能足够 | 需改表；新增约 80~120 行 |
| B | 保存知识时同步写入 `kb_document`（`source_type='agent_knowledge'`），复用 89 全链路 | 复用检索/重排/拒答全套 | 用户结论与研报混在同一语料，检索结果不可解释；需改 89 的收集器；互斥性难保证 |
| C | 维持纯关键词，明确放弃向量检索宣称 | 零改动 | 无法回答「语义相近但用词不同」的检索；简历/文档口径需降级 |

**方案 A 的检索契约（若选 A）**：

1. 关键词召回上限 100 条（沿用现状）；
2. 对召回集与 query 分别取向量，余弦相似度排序；
3. 相似度阈值 **0.6**（沿用原契约），低于阈值不返回；
4. 嵌入失败（provider 不可用 / 超时 / 维度不一致）→ **回落纯关键词**并打 warning，不抛；
5. `search_knowledge` 的返回值形状不变（`[{id, kind, content, stock_code, tags, created_at}, ...]`），调用方无感。

**不选 B 的理由**：记忆与研报是两类语料，混检索会让「这条结论出自研报还是出自你自己上周的判断」无法区分，违背可解释性。

### 3.4 Agent 工具（已落地：新建 `memory_tools.py`，2 个 Action）

**文件位置**：新建 `client/tools/memory_tools.py`，**不写进 `knowledge_tools.py`**（该文件已被 89 的 `search_research_kb` 占用，混放会让工具归属与角色权限难以维护）。

| Action | 入参 | 返回 | 角色归属 |
|---|---|---|---|
| `search_memory` | `query: str, top_k: int = 5, stock_code: str = ""` | `{ok: true, items: [...]}` | 四角色均可（由各角色 `prompts/skills/*/SKILL.md` 的 `tools:` 声明；2026-10-21 起角色工具池不再由 Python 常量定义） |
| `save_memory` | `kind: str, content: str, stock_code: str = "", tags: str = ""` | `{ok: true, id: int}` | 仅应用内部，模型不可调用 |

**归档不作为 Action**：原方案里的 `run_memory_archive` 已取消——它没有对话内的使用场景（模型不应自行触发），且注册成 Action 会成为「无角色归属的孤儿工具」，违反 `tests/test_role_agents.py::test_no_orphan_static_tool` 的不变量。归档入口只有 `POST /api/local/memory/archive`，直接调服务层。

**硬约束**：

- 入参一律走 `client/tools/deps.py` 的 `as_str` / `as_int` 兜底（既有教训：模型会传字符串）；
- `save_memory` 是**写操作**，不得注册给主 Agent、Supervisor 或专业角色。专用记忆接口和归档服务保持原契约；
- 归档模型读取对话的模型上下文投影。仅用于聊天展示的公网关键词、外部候选和失败回合不会进入归档模型；聊天原始记录仍可查看。
- 归档与对话历史共用[私人资料回合识别规则](../../client/app/chat_evidence.py)。任务、工具或执行过程能确认的交易计划、账户、委托、成交、个人记忆和个股笔记调用不计入归档轮数、字符数，整轮也不送入知识抽取。保留本机原始消息和已有记忆。见[归档测试](../../tests/test_memory_archive.py)。
- 归档来源快照按原始下标保留被排除回合的角色、追踪编号和原因，不复制原文、附件或工具结果，也不把这些回合关联为模型的输入证据。仅在实际开始抽取时计入归档调用。剔除私人资料后没有可用文字的会话不占用调用预算。
- 工具返回值遵循 `{ok, ...}` 契约，异常不得抛给模型；
- 新增 2 个工具后 `tests/test_action_registration.py` 的 `EXPECTED_TOOL_COUNT` 由 **40 → 42**（有意变更，需在提交信息写明；`tests/test_skills.py` 同处硬编码也需同步）。

### 3.5 对话钩子（已落地，默认关闭）

**契约**：

- 对话 SSE 流结束后，在**后台线程**触发 `archive_sessions(limit=1)`；
- 全程加**防重入锁**（同一时刻只跑一个归档）；
- 归档失败只打 warning，**不影响已完成的对话**；
- 开关：`settings.yaml` 新增 `memory.auto_archive: false`（默认关闭，避免默认产生额外 LLM 成本）；为 `true` 时才触发。
- 触发点放在 `client/app/chat_api.py::chat_stream` 的生成器结束处（`finally`），不得放在 supervisor 内部（supervisor 也要被复盘等服务复用，不应带记忆副作用）。

**成本约束**：一次归档 = 1 次 LLM 调用（`call_llm`）。默认关闭是刻意的——开启前须评估对话频次。

### 3.6 API 与前端（已落地）

**API（已落地，补两项）**：

| 方法 | 路径 | 现状 | 本次 |
|---|---|---|---|
| GET | `/api/local/memory` | 可用 | 不改 |
| POST | `/api/local/memory` | 可用 | 不改 |
| GET | `/api/local/memory/search` | 可用 | 不改 |
| DELETE | `/api/local/memory/<id>` | **缺失** | 新增（前端列表要能删除） |
| POST | `/api/local/memory/archive` | **缺失** | 新增，手动触发归档，返回 `{archived: int}` |

**前端** `client/ui/src/pages/MemoryPage.vue`（新增）：

- 列表：`kind` 徽标 + 内容 + 股票代码 + 来源 + 创建时间，分页；
- 过滤：`kind` 下拉（全部 / insight / rule / lesson / summary）+ 关键词搜索（调 `/search`）；
- 删除：二次确认后调 `DELETE`；
- **不允许直接编辑内容**（原契约不变量，保持不变）；
- 空数据：`items=[]` 与 `data: null` 均渲染空态，不崩；
- 路由 `/memory`（`name: 'memory'`）+ 侧边栏「记忆库」入口 + `IconMemory.vue`；
- **路由必须过 `tests/test_spa_route_no_collision.py`**（页面路径不得与 Flask 路由同名）；
- 组件测试命名为 `*.test.ts`（`vitest.config.ts` 只收 `*.test.ts`），至少覆盖：渲染不报错 / 空数据 / 过滤交互 / 删除确认 / 错误态。

---

### 3.7 记忆向量注入（2026-10-20 新增，已落地）

**为什么加**：原设计只提供 `search_memory` 工具，模型是否调用取决于提示词——而 SKILL 正文
当时没有任何记忆用法说明，实际对话中几乎不会被调用。对适用的对话自动检索并注入后，
记忆才真正「生效」。

**与研报 RAG（spec 89）的关系**：两处都用 RAG，但**架构选择因数据量而异**，这是有意的：

| 维度 | 研报 RAG（89） | 记忆 RAG（本节） |
|---|---|---|
| 语料规模 | 约 2 万条 chunk | 用户自己的结论，几百到几千条 |
| 检索 | BM25 + 向量双路 → RRF 融合 → Reranker | **纯向量全库扫描**（毫秒级，无需索引） |
| 拒答 | 四步决策链 + 阈值放宽重检 | 不做拒答：低于阈值就不注入，静默 |
| 存储 | `kb_chunk.embedding` | `agent_knowledge.embedding` |
| 共用 | `get_embedding_provider()`（bge-m3，1024 维）、余弦口径、降级立场 | 同左 |

**契约**：

1. **触发点**。普通聊天先完成任务拆分。只有明确要求用个人规则、偏好或已存信息的分析或专业任务填写 `memory_request`，由宿主逐字核对本项原话。执行到需要消费记忆的阶段时才用补全后的独立问题调用 `_build_memory_context_if_enabled(question)`。
   检索结果只交给该项的分析与复核请求或该次角色上下文。记忆不能证明数据、授予权限或拼入公开搜索词。直接答复、确定性查询和算式不触发检索。整轮没有消费者时记录 `no_memory_consumer`。会话的指定续接、显式公网查询及没有操作者权限的请求不自动加载。独立调用 Supervisor 的业务保留各自的上下文。
2. **检索方式：纯向量**。`retrieve_memories(query, top_k, min_similarity)` 全库取有向量
   的知识 → query 向量化 → 余弦排序 → 阈值过滤 → top 3。**不依赖关键词命中**，
   因此「语义相近但用词不同」也能召回（实测「科技股能不能追」余弦 0.64）。
3. **矩阵缓存**：全库向量按 `(库名, 维度)` 缓存，签名 = `(有向量行数, 最大 id)`；
   任何写入/删除使签名变化即自动失效。写入与删除后显式 `clear_matrix_cache()`。
4. **维度隔离**：换过 embedding 模型后，旧维度向量不参与计算（按 `embedding_dim` 分组）。
5. **超时可跳过**：query 向量化外层加 1.5s 超时，超时打 warning 并**不注入**——
   宁可少一段上下文，也不拖慢对话（`httpx` 自身超时是 30s，等不起）。
6. **降级**：embedding 不可用 / 超时 / 无命中 / 库为空 → 返回空串，不占 token，
   对话照常进行；任何异常不得冒泡。
7. **配置**（`client/settings.yaml`）：

   ```yaml
   memory:
     inject:
       enabled: true          # 关闭即完全回退到「仅工具检索」
       top_k: 3               # 最多注入几条
       min_similarity: 0.45   # 余弦阈值
   ```

8. **注入文本格式**（写死，测试据此断言）：

   ```text
   [相关记忆（用户过往的结论与规则，仅供参考）]
   - (规则) 单只股票不超过总仓位 20%
   - (观点) 白酒估值偏高，等回调 [600519.SH]
   与当前问题无关则忽略；引用时自然融入回答，不要照抄原文。
   ```

9. **保存即向量化**：手动保存走 `save_knowledge_with_vector`（先落库再补向量，
   嵌入失败不阻断保存）。此前手动保存的条目要等下一次归档才补向量，期间无法被语义命中。
10. **工具路径保留**。`search_memory` 仍由角色 SKILL 声明。已获授权的角色可以按问题需要确定搜索词和条数。自动检索按子项执行，同轮其他任务不共享返回内容。

## 4. 验收标准

### 4.1 已满足

- [x] `agent_knowledge` 表建表成功，`idx_kind` / `idx_stock` 存在
- [x] `save_knowledge` 写入后可正确查询返回；`kind` 非法归 `summary`；空内容抛 `ValueError`
- [x] `list_knowledge` 分页与过滤正确
- [x] `search_knowledge` 关键词命中与 `stock_code` 加权正确；空查询返回 `[]`
- [x] `_parse_knowledge_json` 容错解析（含 ```json 包裹）
- [x] 三个 API 端点可用
- [x] `tests/test_agent_memory.py` 10 条全绿

### 4.2 已完成（2026-10-19）

- [x] **归档判官默认路径可用**：不注入 `extractor`、不 monkeypatch `_recent_sessions` 时，能读到真实 JSONL 会话并落库（`tests/test_memory_archive.py` 6 条，真实文件夹具 + 假 `call_llm`）
- [x] **归档幂等**：同一 `source_session` 重复调用不重复入库、不重复调 LLM
- [x] **向量检索**（方案 A）：`agent_knowledge` 新增 `embedding` / `embedding_model` / `embedding_dim`；`embed_pending_knowledge` 批量补向量；`search_knowledge` 关键词召回 → 余弦重排（阈值 0.6），嵌入不可用回落关键词（`tests/test_memory_vector.py` 7 条）
- [x] **2 个 Action 注册**：`search_memory` / `save_memory` 进入 ActionManager；`EXPECTED_TOOL_COUNT` 40 → 42（`tests/test_action_registration.py` 与 `test_skills.py` 同步）
- [x] **角色归属正确**：`search_memory` 四角色可见、`save_memory` 仅交易策略师（由各 SKILL `tools:` 声明）；归档不注册为 Action（`tests/test_memory_tools.py`）
- [x] **对话钩子**：`memory.auto_archive=true` 时对话结束后触发归档；默认关闭；防重入锁生效；归档失败不影响对话（`tests/test_memory_hook.py` 7 条）
- [x] **DELETE 与 archive 端点**可用（`tests/test_memory_api.py` 5 条）
- [x] **`MemoryPage.vue`**：渲染 / 空数据 / `data:null` / 类型过滤 / 关键词搜索 / 删除二次确认 / 错误态 / 归档按钮（`MemoryPage.test.ts` 10 条）；路由 `/memory` 与侧边栏「记忆库」齐备；`test_spa_route_no_collision.py` 通过
- [x] 前端门禁：`npx vitest run` **72 文件 / 730 用例全绿**；`vue-tsc --noEmit` 仅 2 条既有错误（`BacktestParamsDrawer.vue`，与本次无关）
- [x] **记忆向量注入**（§3.7）：每轮对话自动纯向量检索并注入上下文；1.5s 超时跳过；embedding 不可用不注入；配置可关；手动保存立即向量化（`tests/test_memory_injection.py` 15 条 + `tests/test_memory_inject_chat.py` 6 条）
- [x] SKILL 正文补「记忆的用法」：四份角色 SKILL 均说明自动注入的存在、何时主动 `search_memory`、何时 `save_memory`
- [x] `spec/README.md` 索引状态更新

### 4.3 剩余观测项

- [ ] **真实流量验证归档质量**：把 `memory.auto_archive` 打开跑一段真实对话，确认归档条目确为用户自己的结论而非工具原始数据（模型侧质量问题，测试无法替代）

---

## 5. 风险与前置依赖

**前置依赖**：

1. 方案 A 需要 89 的 `get_embedding_provider()` 可用。Windows 一键启动按进程、用户、系统的优先级为后端读取 `SILICONFLOW_API_KEY` 与 `DASHSCOPE_API_KEY`，运行时按当前供应商配置展开变量。切换向量模型须重建对应索引；
2. MySQL `agent_knowledge` 表可写；
3. 归档判官需要可用的 `call_llm` 配置。

**风险等级**：中。

| # | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **归档判官静默失败**（已发生一次，§2.2） | 以为在积累知识，实际入库为零 | 默认路径必须有真实会话夹具测试；归档条数落日志；失败打 warning |
| R2 | **每次对话都触发归档带来 LLM 成本** | 成本随对话量线性增长 | 默认关闭 `memory.auto_archive`；开启前评估；归档限 `limit=1`（只处理最近一个会话） |
| R3 | **向量维度变更导致旧数据不可比** | 检索静默退化 | 记录 `embedding_model` / `embedding_dim`；维度不一致的旧行在检索时跳过并 warning |
| R4 | **记忆条目污染**：模型把常识/废话也归档 | 知识库质量下降 | 提取器 prompt 明确「只提取与用户自身观点、规则、教训相关的内容」；`source=archivist` 可整体清理 |
| R5 | **前端只能删不能改** | 用户无法修正错误知识 | 原契约不变量，保持不变；如需修改，删除后重新保存 |
| R6 | **工具数从 40 → 42** | `EXPECTED_TOOL_COUNT` 必红 | 与工具同一提交更新，提交信息写明「有意变更」 |

**预计工作量**：修复两处缺陷 0.5 天；向量检索 1 天；2 个 Action 0.4 天；对话钩子 0.5 天；API 补充 0.3 天；前端页面与测试 1 天。合计约 **3.8 天**（与原估 3–4 天一致）。

---

## 6. 实现锚点

**后端**：

- `client/services/agent_memory.py`：`KINDS` / `save_knowledge` / `save_knowledge_with_vector` / `list_knowledge` / `delete_knowledge` / `search_knowledge` / `archive_sessions` / `embed_pending_knowledge` / `retrieve_memories` / `build_memory_context` / `clear_matrix_cache` / `_llm_extract` / `_recent_sessions` / `_already_archived` / `_vector_rerank`
- `client/tools/memory_tools.py`：`search_memory` / `save_memory` / `register`（**无归档 Action**，归档走 REST）
- `client/tools/memory_tools.py`：注册 `search_memory` / `save_memory`；角色读取工具由技能声明和应用权限规则共同决定。
- `client/app/memory_api.py`：`memory_bp` / `list_memory` / `add_memory` / `search_memory` / `delete_memory` / `run_archive`
- `client/app/chat_api.py`：`_auto_archive_enabled` / `_auto_archive_async` / `chat_stream` 的 `finally` 钩子；`_memory_inject_config` / `_build_memory_context_if_enabled` 与 `_generate_supervisor` 的注入点；`TOOL_LABELS` 新增两项
- `client/settings.yaml`：`memory.auto_archive: false`
- `Mysql/QTrader.sql`、`client/services/local_db.py`：`agent_knowledge` 的 `embedding` / `embedding_model` / `embedding_dim` 三列与幂等迁移

**前端**：

- `client/ui/src/api/memory.ts`（新增）
- `client/ui/src/pages/MemoryPage.vue`（新增）
- `client/ui/src/components/icons/IconMemory.vue`（新增）
- `client/ui/src/router/index.ts`（`/memory`）、`client/ui/src/components/layout/Sidebar.vue`（「记忆库」）

**测试**：

- `tests/test_agent_memory.py`（10 条，既有）
- `tests/test_memory_archive.py`（6 条，真实 JSONL 路径）
- `tests/test_memory_vector.py`（7 条，向量化与重排）
- `tests/test_memory_tools.py`（7 条，工具契约与角色归属）
- `tests/test_memory_api.py`（5 条，DELETE / archive）
- `tests/test_memory_hook.py`（7 条，开关 / 防重入 / 失败降级）
- `client/ui/src/api/memory.test.ts`（5 条）、`client/ui/src/pages/__tests__/MemoryPage.test.ts`（10 条）

---

## 7. 兼容性影响

- **新增**：`client.tools.memory_tools`、`/api/local/memory/<id>`（DELETE）、`/api/local/memory/archive`（POST）、前端页面与路由；
- **修改**：`client/app/chat_api.py` 增加归档钩子（默认关闭，行为不变）；`client/settings.yaml` 新增 `memory` 段；`tests/test_action_registration.py` 的 `EXPECTED_TOOL_COUNT` 40 → 42；`tests/test_skills.py` 同步；
- **不改**：`agent_knowledge` 既有字段语义、`search_knowledge` 返回形状、三个既有 API 的响应结构；
- **弃用**：无。
- **2026-12-12 新增**：`agent_knowledge` 增 `expires_at`/`fact_scope`/`fact_hash`，新建 `agent_memory_archive_log`；`/archive` 响应增加 `purged`（原 `archived`/`embedded` 不变）；`memory` 段增加 `ttl_days`、`auto_archive` 改默认 true。

---

## 8. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-09-06 | 初稿：记忆系统 + RAG 知识库 |
| 2026-10-05 | 核心落地：`agent_knowledge` 表 + `agent_memory.py`（save/list/search + archive_sessions〔extractor 可注入〕）+ `/api/local/memory` 三端点 + 10 条测试 |
| 2026-10-16 | 向量检索基建归属改为复用 89-SPEC（嵌入 / 存储 / 重排三层）；剩余项并入施工方案 Phase 9 |
| 2026-10-19 | **按项目实况复核并重写**：新增 §2.2「两处看起来已实现、实际不可用」——`_llm_extract` 调用了不存在的 `chat_completion`、`_recent_sessions` 把 Flask `Response` 当 `list[dict]`；明确 `knowledge_tools.py` 已被 89 占用，2 个 Action 改放 `memory_tools.py`；向量检索给出 A/B/C 三方案与推荐；补充 DELETE / archive 端点、`memory.auto_archive` 开关、前端页面与验收标准 |
| 2026-10-20 | **记忆改为向量注入（§3.7）**：每轮对话自动纯向量检索并注入 `extra_context`（不再只靠模型主动调工具）；新增 `retrieve_memories` / `build_memory_context` / `clear_matrix_cache` 与全库向量矩阵缓存（签名失效 + 维度隔离）；query 向量化 1.5s 超时即跳过；手动保存改走 `save_knowledge_with_vector`（保存即向量化）；`settings.yaml` 新增 `memory.inject` 配置；四份 SKILL 正文补「记忆的用法」。测试 +21（`test_memory_injection.py` 15 + `test_memory_inject_chat.py` 6）。**与 spec 89 的分工写进 §3.7 对照表**：研报走 BM25+向量+RRF+Rerank，记忆走纯向量全扫，共用嵌入层与降级立场 |
| 2026-10-19 | **核心链路全量落地**：① 修两处缺陷（`call_llm` + `_load_session_messages`）并加归档幂等；② 向量检索按方案 A 落地（表加三列 + `embed_pending_knowledge` 批量向量化 + 余弦重排 + 不可用回落）；③ 新增 `client/tools/memory_tools.py` 两工具，`EXPECTED_TOOL_COUNT` 40 → 42（归档不注册为 Action，避免孤儿工具）；④ 对话钩子（默认关闭 + 防重入锁）；⑤ `DELETE /memory/<id>` 与 `POST /archive`；⑥ `MemoryPage.vue` + 路由 + 侧边栏 + 图标。测试新增 42 条（后端 32 + 前端 15，另既有 10 条），前端全量 **72 文件 / 730 用例全绿**。剩余仅「真实流量观察归档质量」一项 |
| 2026-12-12 | **归档与时效修复（用户报告「不会自动归档 + 数据过期」）**：① `memory.auto_archive` 改为默认开启，对话结束异步归档；② 新增 `agent_memory_archive_log`，无产出会话也记已处理，`archive_sessions` 改为扫描「未处理队列」而非死盯最新一条；③ `agent_knowledge` 新增 `expires_at` / `fact_scope` / `fact_hash`：观点与结论按 `memory.ttl_days`（默认 30 天）过期，规则/教训永久；归档提取器输出 `fact_scope=portfolio` 时记录持仓指纹（代码+数量+成本价），持仓变化即过期；④ `purge_expired_knowledge` 在手动/自动归档后删除过期行，列表/检索/向量注入均过滤过期；⑤ 历史 insight/summary 按 `created_at + TTL` 回填过期时间。测试新增 9 条（归档队列 2、时效 5、API/钩子调整 2） |
