# 全量审查修复 SPEC（六轮审查落地）

- **状态**：implemented（2026-10-21 复核：批次一/二/四全部完成，批次三 4 项中 3 项完成；仅剩人工执行项与 38-SPEC 并入的 4 条长期项）
- **领域（feature-domain）**：system / execution / ai-agent / strategy / performance / quality
- **更新于**：2026-09-23
- **负责人**：待分配
- **审查报告**：[`docs/2026-09-23-全量审查报告.md`](../../docs/2026-09-23-全量审查报告.md)（完整证据、运行时实测数据、未验证项）

---

## 1. 背景 / 目标

### 背景

2026-09-23 对项目做了一次覆盖 **页面显示 / 系统性能 / Agent 架构 / 工具封装 / 参数调优与回测真实性 / 工程质量** 六维度的全量审查。与以往审查不同，本次**在服务运行状态下采集了运行时证据**（真实 API 计时、浏览器实机走查全部路由、真实调用 Agent 工具循环、完整前后端测试套件），因此绝大多数结论是**可复现的实测事实**而非代码推测。

审查发现 40+ 个问题，其中 **7 个 P0**。其性质与此前的审查有本质区别：

| | 38-spec（2026-08-26 审查） | 本 spec（2026-09-23 审查） |
|---|---|---|
| 问题性质 | 通用代码卫生（裸异常、超大文件、类型提示、魔法数字、TODO） | **可导致错误决策与资金风险的正确性缺陷** |
| 典型例子 | `qmt_http_source.py` 2282 行需拆分 | `scan_strategy` 工具**伪造"无信号"结论**；回测总收益与净值差 3 倍 |
| 证据强度 | 静态阅读 | 运行时实测（含复现命令） |

**两者不重叠**：38-spec 关注"代码好不好看/好不好维护"，本 spec 关注"系统说的话是不是真的"。38-spec 继续独立推进，本 spec 不替代它。

### 目标

按"先止住错误决策，再修结构性缺陷，最后还技术债"的顺序，分四批修复：

1. **第 1 批（立即）**：消除 7 个 P0 —— 让工具不再说谎、让回测数字可信、让下单有硬校验、让凭据不出仓库
2. **第 2 批（本周）**：修性能根因（预热线程从未启动、共享缓存脏读）与契约统一
3. **第 3 批（两周内）**：方法论与架构（优化器防过拟合、费率统一、Agent 上下文治理、前端结构）
4. **第 4 批（随后）**：文档对账与死代码清理

### 修复前基线（2026-09-23 实测）

| 指标 | 基线值 | 证据 |
|---|---|---|
| P0 问题数 | **7** | 本 spec §2.1 批次一 |
| `scan_strategy` 可用性 | **永久失效且上报成功** | 实测 `scanned_count=0, elapsed_ms=0`，无顶层 `error` 键 |
| 回测总收益误差 | 卡片 5.85% vs 净值真实 **18.42%** | 同一回测实测 |
| 分时策略回测成交数 | **0 笔**（默认参数） | 实测 15 个信号 / 0 交易 |
| `/market/limit-up-down` 冷路径 | **20,172 ms** | 实测（热缓存 26 ms） |
| Agent 工具结果截断 | **无** | 全量 `json.dumps` 进上下文 |
| 工具返回统一 `ok` 字段 | **0 / 32** | 实测 |
| 工具 args_schema 含 `required` | **0 / 32** | 静态 |
| 有测试的工具 | **10 / 32**（31%） | 静态 |
| 无测试的 Vue 组件 | **35 / 53**（含 12 页面中的 10 个） | 静态 |

---

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 修复范围（四批）

#### 批次一 · 立即（P0，1–2 天）

| ID | 问题 | 修复要求 | 锚点 |
|---|---|---|---|
| **P0-1** | `scan_strategy` 恒失效却判为成功 | `scanner.scan()` 后检测 `result.get("errors")` 非空即 `return {"error": ...}`；删除 `charles-data/SKILL.md` 的推荐 | `client/tools/strategy_tools.py:104`、`client/prompts/skills/charles-data/SKILL.md:25` |
| **P0-2** | 回测总收益只算已平仓，漏浮盈 | `total_return_pct` 改用净值 `nav[-1]["total"]`；`annual_return` 改用 `Returns.rnorm100`；夏普传 `annualize=True`；`calmar` 连带修正 | `client/services/backtrader_engine.py:220-244` |
| **P0-3** | `place_order` 描述承诺代码补全与整手校验，实现均无 | 接入 `normalize_stock_code`；补 `qty % 100`；补 `settings.yaml` 的 `trade.max_order_qty/max_order_amount` 硬上限；买单校验可用资金、卖单校验 `can_use_volume`；**同步下沉到 `order_proposal.create_proposal`** | `client/tools/trade_tools.py:61-91`、`client/services/order_proposal.py:45-55` |
| **P0-4** | `position_pct=0.1` 被 Sizer 当 0.1% → 分时策略恒 0 成交 | 统一单位（改 `10.0` 或 Sizer 支持小数比例）；**Sizer 返回 0 股必须告警** | `client/services/strategy_loader.py:35`、`client/services/backtrader/sizer.py:34` |
| **P0-5** | 1m 回测关闭 T+1，允许无底仓日内回转 | 恢复 `t_plus_1=True`（做T 语义改为"卖底仓+回补"），或在 API/UI 明确标注"仅信号研究"；**优化器与回测统一 broker 构造** | `client/services/backtrader_engine.py:127`、`client/services/strategy_optimizer.py:67` |
| **P0-6** | 凭据硬编码且被 git 跟踪 | 轮换三类凭据（MySQL 口令 / QMT 桥接 token / 券商账号）；`db_config.py` 删除默认口令，缺失即 `raise`；`CY_QMT_API.py` 改读环境变量 | 见 §附录 A.6（本 spec 不记录凭据值） |
| **P0-7** | 共享 tick 缓存 key 不含 `codes` → 脏读 + 惊群 | key 改 `frozenset(codes)`（或板块路径用独立 key）；加 single-flight（照抄 `pattern_scanner.py:67-73` 的既有正确实现） | `client/services/qmt_http_client.py:62-83` |

#### 批次二 · 本周（结构性，3–5 天）

| ID | 问题 | 修复要求 |
|---|---|---|
| P1-1 | **行情预热线程从未启动** | `client/app/server.py:87` 的 `_prewarm_scan_cache()` 全仓库无调用者；补调用**或**把预热改为 APScheduler 周期 job。注意它同时是 `cleanup_expired_cache()`/`cleanup_expired_snapshots()` 的唯一调用点 |
| P1-2 | 涨跌停判定用 close、成交用 open | `broker.py:42-56` 改按执行 bar 的 `open`，并用真实涨跌停价 `round(pre_close*(1±limit),2)` 比较 |
| P1-3 | 工具契约不统一（0 个有 `ok`） | 在 `ActionManager.call` 出口归一化：补 `ok`/`data`/`error`/`hint`/`meta`；统一 `try/except` 转模型可读错误 |
| P1-4 | 工具超时不取消任务 | `chat_api.py:977` 补 `fut.cancel()`；`TOOL_TIMEOUTS` 补齐长任务分级；`max_workers` 4 → 8 |
| P1-5 | 热路径 INFO 日志占 72% | `intraday_cache.py:123/154/197`、`market_cache.py:111/131` 降 `debug`；`task_scheduler.py:176` 过滤 `plan_monitor` |
| P1-6 | 前端 KeepAlive 定时器泄漏 | `PlansPage.vue:266`、`MarketPage.vue:179` 补 `onDeactivated` 清理；图表接入 `ResizeObserver` |
| P1-7 | 错后缀股票代码 → 静默空白页 | `PlanAlertModal.vue:31` 删除 `.SH` 拼接；前端后缀推断统一到单一工具并与 `data_source.py:25-38` 同表；`StockDetailPage` 渲染 `store.error` |
| P1-8 | 依赖缺失 | `requirements.txt` 补 `pytest`、`lark-oapi`；新建 `client/settings.yaml.example` |
| P1-9 | 工具层其余 P1 | 数组/对象参数 schema 修正（`action_manager.py:230-243`）；必填参数去默认值；6 类"静默空成功"改返回 `error`；代码规范化统一入口 |

#### 批次三 · 两周内（方法论与架构）

| ID | 问题 | 修复要求 |
|---|---|---|
| P2-1 | 优化器全样本单目标寻优 | IS/OOS 7:3 切分 + `trade_count>=10` 门槛 + 邻域稳健性排序 + 网格上限；前端首行改"样本内候选（需样本外验证）"并加 OOS 列 |
| P2-2 | 费率模型陈旧且配置是死配置 | `AShareCommission` 改读 `settings.yaml`（印花税千0.5 + 过户费双向 + 滑点可配）；前端成本下拉真正接到 broker |
| P2-3 | 性能根因 | `trade_plan` 去重（每股 18→1 次 K 线）；连板数改读本地 MySQL；`_intraday_cache` 加 LRU；全市场 K 线批量请求；评估 `trade_stock_daily` 加 `(trade_date, stock_code)` 索引（**索引已 521MB，需评估磁盘**） |
| P2-4 | Agent 上下文无治理 | 工具结果截断/摘要 + token 预算；按角色下发工具池（激活 `CHARLES/ZOE/ETHAN/KRIS_TOOLS`）；补 `tool_progress` 链路；SSE chunk 合并 |
| P2-5 | 前端结构与可用性 | 抽 `utils/indicators.ts`（消 187 行重复）、`Pagination.vue`、`SectionState.vue`；补缺失的 `--color-hover`/`--color-text-tertiary`；拆 `AiChatPanel`/`BacktestPanel`；补键盘可达性与响应式断点 |
| P2-6 | 测试缺口 | 补 22 个无测试工具的单测 + 新建 `tests/test_action_registration.py` 契约守卫；补 10 个无测试页面用例 |

#### 批次四 · 文档与清理

- `tests/README.md`：删除已删测试行、用例数改 **869（后端）/ 203（前端）**
- `CLAUDE.md`：工具数统一 **32**、删除 7 个不存在的实现文件、补 `client/feishu/`、`client/infra/`、`client/app/plan_flow_api.py`、`client/workflow/`
- `spec/README.md`：删除 10 个幽灵模块引用、~~`10-01` spec 状态归位~~（**2026-09-24 已完成**，移入 `archived (已归档)/deprecated (废弃)/`）
- `README.md`：2 个错误链接
- 清理：50 个幽灵 `.pyc`、`demo/` 失效脚本、`client/templates/layout.html`（92KB 旧 Vue2 页）、前端无用依赖（`dompurify`/`marked`）、`.gitignore` 补 `.mypy_cache/` 与 `client/ui/coverage/`

### 2.2 不变量 / 边界

以下行为属于"行为不变"范围，修复过程**不得改动**：

- **无前视偏差**：9 个策略的"累积到当前 bar 再判定"语义、broker 的 `coc=False/coo=False`（信号 bar 收盘产生 → 次 bar 开盘成交）**必须保持**。本次审查已确认无 lookahead，修复撮合问题时不得引入。
- **人工确认门**：`trade.ai_order_mode=confirm`（默认）下 AI 只能落提案、真人确认后执行 —— 这是现有最重要的安全边界，P0-3 的加固**不得削弱**它，只能加强（`direct` 模式也必须受硬校验约束）。
- **飞书通道复用主 Agent**：`client/feishu/ai_bridge.py:35-44` 通过 HTTP 调用 `/api/agent/chat-stream` 复用同一套工具循环与会话，是**正确**的单一事实来源设计，不得改为平行实现。
- **DB 连接池语义**：`db_pool.py` 的 `pool_pre_ping`/`pool_recycle` 与"查询不 commit、归还自动 rollback"行为保持不变（本次已核实无连接泄漏）。
- **所有 QMT HTTP 调用必须有显式 timeout**：现状全部满足，新增调用不得破坏。

### 2.3 已知可疑行为

以下为**本次审查已确认的现状缺陷**，在修复前需明确"不得依赖"：

| 项 | 现状 | 处置 |
|---|---|---|
| `scan_strategy` 返回值 | 恒为 `{buy_signals:[], sell_signals:[], errors:[...]}` 且**无顶层 error** | P0-1 修复前，任何依赖其结果的 AI 回答都不可信 |
| `total_return_pct` | 只含已平仓净盈亏 | P0-2 修复前，前端"总收益"卡片语义错误 |
| `annual_return` | = 最后一个自然年收益（常不完整） | P0-2 修正 |
| `sharpe_ratio` | 日频未年化 | P0-2 修正（或前端改标签为"日频夏普"） |
| `intraday-t` 回测 | 默认参数恒 0 成交 | P0-4 修复前，该策略回测结论无效 |
| `adx_high` | 实际 `15.0`，文档/UI 文案写 25 | 批次三统一（口径 + 前端入口） |
| `intraday_cache.expires_at` | `Mysql/QTrader.sql:41` 声明但实际库无此列 | 批次四与实现对齐（代码实际用 `updated_at`） |
| 角色工具池 | `CHARLES/ZOE/ETHAN/KRIS_TOOLS` 是死代码，全部 32 工具对每次对话平铺 | P2-4 激活；在此之前"风控官只读"无运行时效力 |

---

## 3. 验收标准（CI 和人都能据此判定"做完了"）

### 批次一验收（P0）

- [ ] `manager.call('scan_strategy', strategy_key='macd-cross', scope='all')` 返回体**含顶层 `error` 键**，且 `chat_api` 判为失败
- [ ] 同一回测中 `metrics.total_return_pct` 与净值法收益率**误差 < 0.5pp**（基线误差 12.6pp）
- [ ] `place_order` 对 `stock_code="600519"` 正确规范化；对 `qty=150` 返回 `error`；对超上限金额返回 `error`
- [ ] `intraday-t` 默认参数回测**成交笔数 > 0**
- [ ] `backtrader_engine` 与 `strategy_optimizer` 的 T+1 设置**一致**（有断言测试）
- [ ] `git ls-files | Select-String "db_config.py|CY_QMT_API.py"` 命中的文件中**不含明文凭据**；`db_config.py` 缺口令时 `raise`
- [ ] `_get_shared_tick` 对不同 `codes` 返回不同结果（有单测）

### 批次二验收（结构性）

- [ ] 交易时段 `/api/local/market/limit-up-down` **冷路径 < 3s**（基线 20.2s）
- [ ] `app.log` 中 `plan_monitor` 行占比 **< 10%**（基线 72%）
- [ ] **32/32** 工具返回体含 `ok` 字段；`get_all_infos()` 中**每个工具**都有非空 `required` 或显式声明"无必填参数"
- [ ] 超时工具任务被 `cancel()`（有单测断言 `fut.cancelled() is True` 或池未占满）
- [ ] 切页后 `PlansPage` 的 30s 定时器**已清理**（有组件测试断言）
- [ ] `/stock/000001.SH` 显示**错误提示**而非空白（有组件测试断言）
- [ ] 干净环境下 `pip install -r requirements.txt` 后 `pytest tests/ --collect-only` **可收集**（当前因缺 pytest 不可）

### 批次三验收（方法论）

- [ ] `/optimize` 返回体含 `best_is` 与 `best_oos` 两组指标 + `trials` 试验次数 + `trade_count` 门槛过滤
- [ ] 回测使用的费率/印花税/过户费**全部来自 `settings.yaml`**（grep 无硬编码重复定义）
- [ ] `generate_trade_plan` 对 10 只持仓的 K 线调用次数 **≤ 30**（基线 180）
- [ ] Agent 单次对话注入的工具数**按角色裁剪**（Kris 会话看不到 `place_order`）
- [ ] 前端单测覆盖 12 个页面中的**至少 8 个**

### 通用验收标准

- [ ] `.venv\Scripts\python.exe -m pytest tests/` 全绿；行为不变的改动不得让既有测试变红
- [ ] `cd client/ui && npx vue-tsc --noEmit && npx vitest run` 全绿（基线即全绿，不得回退）
- [ ] 每条 P0 修复**必须配套一条能复现原缺陷的测试**（TDD：先写红，再修绿）
- [ ] 文档同步：修复后更新 `CLAUDE.md` 对应行 + `spec/README.md` 状态
- [ ] 本 spec 完成时移入 `implemented (已实现)/`，并在 `governance (治理)/代码质量审查SPEC.md` 记录六轮修复结果

---

## 4. 风险与前置依赖

- **前置依赖**：
  - P0-3/P0-5 依赖 `client/services/order_proposal.py` 与 `backtrader/` 子模块的现有结构
  - P2-3 的索引变更依赖 MySQL 磁盘空间评估（`trade_stock_daily` 索引已 521.5 MB）
  - P1-1 需确认"补调用 `_prewarm_scan_cache()`"与"改为 APScheduler job"哪条更符合 spec 20 的调度契约（**建议后者**，避免又一处启动期隐式线程）
- **风险等级**：**高**（涉及资金安全 P0-3、交易规则 P0-5、回测口径变更 P0-2）
- **主要风险**：
  1. **P0-2 会改变历史回测数字** —— 修复后所有既有回测结论的数值都会变，可能引发"为什么之前是 5.85% 现在是 18.42%"的困惑。需在发布说明中明确"修复的是显示口径，不是策略表现"。
  2. **P0-5 恢复 T+1 会让分时策略收益下降** —— 这是**正确**的方向（原先的高收益来自不可实盘的日内回转），但需提前沟通，避免被理解为"改坏了"。
  3. **P1-1 接通预热线程会增加盘中 QMT 桥接负载** —— 桥接是单线程 tornado，预热本身会与用户请求争抢。必须同时实施"盘中限流"（只在 9:25–9:35 与 14:55–15:05 全量预热，盘中交给 TTL 缓存）。
  4. **P1-3 改动 `ActionManager.call` 出口会影响全部 32 个工具** —— 属高风险公共接口变更，必须先补契约守卫测试再改。
- **缓解措施**：
  - 每条 P0 先写**失败测试**（复现报告中的实测数字），再修实现
  - P1-3 采用**渐进迁移**：出口归一化只补字段不删字段，保证既有消费者（`chat_api.py:978`）继续可用
  - 批次一每项单独提交，便于二分定位
- **预计工作量**：批次一 1–2 人天 · 批次二 3–5 人天 · 批次三 8–12 人天 · 批次四 1–2 人天 → **合计 13–21 人天**

---

## 5. 实现锚点与落地进度（2026-09-23 更新）

### 批次一（P0）—— 全部完成 ✅

| ID | 实现锚点 | 测试 | 状态 |
|---|---|---|---|
| P0-1 | `client/tools/strategy_tools.py`（顶层 error 守卫 + **反注册 `scan_strategy`**）、`prompts/skills/{charles-data,zoe-analysis}/SKILL.md`（删除推荐） | `tests/test_action_registration.py::TestRegistration::test_retired_tool_not_registered` | ✅ 已完成（工具数 32 → 31，`chat.test.ts` 同步） |
| P0-2 | `client/services/backtrader_engine.py::_metrics_from_analyzers`（净值法 + `rnorm100` + 夏普 `annualize=True`）、`_safe_float` | `tests/test_backtest_engine.py::TestMetricsBasis`（4 用例） | ✅ 已完成 |
| P0-3 | `client/services/order_validation.py`（新增）、`tools/trade_tools.py::place_order`、`services/order_proposal.py`（两条路径共用）、`app/account_api.py`、`settings.yaml(.example)` 的 `trade.max_order_*` | `tests/test_order_validation.py`（37 用例） | ✅ 已完成 |
| P0-4 | `services/strategy_loader.py`（`position_pct` 0.1 → 10.0）、`services/backtrader/sizer.py`（0 股告警） | `tests/test_ashare_sizer.py` + `test_order_validation.py` | ✅ 已完成 |
| P0-5 | `services/backtrader_engine.py`（`t_plus_1=True` 恒定）、`services/backtrader/broker.py`（**可卖 = 持仓 − 当日买入**，含 backtrader 卖单 size 为负的 `abs()` 修正） | `tests/test_ashare_broker.py::TestT1`（含做T 可卖底仓 + 当日买入不可卖） | ✅ 已完成 |
| P0-6 | `qmt_collect/db_config.py`（口令改 `_require` 必填）、`qmt_collect/CY_QMT_API.py`（token/账号读 env）、`client/services/qmt_http_client.py`（去掉真实 token 默认值）、`client/ui/.../SettingsPage.vue`（占位符）、`demo/*`（4 个脚本去明文）、2 个 spec 文档示例改占位符、`qmt_collect/.env.example` | `git grep` 三组凭据扫描（✅ CLEAN） | ✅ 代码侧完成；**凭据轮换仍需人工执行**（见 §4 风险） |
| P0-7 | `client/services/qmt_http_client.py`（按 `frozenset(codes)` 分键 + single-flight + 键数上限 + `_reset_shared_tick_cache`）、`tests/conftest.py`（修复此前静默失效的隔离 fixture） | `tests/test_shared_tick_cache.py`（9 用例） | ✅ 已完成 |

### 批次二（结构性）—— 全部完成 ✅

| ID | 实现锚点 | 状态 |
|---|---|---|
| P1-1 | `client/app/server.py`（启动时调用 `_prewarm_scan_cache()`）、`services/intraday_cache.py`（**补实现此前缺失的 `cleanup_expired_cache`**）、`services/scan_cache.py`（预热加交易日历判断） | ✅ 已完成（实测启动日志出现 `[PREWARM] 市场数据预热线程启动`） |
| P1-2 | `services/backtrader/broker.py`（涨跌停改按**执行 bar 开盘价** + 真实涨跌停价 + 停牌 `volume=0` 拦截） | ✅ 已完成，测试 `TestLimitBarConsistency`（4 用例） |
| P1-3 | `tools/action_manager.py::normalize_tool_result`（LLM 边界归一化）、`app/chat_api.py`（调用归一化 + 可读错误/hint） | ✅ 已完成（**关键决策**：`ActionManager.call` 保持透明直通，因 `test_observability` 明确锁定该契约） |
| P1-4 | `app/chat_api.py`（超时 `fut.cancel()` + 工具池 4→8 worker + 超时/异常回填 `ok:false`+`hint`；`TOOL_TIMEOUTS` 由 3 项扩到 9 项） | ✅ 已完成 |
| P1-5 | `services/{intraday_cache,market_cache}.py`（缓存命中/写入 info→debug）、`services/task_scheduler.py`（`plan_monitor` 完成日志降 debug）、`app/logging_setup.py`（**新增文件 handler 级 `_FileQuietInfoFilter`**，压制 `apscheduler.executors` 的 INFO） | ✅ 已完成（实测 `app.log` 中 `plan_monitor` 行数由 72% → **0**） |
| P1-6 | 前端 `PlansPage.vue` / `MarketPage.vue` 补 `onDeactivated` 清理（+ `isActive` 守卫防 finally 重启） | ✅ 已完成（6 个组件测试） |
| P1-7 | 前端新增 `utils/stockCode.ts`（与后端 `data_source.normalize_stock_code` 同表），`PlanAlertModal.vue` / `MainHeader.vue` 统一调用；`StockDetailPage.vue` 补错误态 + 重试 | ✅ 已完成（16 个测试） |
| P1-8 | `requirements.txt`（补 `pytest==9.1.1`、`lark-oapi==1.7.3`）、新建 `client/settings.yaml.example` | ✅ 已完成 |
| P1-9 | `tools/action_manager.py`（**`eval_str=True` 修复注解求值**、`_json_schema_for` 递归解 Optional/list/dict、required 标记）+ 4 个工具模块加 `"required"` | ✅ 已完成（实测 31/31 有参数描述；数组参数类型全部正确；16/31 有 required） |
| 附加 | 前端 404 路由 + `NotFoundPage.vue`、`design-tokens.css` 补 `--color-hover`/`--color-text-tertiary`（含全量守卫测试） | ✅ 已完成 |

### 批次四（文档对账）—— 完成 ✅

- `tests/README.md`：删除 **25 个不存在测试文件**条目、18 行用例数按实测重写、补 13 个漏登记文件、前端表格按实际 24 文件重写、覆盖缺口表改列真实无测试模块。
- `CLAUDE.md`：工具数统一 **31**、7 个不存在实现文件改「待实现」、补文档化 `client/feishu/`+`infra/`+`plan_flow_api.py`+`workflow/`+`client/ui/`+`order_validation.py`、tests 清单与 spec 速查表补全。
- `README.md`：2 个错误链接改正（`01-01` → implemented；`03-01` → deprecated）。
- `AGENTS.md`：按「副本」约定从 `CLAUDE.md` 重新同步（消除 65 行漂移）。
- `spec/README.md`：工具数 35/32 → **31**（本文件维护者补齐）。

### 批次三（方法论 / 架构 / 性能）—— 完成（4 项中 3 项全做，1 项部分）

| ID | 实现锚点 | 状态 |
|---|---|---|
| P2-1 优化器防过拟合 | `client/services/strategy_optimizer.py` 重写：IS/OOS 按 `split_ratio=0.7` 切分、`min_trades=10` 交易数门槛、**稳健分 = min(IS, OOS)** 排序、`MAX_GRID_COMBOS=200` 网格上限、**无候选通过时 `best=None` + `warning`**（不再把 1 笔交易的噪声当"最优"）；返回体新增 `best_is`/`best_oos`/`trials`/`split_ratio`/`is_bars`/`oos_bars`/`in_sample_only`；`params` 只回传网格参数（不再混入 `adx_env` 等内部字段） | ✅ 已完成，`tests/test_strategy_optimizer.py` 18 用例 |
| P2-2 费率与滑点统一 | 新建 `client/services/app_config.py`（统一配置入口，收敛此前 11 处各自读 settings.yaml）；`backtrader/commission.py` 改读 `trade.*`（印花税千 1 → **千 0.5**、**新增双向过户费**）、`broker.py` 加 `slip` + 自动打开 `slip_open`、`sizer.py` 加 2% 现金缓冲（修跳空导致满仓 Margin 拒单）、`backtrader_engine.py` 把前端「交易成本」下拉真正接到 broker（此前被 `_SYSTEM_RESERVED` 丢弃后从未使用） | ✅ 已完成，`test_ashare_commission.py`(9) + `test_ashare_broker.py::TestSlippage`(3) + `test_ashare_sizer.py` 缓冲用例 |
| P2-3 性能根因 | ① `trade_plan.generate_plans` 每股快照/信号只算一次（原 2 次快照 + 2 次 9 策略）；② `signal_runner` 加 K 线短缓存（9 策略共享 1 次拉取）；③ `qmt_quote_api._intraday_cache` 加 LRU 上限 200；④ `get_batch_kline` 由**逐只串行**改为按 50 只分批的批量请求 + 缺失回退逐只 | ✅ 已完成（索引项除外，见下），`tests/test_perf_dedup.py` 20 用例 |
| P2-4 Agent 上下文治理 | `chat_api._truncate_tool_result`（单工具结果上限 8000 字符，截断时附 `_truncated`/`_original_chars`/`_note`，避免模型误以为拿到完整数据） | 🟡 **部分完成**：截断已做；**角色工具池刻意未做**（见下）；`tool_progress` 链路与 SSE chunk 合并未做 |
| P2-5 前端结构 | 新建 `utils/indicators.ts`（消 6 处内联指标实现，-345 行重复）、`common/Pagination.vue`（消 NewsList/ReportList 各 ~90 行）、`common/SectionState.vue`（5 个 market 卡片三态统一，**数据 null 不再空白**）、Sidebar 改原生 `<button>` + `aria-label`/`aria-current`、Modal 加 `role="dialog"`/`aria-modal`/Esc/聚焦、项目首个 `@media` 断点（`.bt-cards-row` 换行、AI 面板按视口收敛、`.main-content` overflow-x） | ✅ 已完成，前端 38 文件 / 339 用例（+7 文件 +106 用例） |
| P2-6 测试缺口 | 新增 `tests/test_tools_market_coverage.py`(57) + `tests/test_tools_strategy_file_coverage.py`(56) 覆盖此前 22 个无测试工具；`tests/test_action_registration.py` 契约守卫；另修复既有 flaky `test_market_env` 与走真实网络的 `test_catalyst_collector` | ✅ 已完成（+113 用例） |

#### 批次三附带修复（由 P2-6 子任务报告的源码问题）

- **37 处 `x = x.strip()` 全改为 `deps.as_str(x)`**：LLM 显式传 `null` 时原实现抛 `AttributeError` 被报成"工具执行异常"，模型无从纠正；现返回可读的「缺少参数」错误。
- `search_tool.web_search`：`max_results` 走 `deps.as_int`（1~10 clamp），并把 query 校验提到数值处理之前（原实现传 `"5"` 抛 TypeError）。
- `deps.py` 新增 `as_str` / `as_int` / `normalize_code` 三个共享归一化入口。

#### 刻意**未做**的两项（附理由，非遗漏）

1. **角色工具池（按 role 下发工具子集）**：`client/tools/__init__.py` 的 `CHARLES/ZOE/ETHAN/KRIS_TOOLS` 目前是死代码，审查建议激活。但本产品的设计是**同一会话内 4 个角色协作**（`system_prompt.yaml` 明确"先判断需要哪个角色……按顺序调用对应 Action"），按请求级 role 裁剪工具会直接破坏该模型。正确做法是"会话内以角色身份调用工具时做权限校验"，属产品决策，需单独设计。
2. **`trade_stock_daily` 加 `(trade_date, stock_code)` 复合索引**：实测 `_load_all_arrays` 7.12s（EXPLAIN `Using filesort`）。但该表 **561 万行 / 数据 425.9MB / 索引已 521.5MB**，新增复合索引预计再增约 200MB。已超 900MB 的表上做 DDL 需评估磁盘与锁表窗口，**应由使用者决定**，故只记录结论与预期收益（7.12s → 1-2s）。

**覆盖率门禁仍未达标**：前端 `vitest run --coverage` 语句 32.81%（门槛 70%）——属**仓库既有状况**（缺口来自本次未触碰且 0% 覆盖的既有大文件：HoldingsPage 812 行、BacktestPanel 716、types/index.ts 699、IntradayReplay 648、CronPage 530 等）；本次新增/改动模块覆盖良好（indicators.ts / Pagination.vue / SectionState.vue / Sidebar.vue 均 100%）。要达标需为剩余页面与图表组件系统补测，是独立排期。

### 测试基线（2026-09-23 批次三完成后实测）

```
后端：1103 passed, 10 skipped, 0 failed
前端：vue-tsc 0 错误；38 文件 / 339 用例全过
```
（批次一/二完成时为 949 / 24 文件 233 用例；六轮审查前为 913 / 24 文件 203 用例）

### 环境事故记录（供后续排查）

批次三执行期间 **MySQL80 服务于约 01:20 意外停止**（错误日志无 Abrupt/Shutdown 记录，疑似两个 pytest 进程并发压测所致），导致一次全量出现 35 failed / 63 errors，全部是 pymysql 连接失败。已用 `mysqld --defaults-file=<MySQL安装目录>\my.ini` 以**用户进程**方式恢复（`sc start MySQL80` 需要管理员权限，本会话不可用）。
> **待你处理**：MySQL 现在跑在用户进程上而非 Windows 服务（PID 会随会话变化，重启机器后不会自启）。建议以管理员身份执行 `net start MySQL80`，或运行 `<MySQL安装目录>\install_service.ps1` 恢复服务托管。

```
后端：949 passed, 10 skipped, 0 failed        （修复前 913 passed / 1 flaky failed）
前端：vue-tsc 0 错误；31 文件 / 233 用例全过   （修复前 24 文件 / 203 用例）
凭据检查：公开版本省略原始检索值。
日志：app.log 中 plan_monitor 占比 72% → 0%
启动：服务可正常启动，预热线程已运行，无致命错误
```

### 未完成 / 需人工处理

| 项 | 原因 |
|---|---|
| **凭据轮换** | 需在实际系统执行：MySQL `ALTER USER`、QMT 终端改 token、券商账号评估。代码侧已去硬编码并改为必填，但**旧凭据仍在本机 git 历史中**（无远程，范围限本机） |
| **git 历史清理** | 同上；若将来接入远程需 `git filter-repo` |
| **前端覆盖率门禁** | 需为剩余页面/图表组件系统补测 |

#### 由 38-SPEC 并入的遗留项（2026-10-21 合并）

| 项 | 现状（实测） |
|---|---|
| 静默吞异常分类 | AST 实测 `except ...: pass` **45 处**（`app/agent.py:71/305/449`、`server.py:132`、`feishu/bot.py:73/79/89`、`infra/tracing.py:109` 等）。需逐条分类：清理/降级路径可接受，业务失败应上报 |
| 魔法数字集中化 | `client/app/constants.py` 不存在，未做 |
| 超大文件拆分 | `client/services/qmt_quote_api.py` 仍 1818 行，未达「每文件 <500 行」目标 |
| 覆盖率复核 | 未重新采集实际覆盖率数值 |

---

## 6. 兼容性影响

- **公共 import / API 路径**：
  - `ActionManager.call` 的**返回结构**将新增 `ok`/`hint`/`meta` 字段（**不删除** `data`/`error`）→ 既有消费者兼容
  - `POST /api/local/strategy/optimize` 返回体新增 `best_is`/`best_oos`/`trials` → 前端需同步（渐进：旧字段保留）
  - `POST /api/local/strategy/backtest` 的 `metrics` 数值语义变更（**非结构变更**）→ 前端无需改代码，但显示数字会变
- **弃用**：
  - `client/services/strategy_scanner.py` —— 当时计划删除；**2026-09-24 已重新设计并恢复使用**（`scan_market` + `/scan` 路由 + 前端「策略选股」tab），`scan_strategy` 工具已重新注册，本条弃用计划作废
  - `client/templates/layout.html`（92KB 旧 Vue2 页面）—— 批次四删除
  - `client/ui/package.json` 的 `dompurify`/`marked`（`src/` 已零 import）

---

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿：基于 2026-09-23 全量审查（六轮）建立修复契约，含 7 个 P0 + 四批路线图 | `docs/2026-09-23-全量审查报告.md` |
| 2026-10-21 | 复核落地进度：修正「批次三未开始」「strategy_scanner 反注册 32→31」两处过期表述；并入 38-SPEC 的 4 条遗留项；38-SPEC 归档 | 101-SPEC |

---

## 附录 A：P0 修复详单（复现步骤 + 修复要求）

### A.1 P0-1 `scan_strategy` 伪造成成功

**复现**（2026-09-23 实测）：
```powershell
.\.venv\Scripts\python.exe -c "from client.tools import manager; print(manager.call('scan_strategy', strategy_key='macd-cross', scope='all', limit=3))"
# {"strategy_key":"macd-cross",...,"scanned_count":0,"total_count":0,"elapsed_ms":0,
#  "buy_signals":[],"sell_signals":[],"errors":["策略 macd-cross 未迁移为 bt.Strategy 类"]}
```

**根因链**：
1. `client/services/strategy_scanner.py:219` 守卫 `not hasattr(strategy_cls, "evaluate_signal")` —— 全仓库 `def evaluate_signal` **零定义**，恒真 → 早退返回空
2. 早退返回体只有嵌套 `errors`，**无顶层 `error`**
3. `client/app/chat_api.py:978` 判定 `tool_ok = not (isinstance(r, dict) and r.get("error"))` → **True**，前端显示绿色成功
4. `client/prompts/skills/charles-data/SKILL.md:25` 继续推荐该工具

**修复要求**：`strategy_tools.py:104` 检测 `result.get("errors")` 非空即返回 `{"error": f"选股器不可用: {errors[0]}"}`；删除 SKILL.md 推荐；彻底方案用 `signal_runner` 重写批量通道或反注册工具。

### A.2 P0-2 回测绩效口径

**代码**：`client/services/backtrader_engine.py:220-225`
```python
net_pnl = ta.get("pnl", {}).get("net", {}).get("total", 0.0)   # 仅已平仓
total_return_pct = net_pnl / initial_cash * 100
```
`TradeAnalyzer` 只在 `trade.status == Closed` 累计 → 期末浮盈被丢弃。bt 的 `Returns` 分析器已在 `:216` 取出（`ret`）却**从未使用**。

**实测差异**：卡片 5.85% vs 净值 18.42%；`annual_return` 11.87% 实为最后一个自然年（2.5 个月）收益。

**修复要求**：净值法算总收益；`annual_return` 用 `ret["rnorm100"]`；`calmar` 连带；夏普 `annualize=True`；`ret` 变量必须被使用（否则删除）。

### A.3 P0-3 `place_order` 缺硬校验

**代码**：`client/tools/trade_tools.py:61-91` —— docstring 承诺"支持6位自动识别"（`:62`）与"100 的整数倍"（`:64`），实现只有 `:74` 的 `strip()` 与 `:86` 的 `qty <= 0`。

**对照正确实现**：`client/tools/market_tools.py:29-35` 已调用 `normalize_stock_code`。

**修复要求**：见 §2.1 P0-3。**注意** `price` 的 `:89` 先比较后转换（`float(price) if price > 0`）导致合法字符串价格被误报，需一并对齐。

### A.4 P0-4 Sizer 单位不一致

**链**：`strategy_loader.py:35 position_pct=0.1` → `backtrader_engine.py:130` 当 `qty_pct` → `sizer.py:34 target_cash = cash * (qty_pct/100)` → 0.1% 资金 → `int(...)` = **0 股**。

**修复要求**：统一单位；`AShareSizer` 返回 0 时写 WARNING 并在回测结果里给 `warnings` 字段。

### A.5 P0-5 1m 回测 T+1

**代码**：`backtrader_engine.py:127` `t_plus_1=(period != "1m")`；而 `strategy_optimizer.py:67` 用默认 T+1 → **优化与回测规则相反**。

### A.6 P0-6 凭据（**本 spec 不记录凭据值**）

| 类型 | 定位 | 跟踪状态 |
|---|---|---|
| MySQL 口令（默认值兜底） | `qmt_collect/db_config.py:40`、`demo/archived_migrations/migrate_news_to_mysql.py:30`、`demo/archived_migrations/restore_news_from_bak.py:18` | TRACKED |
| QMT 桥接 token | `qmt_collect/CY_QMT_API.py:12`、`demo/qmt_test/test_http_api.py:26`、`demo/test_qmt_http_minute_data.py:19` | TRACKED，污染 4 commit |
| 券商资金账号 | 历史 `client/settings.yaml`（已删除并 gitignore） | 污染 11 commit |

**关键缓解**：`git remote -v` **无输出（无远程）** → 泄露范围限本机。定级为**本机卫生问题**，非公开泄露。一旦接入远程需 `git filter-repo`。

**修复要求**：轮换 + 去默认值 + 环境变量化。**禁止**把凭据值写入任何 `docs/` 或 `spec/` 文件（受 git 跟踪）。

### A.7 P0-7 共享 tick 缓存

**代码**：`client/services/qmt_http_client.py:62-83` —— `_shared_tick_cache` 是单一全局槽位（`{"data": None, "ts": 0.0}`），`:76` 无条件返回，忽略入参 `codes`；`:79` 锁已释放，并发各自拉取。

**调用点混用**：全市场 `:1091/:1169/:1326` vs 板块成分并集 `:1312`。

**双重后果**：① 板块并集结果污染全市场统计（涨跌停/情绪数字系统性偏低）；② 行情页并发 4 接口时 16 路全市场 `full_tick` 同时打向单线程桥接。

---

## 附录 B：批次二/三问题速查表

| ID | 级别 | 一句话 | 锚点 |
|---|---|---|---|
| P1-1 | P1 | 行情预热线程从未启动（`_prewarm_scan_cache` 无调用者） | `client/app/server.py:87` |
| P1-2 | P1 | 涨跌停用 close 判定、用 open 成交 | `client/services/backtrader/broker.py:42-56,60-74` |
| P1-3 | P1 | 32 工具 0 个有 `ok`；4 个策略工具裸平铺 | `client/tools/action_manager.py:130-133` |
| P1-4 | P1 | 工具超时不 `cancel()`；分级只覆盖 3/32 | `client/app/chat_api.py:312-321,977` |
| P1-5 | P1 | 热路径 INFO 占日志 72% | `client/services/intraday_cache.py:123,154,197` |
| P1-6 | P1 | KeepAlive 页定时器泄漏（30s 轮询永不停止） | `client/ui/src/pages/PlansPage.vue:259-269` |
| P1-7 | P1 | 错后缀代码 → 静默空白页 | `client/ui/src/components/layout/PlanAlertModal.vue:31` |
| P1-8 | P1 | `requirements.txt` 缺 `pytest`/`lark-oapi` | `requirements.txt` |
| P1-9 | P1 | 数组参数 schema 标成 string；100% 无 `required`；6 类静默空成功 | `client/tools/action_manager.py:230-256` |
| P2-1 | P1 | 优化器全样本单目标、无防过拟合 | `client/services/strategy_optimizer.py:100,106` |
| P2-2 | P1 | 印花税千1（应千0.5）、无过户费、settings 费率零引用 | `client/services/backtrader/commission.py:18` |
| P2-3 | P2 | 每股 18 次 K 线 HTTP；`_intraday_cache` 无界 | `client/services/trade_plan.py:435,441,447` |
| P2-4 | P2 | 工具结果无截断；角色池死代码；`tool_progress` 死链路 | `client/app/chat_api.py:1041-1044` |
| P2-5 | P2 | 前端 187 行指标重复；12 处未定义 CSS 变量；无键盘可达性 | `client/ui/src/components/chart/KlineChart.vue:31-125` |
| P2-6 | P1 | 22/32 工具零测试；无 `test_action_registration.py` | `tests/` |

---

## 附录 C：验收脚本

```powershell
# ── 批次一 ──
# P0-1：scan_strategy 必须返回顶层 error
.\.venv\Scripts\python.exe -c "from client.tools import manager; r=manager.call('scan_strategy',strategy_key='macd-cross',scope='all'); assert 'error' in r, 'P0-1 未修复'; print('P0-1 OK')"

# P0-2：metrics 与净值法一致（在回测测试中加断言）
.\.venv\Scripts\python.exe -m pytest tests/test_backtest_engine.py -q -k "return_pct"

# P0-3：下单参数校验
.\.venv\Scripts\python.exe -m pytest tests/test_regression.py -q -k "place_order"

# P0-6：仓库内无明文凭据（两条均应「无输出」或仅剩环境变量读取）
Select-String -Path qmt_collect\db_config.py    -Pattern "password.*'[^']{6,}'"   # 期望无输出（改为缺失即 raise）
Select-String -Path qmt_collect\CY_QMT_API.py  -Pattern "^TOKEN\s*="             # 期望值为 os.environ[...] 而非字符串字面量
git ls-files | Select-String "db_config.py|CY_QMT_API.py"                        # 确认这两个文件是否仍被跟踪

# P0-7：共享 tick 缓存按 codes 区分
.\.venv\Scripts\python.exe -m pytest tests/test_qmt_http_source.py -q -k "shared_tick"

# ── 批次二 ──
# 冷路径 < 3s
Measure-Command { Invoke-WebRequest "http://127.0.0.1:5858/api/local/market/limit-up-down" -UseBasicParsing } | Select-Object TotalSeconds

# 日志噪声占比 < 10%
$log="client\logs\app.log"; $all=(Get-Content $log).Count; $pm=(Select-String -Path $log -Pattern "plan_monitor").Count; "plan_monitor 占比: $([math]::Round(100*$pm/$all,1))%"

# 工具契约：32/32 含 ok + required
.\.venv\Scripts\python.exe -c "from client.tools import manager; import json; infos=manager.get_all_infos(); print('tools:',len(infos)); print('无 required:', [i['name'] for i in infos if not i['args'].get('required')])"

# 干净环境可收集测试
.\.venv\Scripts\python.exe -m pytest tests/ --collect-only -q 2>&1 | Select-Object -Last 3

# ── 通用 ──
.\.venv\Scripts\python.exe -m pytest tests/ -q
cd client\ui; npx vue-tsc --noEmit; npx vitest run
```

---

## 附录 D：证据来源与未验证项

**证据来源**：`docs/2026-09-23-全量审查报告.md`（6 维度审查 + 运行时实测）。所有 §2.1 的 file:line 与实测数字均可复现，命令见报告 §五。

**未验证项（修复前需确认）**：

1. 桥接单次 `full_tick`（2000 只/批）与 `market_data_ex` 的**实测耗时** —— 报告中的 200ms/次取自源码注释 `qmt_http_client.py:99`
2. `markstream-vue@2.0.6` 是否对 LLM 返回的原始 HTML 做转义（存在"提示注入 → HTML 注入"理论链路，建议补 `<img onerror>` 组件测试）
3. 后端 869 用例的**通过率** —— 本次仅 `--collect-only`，未执行全量以避免副作用
4. QMT 桥接是否接受 6 位无后缀股票代码（P0-3 的最坏后果推测）
5. `AShareSizer` 返回 0 股在真实策略上的影响面（仅验证了 intraday-t）
