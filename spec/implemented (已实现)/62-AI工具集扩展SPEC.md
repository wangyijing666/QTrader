# AI 工具集扩展（近期能力工具化）SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent / tools
- **更新于**：2026-09-24
- **负责人**：QTrader
- **前置依赖**：`53-系统健康检查SPEC`、`54-盘前晨报SPEC`、`56-新闻事件抽取与个股情绪聚合SPEC`、`46-数据补充告警SPEC`、`47-数据完整性看板SPEC`、`50-分级告警路由SPEC`（均为 implemented，服务层直接复用）

> ⚠️ **2026-09-24 部分回滚（用户决定，策略模块从 0 重构）**：本 spec 的第 5 个工具 **`check_strategy_health` 已删除**（连同 `client/services/strategy_health.py`、`POST /strategy/health` 端点、spec 58），同一批还删除了 **参数优化**（`strategy_optimizer.py` / `optimize_strategy` 工具 / spec 02-12 的参数优化节）与 **Walk-Forward 验证**（`walk_forward.py` / spec 51）。
> **当前真实状态：本 spec 交付的工具为 4 个（§2.2 第 1–4 项），AI 工具总数 34**（31 → +5 = 36 → 删 2 = 34）。
> 下文凡涉及"5 个工具 / 36 / `check_strategy_health`"的表述，均已就地标注为**历史记录**；删除理由：参数搜索与单标的体检都易被误读为"算法判定策略可行"，用户不接受该定位。

---

## 1. 背景 / 目标

### 1.1 问题：9 月这批能力"只有页面，没有 Agent 入口"

2026-09 落地了一整批能力（spec 46–61：数据补充告警、数据完整性看板、分级告警路由、Walk-Forward、Brinson 归因、系统健康检查、盘前晨报、盘后复盘、新闻事件与情绪聚合、审批门 TTL、策略体检、净值快照、复盘三层），**后端与前端都齐了，但 AI 工具面停在 2026-08-12**。

证据（逐个 spec 对账）：最后一个新增工具的 spec 是 `02-15-AI信号评审SPEC`（`review_signal` / `backtest_review`，工具总数 33 → 35）。此后 spec 26 新增 `get_market_env`（36），再往后的 **41 / 46–61 全部没有新增 AI 工具**——`10-AI工具集SPEC.md §4 工具缺口分析` 也停在 2026-07-24（当时 17 个工具）。

后果：用户问"今天有漏采吗""策略健不健康""昨天大盘怎么回事""新闻里有没有雷"，Agent 要么只能 `web_search`，要么答不出来——**数据在库里、在页面上，唯独模型看不见**。

### 1.2 目标与落地结果

把这批能力中的「**诊断 / 简报 / 复盘**」三类按**聚合**方式工具化：

1. **工具数量 +5（31 → 36）**，而不是 1:1 把 15 个端点铺成 15 个工具（理由见 §2.1）——**已落地，实测 `manager.count() == 36`**；**2026-09-24 部分回滚至 34**（见文件头注记：删 `check_strategy_health` 与 `optimize_strategy`）
2. **全部纯读**——新增的 4 个存活工具均不写库、不触发采集、不发通知；
3. **一次性做完配套对账**：计数契约（后端常量 + 前端 `TOOL_LABELS` / `ALL_TOOL_NAMES`）、技能挂载、文档计数漂移一起收口（见 §3 / §5）。

---

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 工具面硬约束（为什么是聚合 5 个，而不是 1:1 铺 15 个）

以下四条是当前实现的**既成事实**，本 spec 必须在其约束下设计：

| # | 约束 | 证据（实测 / 源码） | 对本 spec 的含义 |
|---|------|---------------------|------------------|
| C1 | **工具定义全量下发，无角色裁剪** | `client/app/chat_api.py:1190` 直接 `_manager.get_all_infos()` 铺开为 `tools_defs`；`client/tools/__init__.py` 里的 `CHARLES_TOOLS / ZOE_TOOLS / …` 角色池**未被任何调用方消费** | 实测 31 个工具定义 = **10,283 字符**（平均 329/个）；新增 5 个后为 **12,672 字符**（新增合计 **2,122**，见 §2.5）。**回滚后（34 个）实测 11,375 字符** |
| C2 | **工具计数是硬编码契约** | `tests/test_action_registration.py` `EXPECTED_TOOL_COUNT`；`client/ui/src/stores/chat.test.ts::ALL_TOOL_NAMES`（`chat.test.ts:40` 有"漏配中文标签即失败"的防漏断言） | 加工具必须同步 3 处：后端常量、前端 `TOOL_LABELS`、前端测试 `ALL_TOOL_NAMES`——**本次三处均已同步** |
| C3 | **工具结果单条上限 14,400 字符** | `client/app/chat_budget.py:25` `DEFAULT_TOOL_RESULT_MAX_CHARS = 14400`；截断实现 `client/app/chat_api.py:350 _truncate_tool_result`（超限追加 `_truncated` 标记并**丢掉尾部**） | **实测晨报全量载荷 17,895 字符（`ensure_ascii=False`，即 `chat_api.py:1109` 的真实口径）> 14,400，超 3,495** → 长结果工具必须自带裁剪参数。⚠️ **口径更正**：初稿引用的 21,630 是 Flask `jsonify` 的**转义 HTTP body**（中文变 `\uXXXX`，约放大 2~3 倍），与预算口径不可混用；按转义口径同一次数据是 23,375 |
| C4 | **"工具面不变"曾是写进验收的不变量** | `48-Agent技能规范与渐进式加载SPEC.md:19` 与 `§2.4`：spec 48 正是**因为**"新增会牵动 31 个工具的计数契约、前端 `ALL_TOOL_NAMES`、多份文档"而选择不改工具面 | 本 spec **有意推翻**该权衡（收益已明确），并已同批做完全部配套；spec 48 §2.4 与 `tests/test_skills.py` 的对应断言已加注/更新（见 §6） |

> **文档漂移现状（本次已对账）**：工具总数在文档里曾有 **38**（`10-AI工具集SPEC.md:14`）、**36**（`26-…:31`）、**32**（`41-…:13`）、**31**（`48-…:71`）四种说法，而代码实测原为 **31**。本次统一为 **36** 并更新 `10-AI工具集SPEC.md §4`。

### 2.2 新增工具（+5，已落地）

**统一约定**：`get_morning_brief` / `get_news_sentiment` / `get_data_health` / `get_system_health` 在 `client/tools/diagnostic_tools.py`（新模块，见 §5 说明）~~；`check_strategy_health` 在 `client/tools/strategy_tools.py`~~ ← **2026-09-24 已删除**。签名用 `Annotated[type, "描述", "required"]`（`ActionManager` 自动推导 JSON Schema），返回 `dict`；错误经 `normalize_tool_result` 兜底为 `ok=false`。

| # | 工具名 | 参数 | 服务层入口（单一真源） | 副作用 | 实测载荷 / 耗时（2026-09-24，真实数据） |
|---|--------|------|----------------------|--------|----------------------------------------|
| 1 | `get_morning_brief` | `date=""`, `scope="report"`, `top_n=10` | `report_brief.build_report_brief`，旧行情范围使用 `morning_brief.build_brief` | 纯读 | 默认返回公开晨报、轮动和市场背景。`top_n` 用于 `scope=digest` 的旧行情摘要 |
| 2 | `get_news_sentiment` | `code=""`, `days=7`, `scope="auto"`, `top_n=10`, `min_news=3` | `news_events.stock_sentiment` / `stock_events` / `sentiment_ranking` | 纯读 | 榜单 **3,830 / 0.40s**；个股 **2,872 / 0.02s** |
| 3 | `get_data_health` | `scope="all"`, `task_key=""`, `limit=20` | `data_gap_alert.detect_data_gaps` / `data_inventory.build_inventory` / `task_history_storage.query_history` | 纯读 | all **9,713 / 0.18s**；gaps **216 / 0.00s** |
| 4 | `get_system_health` | `scope="all"` | `system_health.check_health` / `alert_router.get_stats` | 纯读 | **1,349 / 0.65s** |
| ~~5~~ | ~~`check_strategy_health`~~ | ~~`strategy_key`, `stock_code`, `count=250`~~ | ~~`strategy_health.health_check`~~ | — | ❌ **2026-09-24 已删除**（实测曾为 1,244 / 1.99s） |

#### 工具 1 `get_morning_brief` — 盘前晨报（spec 54）

2026-12-02 起，默认 `report` 按报表交易日读取 [112](112-盘前晨报与盘后复盘重构SPEC.md) 的公开晨报，使用与页面相同的上一交易日轮动和市场背景，包含接棒、延续、降温、日期、版本与证据链接。旧 `digest`、`sectors`、`picks`、`full` 按行情截止日查询公开资料，停用原 `plans` 范围。以下数值与裁剪契约记录旧摘要口径。

- `scope` 决定返回体：`digest`（默认）/`sectors`/`picks`/`plans`/`full`。
- **digest 的裁剪点**：去掉 `sectors.industries`（122 个行业，是体积主因）+ 关注池只留前 `top_n` 条；**其余元信息一律保留**（`coverage` / `weights` / `window` / `freshness` / `plans` / `disclaimer`）。
- 实测裁剪效果：**5,760 / 17,895 = 32%**（优于"<50%"要求）。
- `date` 缺省取库内最新晨报日；无数据返回 `error`，不抛。
- `build_brief` 为**规则化**实现，不含 LLM 调用。

#### 工具 2 `get_news_sentiment` — 新闻事件 + 个股情绪 + 榜单（spec 56）

- `scope="auto"`：有 `code` → 个股（情绪 + 事件）；无 `code` → 全市场榜单。
- **必须保留口径字段**：`basis`（三态）、`analyzed_ratio`（LLM 覆盖率）、`event_counts`；工具描述已写入"低覆盖率不可当共识"的约束。
- **事件列表截断到 30 条**：服务层最多给 50 条（单条约 250 字符），50 条可逼近/超预算；`count` 仍返回服务层真实总数，让模型知道被截断。

#### 工具 3 `get_data_health` — 数据缺口 + 完整性 + 任务历史（spec 46 + 47 + 17）

- `scope="all"` 返回 `{gaps, inventory, tasks}` 三块；**单块失败不影响其它块**（try/except 逐块兜底）。
- **只告知不自动补采**（spec 46 的设计）写进工具 docstring + 返回体 `note`，防止模型声称"已补采"。

#### 工具 4 `get_system_health` — 组件体检 + 告警积压（spec 53 + 50）

- `scope="all"` → `{overall, summary, items[10], alerts{counters,pending,fingerprints}}`。
- **探测点纯观察**：只调用 `check_health()`（以缺省 `PROBES` 执行，不注入、不初始化别的模块）与 `get_stats()`——spec 53 的硬约束（历史教训：调 `is_agent_ready()` 触发 Agently 初始化，体检从毫秒级劣化到 14.4s）。
- 描述提示模型：`counters.failed` 是**累计**值，`pending` 才代表当前积压。

#### ~~工具 5 `check_strategy_health` — 策略体检（spec 58）~~ ❌ **2026-09-24 已删除**

> 与 `client/services/strategy_health.py`、`POST /strategy/health`、spec 58 一同下线。删除理由：**单标的单时段**回测就下"healthy/weak"结论，外推性差，容易被误读为"算法判定这个策略可用"；用户不接受该定位，决定策略模块从 0 重构（详见文件头注记）。

- 入参校验后调 `health_check(key, code, count)`；`count` 夹到 `[30, 1000]`（默认 250）。
- 描述标注**耗时**（需拉 K 线并跑完整回测）。
- **明确不自动串联 Walk-Forward**（其 `param_grid` 必填且为分钟级，见 §2.3）。
- **已知行为（真实 LLM 冒烟发现，属设计而非缺陷）**：spec 58 的体检是**单标的**的，`stock_code` 必填。用户只问"双均线策略靠不靠谱"（不给标的）时，模型会**先追问标的**而不是凭空调工具——这与描述里"调用前先确认标的"的约束一致。冒烟用例据此改为带标的的问句后即命中（见 §5）。

### 2.3 明确**不**封装的候选（含理由）

| 候选 | 服务层入口 | 不封装的理由 |
|------|-----------|-------------|
| Walk-Forward（51） | `walk_forward.walk_forward(..., param_grid, ...)` | **`param_grid` 必填**且模型编不出可靠网格；多窗口重算为**分钟级**，单轮工具调用会撞超时与 20 轮预算。若要做，须先接"策略 meta 默认网格"或改成**发起 + 查状态两段式** |
| Brinson 归因（52） | `attribution.brinson_from_trades(trades, ...)` | **`trades` 必填**（成交流水列表），LLM 无法提供；必须先为它接一个 trades 来源 |
| [真实账户与回测净值对比（60）](60-实盘与回测净值快照SPEC.md) | `pnl_snapshot.snapshot_real / snapshot_backtest` | 工具未封装。该早期工具验收只有一个净值点。目前在回测页按共同交易日做明确范围的比较。 |
| 审批门预校验（57） | `approval_gate.check_eligibility()` | 内部流程件，无对话价值 |
| 各类采集触发（`/tasks/<key>/trigger`、`/review/*/run`、`/brief/push`、`/alerts/retry`、`collect-all`） | — | **有写库 / 发通知副作用**。若将来要给，须走 spec 57 的确认门，**不得**作为普通只读工具暴露 |

### 2.4 后续候选（本 spec 只登记，不计入 +5）

| 候选 | 卡点 | 可能的解法 |
|------|------|-----------|
| `get_review`（55 计划四态 + 61 大盘/个股复盘） | `GET /review/market` / `/review/stocks` **只读库内已落库日**：实测大盘仅 **2 天**、计划四态仅 **1 天**。要覆盖 spec 61 所称"可回溯 904 交易日"，只能走 `POST /review/*/run`——**会写库** | 读工具 + `date` 命中未落库日时返回"该日无复盘，需先触发"提示（不自动写库） |
| `get_fund_features`（30） | 无技术卡点，但口径特殊 | 描述**必须**声明"**估算**口径"（分钟量价大单估算，桥接无逐笔） |
| `get_task_list`（17） | 纯读无卡点 | 已由工具 3 的 `scope=tasks` 覆盖，**不必**单独成工具 |

### 2.5 不变量 / 边界

- **工具面**：`manager.count()` 由 **31 → 36**（+5）；**2026-09-24 回滚为 34**（删 `check_strategy_health` 与 `optimize_strategy`，见文件头注记）。`EXPECTED_TOOL_COUNT`、`TOOL_LABELS`、`chat.test.ts::ALL_TOOL_NAMES` 三处必须同步（C2），并新增 `test_every_tool_has_server_label` 守卫服务端标签。
- **定义体积预算：≤ 2,200 字符**（当时新增 5 个合计实测 **2,122**；现存 4 个实测 **1,649**）。
  初稿定的 1,800 是"5 × 既有工具均值 329"的推算，实际**不成立且不宜硬压**：这些工具参数更多（`get_news_sentiment` 有 5 个参数），而 `41-AI工具集描述优化SPEC` 正是靠**更丰富的参数描述**把工具选择准确率拉到 ≥90% —— 为凑一个推算出来的数字砍描述，是用准确率换 sizeof(prompt)。故预算按**实测值 + 约 4% 余量**重定为 2,200，并记录该取舍。
- **结果预算**：新增工具在**默认参数**下 ≤ **14,400 字符**（C3）。`get_morning_brief(scope="full")` 是**已声明的例外**（17,895，描述里写明可能被截断），默认路径为短摘要。
- **纯读**：4 个存活工具均不写库、不触发采集、不发通知。
- **降级安全**：服务层报错 / 抛异常 / 无数据 → 结构化返回（`{"error": ...}` 或空块 + `hint`），**不抛异常**、不伪造数据。
- **口径诚实**：情绪工具保留 `basis` / `analyzed_ratio`；数据体检保留"只告知不补采"；系统体检提示累计计数器与当前积压的区别。
- **已知可疑行为（已顺手清理）**：`client/ui/src/stores/chat.ts` 曾残留已下线工具的 `scan_strategy: '策略扫描'` 标签（选股器随 02-12 退役），本次删除。**注：2026-09-28 选股器重建为 `strategy_scanner.scan_market` 后，`scan_strategy` 恢复注册为工具，该标签连同 `chat_api.py` 的 `TOOL_LABELS`/`TOOL_STEPS`、`tools/__init__.py::ZOE_TOOLS`、`feishu/bridge.py` 的标签一并恢复启用（AI 工具总数 34 → 35）。**

---

## 3. 验收标准（已全部达成）

- [x] 5 个工具注册成功，`manager.count() == 36`；`EXPECTED_TOOL_COUNT` 同步为 36（`tests/test_action_registration.py`）——**2026-09-24 回滚为 4 个 / 34**，常量与前端映射已同步
- [x] 5 个工具均有特征测试（TDD：先写测试再实现）——`tests/test_diagnostic_tools.py`（现存 **46 例**，原 57 例含体检用例）：正常返回 / 空数据与无记录边界 / 参数裁剪 / 未知 scope / 服务层报错透传 / 单块失败降级 / 预算断言
- [x] **结果预算断言**：默认参数下 ≤ 14,400 字符（fixture 规模贴近真实：122 个行业；真实数据另测 §2.2）
- [x] **裁剪有效性断言**：`digest` < `full` 的 50%（合成 fixture 断言；真实数据 **32%**）
- [x] 描述落地：`get_data_health` 含"只告知不自动补采"；`get_news_sentiment` 保留 `basis`/`analyzed_ratio`（~~`check_strategy_health` 含耗时提示~~ 已删除）
- [x] 前端 `TOOL_LABELS` 补齐 5 个中文标签 + 清理陈旧 `scan_strategy`；`chat.test.ts::ALL_TOOL_NAMES` 补 5 个——**回滚后为 4 个**（删 `check_strategy_health` 与 `optimize_strategy` 标签）
- [x] 技能挂载：`charles-data` ← 晨报/新闻情绪/数据体检、`kris-risk` ← 系统体检、`zoe-analysis` ← ~~策略体检~~；三者的 `description` / `keywords` 同步补触发词（**回滚后已从 `zoe-analysis` 摘掉参数优化与体检的触发词与工具**）
- [x] **文档对账**：`10-AI工具集SPEC.md §4` 缺口分析更新；工具总数漂移（38/36/32/31）收敛；本 spec 进 `spec/README.md` 索引；`tests/test_skills.py` 的工具面断言同步
- [x] 后端 `pytest`：新增 57 例 + 相关回归共 **157 passed**（回滚后全量 **见 §5**）
- [x] 前端 `npx vue-tsc --noEmit` + `npx vitest run` 全绿（见 §5 实测记录）
- [x] 真实数据端到端：5 个工具均以真实服务层跑通（§2.2 的载荷/耗时列）
- [x] **真实 LLM 冒烟**（`demo/smoke_recent_tools.py`）：原 **5/5**（含策略体检）；**回滚后 4/4**——漏采问句 → `get_data_health`、系统问句 → `get_system_health`、消息面问句 → `get_news_sentiment`、盘前问句 → `get_morning_brief`
- [x] **新增回归守卫**（2026-09-24，补作）：`test_every_tool_has_server_label` —— 断言每个已注册工具都有服务端中文标签。根因见 §5：本次落地时只改了前端 `chat.ts`、漏了 `chat_api.py` 的三张服务端映射表，导致新工具在对话里显示**英文原名**；该测试让同类漂移在 CI 就红

---

## 4. 风险与前置依赖

- **前置依赖**：spec 46/47/50/53/54/56 的**服务层函数**，全部已 implemented。**工具层不引入任何新数据源**，只做包装 + 裁剪。
- **风险等级**：低（纯新增，无既有行为变更；无写操作）
- **主要风险与缓解**：
  1. **体积膨胀拖慢 LLM** → 已做一轮描述压缩（2,379 → 2,122）并定预算；后续迭代需继续守预算。
  2. ~~**`check_strategy_health` 耗时**~~ → 该工具已删除，风险消失。
  3. **长结果被截断** → 默认即裁剪 + 预算断言测试。
  4. **计数契约漏同步** → 三处已在同批更新，且测试会红；2026-09-24 补 `test_every_tool_has_server_label` 守住"服务端标签"这一处此前遗漏的漂移点。
- **已知遗留（供重构参考）**：验证 `check_strategy_health` 时回测日志出现 `[Sizer] 目标仓位不足 1 手 → 0 股`（`qty_pct=100.0`）——`45-全量审查修复SPEC` 已登记的 P0「Sizer 单位错」。同一现象也是**参数优化"看起来没作用"的真因**：高价股（如茅台约 1253 元/股）一手 ≈ 12.5 万 > 默认资金 10 万 → 所有参数组合恒为 0 成交、指标全 0。已记入 `02-12-SPEC §2.4` 供重构时避免重踩。
- **预计工作量**：2–3 人天（实际约 1 个会话内完成）

---

## 5. 实现锚点

- 实现：
  - **新增模块** `client/tools/diagnostic_tools.py`（`get_morning_brief` / `get_news_sentiment` / `get_data_health` / `get_system_health` + `register()` 返回 4）
  - ~~`client/tools/strategy_tools.py::check_strategy_health`（+ `register()` 返回 7）~~ ← **2026-09-24 已删除**，`strategy_tools.register()` 现返回 **5**
  - `client/tools/__init__.py`（新增 `diagnostic_tools.register(manager)`）
  - **模块归属与初稿的偏差**：初稿 §5 曾把工具 1–4 规划进 `market_tools.py`。落地时改放新模块 `diagnostic_tools.py`——`market_tools.py` 的语义是"行情数据"（其 docstring 明列行情/K线/涨跌停/概览/个股新闻），且已 509 行；把"简报 / 体检"塞进去既语义错位，也与 `38-代码质量修复与架构优化SPEC` 的"超大文件拆分"方向相反。
- 契约同步：`tests/test_action_registration.py`（`EXPECTED_TOOL_COUNT = 34` + 新增 `test_every_tool_has_server_label`）、`client/app/chat_api.py`（服务端 `TOOL_LABELS` / `TOOL_STEPS` / `TOOL_TIMEOUTS`）、`client/ui/src/stores/chat.ts`（`TOOL_LABELS`）、`client/ui/src/stores/chat.test.ts`（`ALL_TOOL_NAMES`）、`tests/test_skills.py`（工具面断言 + 加注）
- 技能挂载：`client/prompts/skills/{charles-data,kris-risk}/SKILL.md`（`zoe-analysis` 的参数优化/体检相关挂载与触发词已于回滚时摘除）
- 测试：`tests/test_diagnostic_tools.py`（现存 **46 例**）
- 冒烟脚本：`demo/smoke_recent_tools.py`（真实 LLM 端到端：现 4 个问句 → 对应工具，**4/4**）
- 文档：本 spec、`10-AI工具集SPEC.md §4`、`spec/README.md`
- **实测记录（2026-09-24，真实环境）**：
  | 项 | 数值 |
  |---|---|
  | 工具总数 | 31 → **36** →（回滚）**34** |
  | 新增定义体积 | **2,122 字符**（当时 5 个；现存 4 个实测 **1,649**） |
  | 全部定义体积 | 10,283 → 12,672（36 个）→ **11,375（34 个）** |
  | `get_morning_brief` digest / full | **5,760** / 17,895 字符（3.15s / 2.64s） |
  | `get_news_sentiment` 榜单 / 个股 | 3,830（0.40s）/ 2,872（0.02s） |
  | `get_data_health` all / gaps | 9,713（0.18s）/ 216（0.00s） |
  | `get_system_health` | 1,349（0.65s） |
  | ~~`check_strategy_health`~~ | ~~1,244（1.99s，verdict `no_signal`）~~ 已删除 |
  | 后端测试 | 新增 57 例 + 相关回归 157 passed；**回滚后全量 1724 passed / 15 skipped** |
  | 前端校验 | `vue-tsc --noEmit` 零错误；`vitest run` 全绿（回滚后 **51 文件 / 502 例**） |
  | **服务端标签漂移（本次缺陷）** | 落地时只改了前端 `chat.ts`，**漏改 `chat_api.py` 的 `TOOL_LABELS`**；而 `chat_api.py` 用 `TOOL_LABELS.get(tool_name, tool_name)` 缺映射回落**英文原名**，前端又是 `o.label || 前端映射` 优先用服务端值 → 新工具在对话里显示英文原名且无步骤说明。冒烟只断言了 `name/ok/summary`、漏了 `label`，故当时未发现。**已修**（补 4 个标签 + 4 条步骤）并加 CI 守卫 |

---

## 6. 兼容性影响

- **公共 import / API 路径**：**无变化** —— 纯新增注册项，不改既有工具签名、不改 REST 端点、不改 SSE 事件形状。
- **消费方已同步**（public contract，C2）：`EXPECTED_TOOL_COUNT`（31→36→**34**）、`client/app/chat_api.py`（服务端标签/步骤/超时三表）、`TOOL_LABELS`、`chat.test.ts::ALL_TOOL_NAMES`。
- **对 spec 48 不变量的取代**：`48-Agent技能规范与渐进式加载SPEC.md §2.4` 的"工具面不变（`manager.count()` 仍为 31，`tests/test_action_registration.py` 无需改动）"**已被本 spec 有意取代**；spec 48 真正要守的意图（**不引入 `read_file` 类技能读取工具**，靠确定性关键词路由）仍然成立，`tests/test_skills.py` 的断言已按此改写并加注。
- **System prompt 体积**：`auto` 模式下技能目录常驻体会因 `tools:` 挂载新工具而略增；按 spec 48 的 3,000 字符上限仍有充裕余量。
- **弃用**：无。

---

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-24 | 初稿：对账 spec 46–61 的 Agent 入口缺口，提出 Phase 1 追加 5 个纯读聚合工具 + 4 条工具面硬约束 + 4 项不封装理由 + 3 项后续候选 | - |
| 2026-09-24 | **落地**：新增 `client/tools/diagnostic_tools.py`（4 工具）+ `strategy_tools.check_strategy_health`，31 → 36；`tests/test_diagnostic_tools.py` 57 例（TDD 先红后绿）；三处计数契约同步（含删除陈旧 `scan_strategy` 标签）；三个技能 frontmatter 挂载 + 触发词；`test_skills.py` 工具面断言更新并加注。**两处自我更正**：① C3 的实测口径由 Flask 转义 body（21,630）更正为 `ensure_ascii=False` 真实载荷（17,895，超预算 3,495）；② 定义体积预算由推算的 1,800 重定为实测 2,122 + 余量 2,200，理由是 spec 41 已确认"丰富描述 = 工具选择准确率"，不宜为凑数字牺牲描述 | - |
| 2026-09-24 | **部分回滚（同日晚，用户决定策略模块从 0 重构）**：删除 `check_strategy_health`（工具 + `strategy_health.py` + `/strategy/health` + spec 58），并同批删除**参数优化**（`strategy_optimizer.py` / `optimize_strategy` 工具 / `/strategy/optimize` / 前端卡片 / `OptimizeResult.vue` / spec 02-12 参数优化节）与 **Walk-Forward**（`walk_forward.py` / `/strategy/walk-forward` / `WalkForwardResult.vue` / spec 51 硬删），**AI 工具数 36 → 34**，`strategy_tools.register()` 7 → 5。**同时修复本次落地遗留的服务端标签漂移**（`chat_api.py` 的 `TOOL_LABELS`/`TOOL_STEPS` 漏配新工具 → 对话显示英文原名），并新增 `test_every_tool_has_server_label` 守卫。删除理由：参数网格搜索是曲线拟合主要来源、单标的体检外推性差，用户不接受"由搜索/算法判定策略是否可行" | 用户决策 |
