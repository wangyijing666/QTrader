# Agent 延迟分位与 Token 成本看板 SPEC

- **状态**：implemented
- **领域**：infra
- **更新于**：2026-12-21
- **负责人**：QTrader

> 复现流程、看板时间窗和归档位置见 [评测指南](../../tests/eval/README.md)。评测用例与通过条件由 [93-SPEC](<93-量化Agent行为评测Harness SPEC.md>) 管理；普通对话路由事件见 [106-SPEC](106-Agent子任务执行与计划确认SPEC.md)。

> **当前一句话**：查询层、前端、采集层与**持久化**均已落地。
> Agently 事件驱动的 `client/infra/agent_observability.py` 把 LLM 延迟 / Token /
> 工具延迟 / 工具成败写入 `agent_llm_call` / `agent_tool_call` /
> `agent_conversation` 三张 MySQL 明细表，看板按窗口从库聚合，**进程重启不丢数**。
> 成本在 token 到达时按当时单价算好并冻结在行里，调价不回写历史。
> 成本基线文档已按用户决策删除（2026-10-21）。

---

## 1. 项目实况（2026-10-19 实测）

本节记录代码、配置、测试的**当前真实状态**，是后续所有契约的事实基础。凡与本节冲突的描述，以本节为准。

### 1.1 已落地

| 模块 | 文件 | 内容 | 测试 |
|---|---|---|---|
| 分位计算 | `client/infra/quantile.py` | `histogram_quantile` / `read_histogram` / `quantiles` / `snapshot` / `started_at` | `tests/test_metrics_quantile.py`（15 条） |
| 成本计量 | `client/services/llm_cost.py` | `load_pricing` / `estimate_cost` / `estimate_cost_detail` / `read_token_usage` / `build_cost_report` | `tests/test_llm_cost.py`（26 条） |
| HTTP 接口 | `client/app/metrics_api.py` | `GET /api/local/metrics/quantiles`、`GET /api/local/metrics/tokens` | `tests/test_metrics_api.py`（18 条） |
| 前端 API 层 | `client/ui/src/api/metrics.ts` | 类型定义 + 两个取值函数（薄壳透传） | `client/ui/src/api/metrics.test.ts`（5 条） |
| 前端页面 | `client/ui/src/pages/MetricsPage.vue` | 三张延迟卡 + Token 成本卡 | `client/ui/src/pages/__tests__/MetricsPage.test.ts`（9 条） |
| 前端入口 | `router/index.ts` → `/observability`；`Sidebar.vue` → 「指标看板」；`IconMetrics.vue` | 页面可访问 | `tests/test_spa_route_no_collision.py` 永久守卫路径不冲突 |

**实测结果（2026-10-19 重跑）**：

```text
tests/test_metrics_quantile.py   15 passed
tests/test_llm_cost.py           26 passed
tests/test_metrics_api.py        18 passed
前端 MetricsPage.test.ts + metrics.test.ts   14 passed
```

### 1.2 历史阻塞项（均已解除）

**阻塞一：采集链路断链（首要）—— 2026-10-20 已修复**

> 修复方式：`client/infra/agent_observability.py` 订阅 Agently `model.*` / `action.*`
> 事件，在 `server.create_app()` 中安装；`chat_api` 在 supervisor 执行线程开启 trace。
> 实测一次真实对话后：`llm count=2 / p50=5.0s`、`tool count=1 / p50=0.3s`、
> `tokens=43,889 input + 383 output`、看板四张卡全部有数。
> `model.meta` 的模型名从 `request.request_options.model` 回查（框架 telemetry.model 恒为 null），
> 流式 usage 需在 agent 创建时设置 `stream_options.include_usage=true`（已写入 `agent.py`）。
>
> **2026-10-21 现状**：以下表格描述的「无写入点」已不成立，采集同时写 Prometheus 与
> MySQL 明细表（§3.2.1），看板查询只读库。

| 指标 | 指标对象 | 修复前写入点（历史） |
|---|---|---|
| `agent` 端到端延迟 | `_AGENT_DURATION` | 有（`chat_api.py::chat_stream` 的 `track_agent_duration()`） |
| `llm` 延迟 | `_LLM_LATENCY` | 无 → 已补 |
| `tokens` 用量 | `_LLM_TOKENS` | 无 → 已补 |
| `tool` 延迟 | `_TOOL_DURATION` | 无 → 已补 |
| LLM 请求数 / 工具执行数 | `_LLM_REQUESTS` / `_TOOL_EXECUTIONS` | 无 → 已补 |

后果（历史）：

1. `/api/local/metrics/quantiles?metric=llm|tool` 恒返回 `samples=0`、`note="无样本"`；
2. `/api/local/metrics/tokens` 恒返回 `totals.total_tokens=0`、`note="无样本"`；
3. 看板四张卡中三张恒为空态——页面能打开，但没有数；
4. ~~`spec 91`（多模型路由）的成本分母恒为 0~~（该 spec 已于 2026-10-21 删除）。

**阻塞二：单价表为空 —— 2026-10-20 已解除**

历史状态为 `model.pricing: {}`、`model.pricing_currency: USD`，所有模型一律 `pricing_missing`。
现状：`client/settings.yaml` 已填 DeepSeek 峰谷价（CNY，`per_1m`，schema 真源见 `spec 100`），
未知模型仍按 `pricing_missing` 处理，不编造价格。

**阻塞三：成本基线未冻结 —— 2026-10-21 取消**

用户决策删除成本基线契约（原 §5）：明细表持久化后历史成本随时可查，冻结累计快照不再是
唯一数据源；其原依赖方 `spec 91` 也已整体删除。

### 1.3 断链复盘

**直接原因**：提交 `401d425`（`spec 97` Phase 5，对话执行统一到 supervisor 并退役旧单 agent 轨道）删除了 `_stream_text_generation` / `_handle_chat_tool_calls` 等约 1000 行旧轨道代码。LLM 延迟、Token、工具延迟的写入点原本只存在于这些函数中，随之一并消失，且未迁移到 supervisor 轨道。

**为什么没被发现**：

1. 指标模块的降级设计是「指标对象为 `None` 时静默不记」（`if _LLM_TOKENS:` 分支），删除调用点不产生报错或日志；
2. 查询层测试用 `monkeypatch` 直接往 REGISTRY 注入 Counter，不经过生产写入路径，因此全绿；
3. 看板页面对空态的处理是正确的（显示 `--` 与「无样本」），把「没接线」表现成了「还没跑过请求」。

这是「测试锁住了查询层、没锁住采集层」的典型盲区。**防再犯**：本 spec §6 新增「采集链路有真实写入」验收项，要求发一次真实请求后 `samples > 0`；`tests/test_metrics_wiring.py` 锁三条写入路径。

---

## 2. 背景与目标

### 2.1 问题

项目是单机进程内运行，没有 Prometheus Server、没有 Grafana（`requirements.txt` 无相关依赖）。`prometheus_client` 已经把三类延迟采集为 Histogram，但：

1. `/metrics` 只输出 Prometheus 原始文本，**分位查不出来**；
2. `record_llm_tokens` 只累加计数，**没有单价表与成本换算**；
3. 没有页面、没有路由、没有侧边栏入口，**看不到**。

### 2.2 目标

1. 纯 Python 从 `prometheus_client.REGISTRY` 读 Histogram，实现与 Prometheus `histogram_quantile` 同口径的线性插值，产出 `p50 / p90 / p95 / p99 / count / sum`，支持按 `model` / `tool_name` 分组；
2. 提供两个只读 JSON 接口，**空数据返回空态而不是报错**；
3. 单价表外置可配，**未配置单价一律返回 `None` 并标注 `pricing_missing`**；
4. 前端「指标看板」页，含路由、侧边栏入口与组件测试；
5. **恢复采集链路**：把 `llm` / `tool` / `tokens` 三类指标接回生产路径（§3）；
6. **持久化**：明细写 MySQL，看板跨进程重启不丢数（§3.2.1）。

### 2.3 非目标

- 不引入 Prometheus Server / Grafana / Pushgateway，不引入任何新依赖（只用已装的 `prometheus-client>=0.17.0`）；
- **不做明细表的自动归档 / 清理**：`agent_llm_call` 按调用量增长，单机低流量足够；需要瘦身时另开 spec，不在查询路径里静默删数据；
- 不做告警阈值；
- 不提供 `metric=all` 聚合形状（一个端点两种返回形状是漂移源头），前端并发三次请求。

---

## 3. 采集契约（已实现）

### 3.1 指标清单（写死）

指标对象定义在 `client/infra/metrics.py::setup_metrics`，本 spec **不改 buckets、不改指标名、不改标签维度**。

| `metric` | Prometheus 指标名 | 类型 | 标签分组键 | 桶上界（秒，升序；末位 `+Inf` 自动补） | 指标对象 |
|---|---|---|---|---|---|
| `agent` | `qtrader_agent_request_duration_seconds` | Histogram（无业务标签） | 无，`groups_by = null` | `[0.5, 1, 2, 5, 10, 30, 60, 120]` | `_AGENT_DURATION` |
| `llm` | `qtrader_llm_latency_seconds` | Histogram | `model` | `[0.5, 1, 2, 5, 10, 30]` | `_LLM_LATENCY` |
| `tool` | `qtrader_tool_execution_duration_seconds` | Histogram | `tool_name` | `[0.1, 0.5, 1, 5, 10, 30, 60]` | `_TOOL_DURATION` |
| `tokens` | `qtrader_llm_token_usage_total` | Counter | `model` × `direction`（`input` / `output`） | — | `_LLM_TOKENS` |

### 3.2 三条写入路径

| 路径 | 覆盖对象 | 埋点位置 | 依据 |
|---|---|---|---|
| A. Agently 执行事件 | supervisor 角色 agent、主 agent 直答、汇总 | 订阅 Agently 运行时事件 `model.completed` / `model.meta`，从 `payload["model_request_telemetry"]` 取 `model` / `duration_ms` / `usage` | `RuntimeEvents.attach_model_request_telemetry` 已在 `event_type in {"model.completed","model.meta"}` 时挂载该字段 |
| B. `call_llm` 直调 | `market_review` / `stock_review` / `signal_reviewer` / `intraday_analysis` / `llm_router` 等不走 Agently 的服务 | `client/services/llm_client.py::call_llm` 成功路径，读响应体 `usage` 与本地计时 | 该函数是这些模块唯一的 LLM 出口 |
| C. 工具执行 | 角色 agent 内全部工具调用 | `client/app/supervisor.py::_run_role_once` 的 `tool_start` / `tool_result` 分支 | 事件流已给出开始与结束，无需额外计时 |

### 3.2.1 持久化落库（2026-10-21）

三条路径的观测值在写 Prometheus / JSONL 的同时写入 MySQL 明细表，看板查询只读库：

| 表 | 一行代表 | 写入点 | 合并键 |
|---|---|---|---|
| `agent_llm_call` | 一次 LLM 调用（耗时、TTFT、tokens、成本、成败） | `agent_observability._on_model_meta` / `_on_model_completed` / `_on_model_failed` / `_on_model_streaming` | `call_key = response_id`，三条事件按 `ON DUPLICATE KEY UPDATE` 合并 |
| `agent_tool_call` | 一次工具调用（名称、耗时、成败） | `_on_action_completed` | 每次 `tool_result` 插一行 |
| `agent_conversation` | 一次对话（总耗时、LLM/工具轮次、结局） | `finish_trace` | `trace_id` |

**成本冻结**：`record_llm_call` 在 token 到达时调用
`llm_cost.estimate_cost_detail(..., at=该次调用时间)`，把 `period` / `currency` /
三个成本字段直接写进行里；后续查询与汇总只读这些字段，**不按当前单价重算历史**。
调价只影响新调用。

**成败口径**：流式请求内可能先出现 `model.status: failed`（中间尝试）、再出现
`completed`。`success` 以**最后一次事件**为准（`success = VALUES(success)`），
不采用「一旦失败就永久失败」的合并规则。

**容错**：观测写入失败只记录警告，避免中断对话。看板从 MySQL 读取失败时返回 HTTP 500 和统一错误体，不能以零调用或无样本代替失败。正常查询未命中仍返回 HTTP 200。

### 3.3 不变量（逐条）

1. **模型名口径 = 本次请求真实生效的模型名**（与 `spec 91` §2.4 第 2 条一致）。路径 A 取 `payload["model_request_telemetry"]["model"]`；路径 B 取 `call_llm` 内解析后的 `cfg["model_name"]`（即 `tier` 解析之后的最终值，不是配置文件里的主模型名）。取不到模型名 → **不写指标**并打 warning，不得用 `"unknown"` 或主模型名顶替。
2. **usage 缺失不等于 0**：响应体无 `usage` 字段或 `input_tokens` / `output_tokens` 缺失时，**不调用 `record_llm_tokens`**，改为打 warning。缺失与零是两件事——与 §4.5「缺单价不返回 0」同一条纪律。
3. **每个请求恰好记一次**：路径 A 按 `payload["model_request_telemetry"]["telemetry_key"]` 去重（框架生成，格式 `<response_id>:<attempt_index>:<event_kind>`），避免 `model.completed` 与 `model.meta` 重复计数。路径 B 与 A 不重叠（`call_llm` 不经过 Agently）。
4. **延迟口径**：
   - 路径 A 用 `model_request_telemetry.duration_ms`（毫秒转秒）；
   - 路径 B 在 `call_llm` 内用 `time.monotonic()` 包住 HTTP 调用；
   - 路径 C 用 `tool_result` 事件带出的 `duration_ms`（`_run_role_once` 已在 `tool_started` 记录起时刻）。
   - 若统一走 `track_llm_latency` / `track_tool_duration` 的 context manager，**必须避免二次计时**；也可新增 `record_llm_latency(model, seconds)` / `record_tool_latency(tool_name, seconds)` 薄封装（纯增量，不改既有签名）。
5. **工具计数口径**：一个 `tool_result` = 一次 `record_tool_execution` + 一次延迟观测；`tool_start` 只用于记录起时刻，不计数。被硬上限中止（`spec 97` 的 `TOOL_CALL_HARD_LIMIT`）时，未收到 `tool_result` 的工具不计——没有结束事件就没有可信耗时，不补 0。
6. **注册时机与幂等**：事件钩子必须在 `setup_metrics()` 成功之后注册，进程内只注册一次。`is_available() is False` 时不注册。
7. **任何异常不得冒泡**：埋点整体包在 `try/except Exception` 内，失败只打 warning，不影响对话、工具执行与复盘。
8. **不改既有函数签名**：`record_llm_request` / `record_llm_tokens` / `track_llm_latency` / `record_tool_execution` / `track_tool_duration` 的签名与行为不变（`tests/test_observability.py` 锁定）。
9. **采集侧的唯一合法增量**：`client/infra/metrics.py` 的指标定义保持原样；允许新增调用点与新增薄封装函数。

### 3.4 实现期必须实测的框架事实（不得假定）

- `agently.event_center.register_hook(callback, event_types=["model.completed"])` 在**流式执行**（`execution.get_async_generator(type="instant")`）下是否同样触发。supervisor 全部走流式；若只在非流式路径触发，路径 A 失效，须改用其他框架钩子，或退回在 `_summarize_with_agent` / `_run_role_once` 的流事件里找 usage。
- `model_request_telemetry.usage` 在当前上游（`commandcode.ai` / DashScope 等）是否真实返回 `prompt_tokens` / `completion_tokens`。实测缺什么就如实记录什么，不猜、不换算。
- 验证方式：一次性探针 `demo/_probe_metrics_wiring.py`，发一次真实 LLM 请求，断言 REGISTRY 中出现对应 `model` 标签的 `_count` 与 token 计数；输出落 `docs/metrics/metrics_wiring_<YYYYMMDD>.txt`。

### 3.5 若路径 A 不可用

退化为在 supervisor 的汇总调用与角色调用处手动计时——**只允许记延迟，不允许估算 token**。估算 token 与真实账单对不上，会污染成本基线。token 只能来自供应商 `usage`。

---

## 4. 查询契约（已实现，不得改动）

### 4.1 分位计算：`client/infra/quantile.py`

```python
SUPPORTED_METRICS: dict[str, str] = {
    "agent": "qtrader_agent_request_duration_seconds",
    "llm": "qtrader_llm_latency_seconds",
    "tool": "qtrader_tool_execution_duration_seconds",
}
GROUP_BY_LABEL: dict[str, str | None] = {"agent": None, "llm": "model", "tool": "tool_name"}
MIN_SAMPLES_RECOMMENDED: dict[str, int] = {"p50": 5, "p90": 20, "p95": 20, "p99": 100}
LOW_SAMPLE_THRESHOLD: int = 20

def histogram_quantile(q: float, buckets: Sequence[tuple[float, float]]) -> float | None: ...
quantile = histogram_quantile          # 别名

def read_histogram(metric_name: str, group_by: str | None = None) -> dict: ...
def quantiles(metric: str, *, window: str = "all") -> dict: ...
def snapshot() -> dict: ...
def started_at() -> tuple[str | None, float | None]: ...
```

`buckets` 参数 = `[(le, cumulative_count), ...]`，按 `le` 升序、累积计数单调不减，末位 `le = float("inf")`。

**算法（与 Prometheus `histogram_quantile` 同口径）**：

1. `buckets` 为空，或末位（`+Inf`）累积计数 `total == 0` → 返回 `None`；
2. `rank = q * total`；
3. 在**有限桶**（索引 `0 .. len(buckets)-2`）中取第一个满足 `cumulative >= rank` 的下标 `b`；
4. `b` 不存在（`rank` 落在 `+Inf` 桶区间）→ **回退分支**：返回 `buckets[len-2].le`（最后一个有限桶上界）；
5. `b == 0 且 buckets[0].le <= 0` → 返回 `buckets[0].le`；
6. 否则线性插值：`bucket_start = buckets[b-1].le if b > 0 else 0.0`，`bucket_end = buckets[b].le`，`count_in_bucket = buckets[b].cum - (buckets[b-1].cum if b > 0 else 0)`，`rank_in_bucket = rank - (buckets[b-1].cum if b > 0 else 0)`，返回 `bucket_start + (bucket_end - bucket_start) * rank_in_bucket / count_in_bucket`。

**契约示例（测试据此断言，浮点比较用 `pytest.approx(rel=1e-9)`）**：

工具桶 `[0.1, 0.5, 1, 5, 10, 30, 60]`，观测值 `0.05 / 0.3 / 0.8` → 累积计数 `[1, 2, 3, 3, 3, 3, 3]`，`+Inf` 桶 `3`：

| 分位 | `rank` | 落桶 | 结果 | `capped` |
|---|---|---|---|---|
| p50 | 1.5 | `le=0.5`（b=1） | `0.1 + 0.4 × (0.5/1) = 0.3` | false |
| p90 | 2.7 | `le=1`（b=2） | `0.5 + 0.5 × (0.7/1) = 0.85` | false |
| p95 | 2.85 | `le=1`（b=2） | `0.5 + 0.5 × (0.85/1) = 0.925` | false |
| p99 | 2.97 | `le=1`（b=2） | `0.5 + 0.5 × (0.97/1) = 0.985` | false |

全落 `+Inf` 桶：观测值 `100 / 110 / 120` → 有限桶累积全为 `0`、`+Inf` 桶 `3` → 四个分位皆 `60.0`（走步骤 4，**这是下界而非真值**），`capped = true`，`sum = 330.0`。

**不变量**：

1. **桶边界一律从 REGISTRY 的 `le` 读出，禁止硬编码**。返回的 `buckets` 字段 = 有限桶上界升序数组（不含 `+Inf`），必须与 `metrics.py::setup_metrics` 的 `buckets=` 逐元素相等。
2. **零观测时的桶边界来源**：带标签的 Histogram 在首次观测前在 REGISTRY 中完全不可见（连 `_count` 都没有）。此时回退读指标对象自身的 `_upper_bounds`——与构造 Histogram 时传的 `buckets=` 是同一份来源，仍不硬编码。
3. **纯函数、无 IO、无全局可变状态**（除读 REGISTRY）：可离线单测，不需要 Flask、网络或 DB。
4. **`capped` 定义**：对 `q = 0.95` 走了步骤 4 的回退分支时为 `true`。单调性保证：p95 被截断时 p99 同样被截断。
5. **输出精度**：`p50 / p90 / p95 / p99 / sum` 一律 `round(value, 6)`；`None` 不参与 `round`。
6. **`samples == count` 恒成立**：`count` 取 `_count` 原值（对齐 Prometheus 字段名），`samples` 是同一数值的显式可信度字段。
7. **任何异常不得冒泡**：REGISTRY 读取或 sample 解析异常 → 返回 `samples=0` 的空态载荷 + 对应 `note`，不抛、不 500。

### 4.2 窗口语义

数据源是 MySQL 明细表，窗口按 `called_at` / `started_at` 过滤：

- `all` = **库内全部历史**，`since` = 表内最早一条记录的时间；空表 `since = null`，**不编造时间**；
- `5m` / `1h` / `24h` / `7d` 采用 `(now - N 秒, now]`，响应带 `window_semantics="rolling_window"`。数据库保存整秒，当前秒纳入，下一秒排除，前后两个等长窗口无重叠。
- 每个请求只确定一次截止时刻和看板清除起点。概览内相同 SQL 与参数的明细只读一次，输入、输出 Token 趋势也共享本次查询。请求结束即释放，下次刷新重新查库。回归见 `tests/test_metrics_api.py` 与 `tests/test_agent_call_storage.py`。
- `all` 的 `window_semantics` 为 `"cumulative_all_time"`（持久化后不再有「进程启动至今」语义）；
- 响应必须带 `since`（`YYYY-MM-DD HH:MM:SS` 本地时间）、`since_ts`（epoch 秒，float）、`samples`；
- **非法 `window` 一律 `HTTP 400`**，`msg` 必须含「滑动窗口」字样，**禁止静默降级**；
- 分位用原始样本 nearest-rank 精确计算，不做桶插值，因此 `capped` 恒为 `false`。

Prometheus Histogram 仍保留给根路径 `/metrics` 文本端点，**不再参与看板查询**。

### 4.2.1 调试看板清除

- 工具栏的「清除看板数据」需二次确认，调用 `POST /api/local/metrics/reset`，在 MySQL 的 `agent_dashboard_state` 保存新的统计起点。调用与对话明细以秒记录，起点取下一整秒，清除发生的同一秒不计入新窗口。
- 「全部」只统计新起点以来的数据；滚动窗口及告警对比取各自窗口与新起点的交集。清除后空成本窗口不会回读 Prometheus 的累计数。概览通过 `dashboard_since` 返回起点，刷新、重启后继续显示并使用该值。
- 同时隐藏起点前的评测报告（见 spec 93）。原始指标、普通聊天、正式基线和评测归档保留，根路径 `/metrics` 的运维指标持续累计。

### 4.3 `GET /api/local/metrics/quantiles`

- Blueprint：`metrics_bp = Blueprint("metrics", __name__)`，路由 `@metrics_bp.get("/quantiles")`；
- 注册：`client/app/server.py::create_app` 内 `app.register_blueprint(metrics_bp, url_prefix="/api/local/metrics")`，插在 `performance_bp` 之后；
- 与既有的 `/metrics`（Prometheus 文本，根路径）不冲突；GET-only，不受 `csrf_protect` 影响；无鉴权，与既有本地 API 一致。

**Query 参数**：

| 参数 | 取值 | 缺省 | 非法值行为 |
|---|---|---|---|
| `metric` | `agent` \| `llm` \| `tool` | `agent` | `HTTP 400`，`msg = "metric 必须是 agent|llm|tool"` |
| `window` | `all` | `all` | `HTTP 400`，`msg = "window 仅支持 all；滑动窗口为二期，见 spec 92 §2.3"` |

**成功响应（HTTP 200）**：

```json
{
  "code": 200,
  "ok": true,
  "data": {
    "metric": "tool",
    "metric_name": "qtrader_tool_execution_duration_seconds",
    "window": "all",
    "window_semantics": "cumulative_all_time",
    "since": "2026-10-16 09:31:02",
    "since_ts": 1792161393.677,
    "unit": "seconds",
    "buckets": [0.1, 0.5, 1, 5, 10, 30, 60],
    "group_label": "tool_name",
    "groups_by": "tool_name",
    "samples": 11,
    "count": 11,
    "sum": 3.7,
    "p50": 0.09,
    "p90": 1.24,
    "p95": 3.02,
    "p99": 3.02,
    "capped": false,
    "low_sample": false,
    "min_samples_recommended": {"p50": 5, "p90": 20, "p95": 20, "p99": 100},
    "groups": [
      {
        "metric": "tool",
        "group_label": "tool_name",
        "group_key": "get_market_quote",
        "samples": 11,
        "count": 11,
        "sum": 3.7,
        "p50": 0.09, "p90": 1.24, "p95": 3.02, "p99": 3.02,
        "capped": false,
        "low_sample": false,
        "note": null
      }
    ],
    "note": null
  }
}
```

**字段语义**：

- `ok` 恒等于 `code == 200`。`client/ui/src/types` 的 `ApiResponse` 不含 `ok`，前端在 `api/metrics.ts` 里显式声明为可选字段，不改公共类型；
- `buckets`：有限桶上界升序数组，不含 `+Inf`；
- `group_label` / `groups_by`：`agent` 均为 `null`，`llm` 为 `"model"`，`tool` 为 `"tool_name"`（同一事实两个字段名，前者供卡片表头、后者供前端类型分支）；
- `groups`：`agent` 恒为 `[]`；`llm` / `tool` 每个标签组合一项，按 `samples` 降序、相同时按 `group_key` 字典序升序（排序写死，避免前端顺序抖动）；
- `low_sample`：`samples < 20`；
- `capped`：p95 走了 `+Inf` 回退分支；
- `note` 闭集：`null`（有样本）/ `"无样本"`（指标已启用但 `count == 0`）/ `"指标未启用（prometheus_client 未安装或 observability.metrics.enabled=false）"`（`is_available()` 为 `False`）。

**空数据响应（HTTP 200，不得报错）**：

```json
{
  "code": 200,
  "ok": true,
  "data": {
    "metric": "llm",
    "metric_name": "qtrader_llm_latency_seconds",
    "window": "all",
    "window_semantics": "cumulative_all_time",
    "since": null,
    "since_ts": null,
    "unit": "seconds",
    "buckets": [0.5, 1, 2, 5, 10, 30],
    "group_label": "model",
    "groups_by": "model",
    "samples": 0,
    "count": 0,
    "sum": 0.0,
    "p50": null,
    "p90": null,
    "p95": null,
    "p99": null,
    "capped": false,
    "low_sample": true,
    "min_samples_recommended": {"p50": 5, "p90": 20, "p95": 20, "p99": 100},
    "groups": [],
    "note": "无样本"
  }
}
```

**错误响应（写死的两种）**：

- 参数非法 → `HTTP 400`，`{"code": 400, "ok": false, "msg": "<上表文案>", "data": null}`；
- 底层意外异常（`quantiles()` 抛出非 `ValueError`）→ `HTTP 500`，`{"code": 500, "ok": false, "msg": "分位查询失败", "data": null}`。返回的是结构化错误体而非未捕获堆栈；`tests/test_metrics_api.py::test_underlying_failure_degrades_to_500_error_body` 锁定该行为。

### 4.4 `GET /api/local/metrics/tokens`

- 与 §4.3 同一 blueprint：`@metrics_bp.get("/tokens")`；
- query 只有 `window`，规则、错误码、`msg` 与 §4.3 一致；
- 底层异常同样返回 `HTTP 500` + `{"code": 500, "ok": false, "msg": "成本查询失败", "data": null}`。

**成功响应**：

```json
{
  "code": 200,
  "ok": true,
  "data": {
    "window": "all",
    "window_semantics": "cumulative_all_time",
    "since": "2026-10-16 09:31:02",
    "since_ts": 1792161393.677,
    "currency": "USD",
    "totals": {
      "input_tokens": 12000, "output_tokens": 3000, "total_tokens": 15000,
      "total_cost": 0.00654, "pricing_missing_models": []
    },
    "models": [
      {
        "model": "deepseek-v4.1-flash",
        "input_tokens": 12000, "output_tokens": 3000, "total_tokens": 15000,
        "input_per_1k": 0.00027, "output_per_1k": 0.0011,
        "input_cost": 0.00324, "output_cost": 0.0033, "total_cost": 0.00654,
        "status": "ok"
      }
    ],
    "note": null
  }
}
```

**空数据响应（HTTP 200）**：

```json
{
  "code": 200, "ok": true,
  "data": {
    "window": "all", "window_semantics": "cumulative_all_time",
    "since": null, "since_ts": null, "currency": "USD",
    "totals": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "total_cost": 0.0, "pricing_missing_models": []},
    "models": [],
    "note": "无样本"
  }
}
```

**逐字段规则**：

- `models` 按 `total_tokens` 降序、相同时按 `model` 字典序升序；
- 未配置单价的模型：`input_per_1k` / `output_per_1k` / 三个 cost 字段全为 `null`，`status = "pricing_missing"`；其 token 照常计入 `totals.total_tokens`，但成本不计入 `totals.total_cost`，模型名进入 `totals.pricing_missing_models`；
- `totals.total_cost` = 所有 `status == "ok"` 模型 `total_cost` 之和；
- `note` 是多个事实用「；」拼接的结果（实现口径）：
  - `"无样本"`（`models` 为空）；
  - `"部分模型单价未配置：<模型列表>"`（`pricing_missing_models` 非空）；
  - `"混币种求和：<币种列表>"`（配置了多个币种）；
  - 三者都不成立时为 `null`；同时成立时按上述顺序拼接。
- 未知 `direction` 标签值（异常数据）忽略并打 warning，不猜语义。

### 4.5 成本计量：`client/services/llm_cost.py`

```python
PRICING_MISSING = "pricing_missing"

def load_pricing() -> dict: ...
def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None: ...
def estimate_cost_detail(model: str, input_tokens: int, output_tokens: int) -> dict: ...
def read_token_usage() -> dict: ...
def build_cost_report() -> dict: ...
```

**单价表外置**（`client/settings.yaml`，纯新增键，`model` 段既有键语义不变）：

**schema 真源是 `spec 100`（峰谷计价）**，现行为：

```yaml
model:
  pricing_currency: CNY
  pricing:
    deepseek-v4.1-flash:
      timezone: Asia/Shanghai
      peak_days: [0, 1, 2, 3, 4]
      peak_periods:
        - { start: '09:00', end: '12:00' }
        - { start: '14:00', end: '18:00' }
      peak:      { input_cache_hit_per_1m: 0.04, input_cache_miss_per_1m: 2.0, output_per_1m: 8.0 }
      off_peak:  { input_cache_hit_per_1m: 0.02, input_cache_miss_per_1m: 1.0, output_per_1m: 4.5 }
```

旧格式 `input_per_1k` / `output_per_1k` 仍被 `_price_block` 兼容换算（×1000 转 per_1m），
但新配置一律用峰谷 per_1m。`pricing` 段缺失或为 `{}` 是合法初始状态：所有模型一律 `pricing_missing`。

**计算规则**：按调用时刻匹配 `peak` / `off_peak` 价块；输入拆
`cached_tokens`（命中价）与 `input - cached`（未命中价）；
`round(金额, 6)`；缺任一必需价 → `None` + `pricing_missing`。

**`estimate_cost_detail` 返回形状**：

```json
{
  "model": "deepseek-v4.1-flash",
  "input_tokens": 12000, "output_tokens": 3000,
  "input_per_1k": 0.00027, "output_per_1k": 0.0011,
  "input_cost": 0.00324, "output_cost": 0.0033, "total_cost": 0.00654,
  "currency": "USD",
  "status": "ok",
  "pricing_source": "settings.yaml:model.pricing"
}
```

未配置时：五个价格 / 成本字段全为 `null`，`"status": "pricing_missing"`。

**不变量**：

1. **未配置单价的模型返回 `None` 并标注 `pricing_missing`；绝不返回 `0.0`、绝不用默认价、绝不用其他模型的价**。宁可说没配，不编价格。
2. **只读**：只读 `settings.yaml` 与 REGISTRY，不写文件、不写库、不改配置。
3. **大小写与空白**：`model.strip()` 后精确匹配，不做大小写折叠、不做模糊匹配；空串 / `None` → `pricing_missing`。
4. **token 归一**：`max(0, int(x))`；两个 token 都为 0 且单价已配置 → `total_cost = 0.0`、`status = "ok"`（0 元来自 0 token，与「没配价」是两件事）。
5. **单价护栏**：缺失、非数值、`NaN`、`Inf`、`< 0`、布尔值 → 该模型整体视为未配置并打 warning，不抛异常。
6. **精度**：成本一律 `round(x, 6)`；token 为 `int`。
7. **币种**：`currency` 取 `model.pricing_currency`（缺省 `"USD"`）；不做汇率换算，混币种时按同币种求和并在 `note` 里如实标注。

### 4.6 样本可信度标注

分位在样本少时不可信（`count = 3` 的 p95 只是插值出的一个点），接口同时给出四个信号：

| 字段 | 含义 | 前端用法 |
|---|---|---|
| `samples` / `count` | 参与累计的观测次数 | 显示「样本 n」 |
| `low_sample` | `samples < 20` | 显示固定提示 |
| `capped` | p95 走了 `+Inf` 回退分支 | 显示固定提示 |
| `min_samples_recommended` | 各分位建议样本下限（`p50:5 / p90:20 / p95:20 / p99:100`） | 文档引用 |

**前端固定文案（不得改写措辞，测试据此断言）**：

- `low_sample === true` → `样本不足（<samples> 个，至少需 20 个），分位仅供参考`
- `capped === true` → `P95 已超过统计上限（<maxBucket> 秒），实际耗时更长`，`<maxBucket>` 取 `buckets` 的最大有限上界。没有上界数值时省略括号；

### 4.7 前端页面：`MetricsPage.vue`

**API 模块** `client/ui/src/api/metrics.ts`：

- `MetricKey = 'agent' | 'llm' | 'tool'`；
- `MetricGroup` / `MetricQuantiles` / `TokenModelRow` / `TokenUsage` 接口与 §4.3 / §4.4 的字段一一对应；
- `getMetricQuantiles(metric, window = 'all')` / `getTokenUsage(window = 'all')`，`get<T>()` 后返回 `resp.data`（薄壳透传，不在前端重算分位）。

**页面** `client/ui/src/pages/MetricsPage.vue`：

- 工具栏 `.metrics-toolbar`：窗口选择器 `.metrics-window`（只有 `all` 可用，另两个 `<option disabled>` 标注「二期」）、刷新按钮 `.metrics-refresh`、加载态、口径说明；
- 三张延迟卡 `.metrics-card[data-metric="agent"|"llm"|"tool"]`：主数值 P95（`note` 非空时为 `--`）、次行 P50/P90/P99、`样本 n` / `累计 <sum>s` / `起始 <since>`；`low_sample` / `capped` 各自独立 `v-if` 渲染 `.metrics-warn`；`note` 非空时渲染 `.metrics-note`；`groups` 非空时渲染 `.metrics-group-table`（列：分组 / 样本 / P95 / 上限触顶）；
- Token 卡 `.metrics-card[data-metric="tokens"]`：总 token、输入 / 输出、估算成本 `<currency> <total_cost>`；`status === 'pricing_missing'` 的行状态列显示 `单价未配置`、成本列显示 `--`（**绝不显示 0**）；`pricing_missing_models` 非空时显示固定文案 `部分模型单价未配置，成本合计不完整`；`note` 非空时渲染；按模型表 `.metrics-token-table`（列：模型 / 输入 / 输出 / 成本 / 状态）；
- 数值格式化统一走 `fmt` / `fmtInt` / `fmtCost`：`null` / `undefined` / `NaN` → `--`，秒值 3 位小数、token 千分位、成本 6 位小数；页面任何位置不得出现 `NaN` / `undefined` 字面量；
- 数据加载用 **`Promise.allSettled`**（三个 metric + tokens 共四个请求）：任一请求失败只让对应卡片进入错误态（`.metrics-error`，显示 `加载失败`），其余卡片照常渲染；
- 首次进入 `onMounted` 即 `loadAll()`。

**路由与入口**：

- 页面路径 `/observability`，`name: 'observability'`，`meta.title: '指标看板'`；
- 侧栏「观测」分组包含「运行监控」与「指标看板」。运行监控通过原生链接在新标签页打开独立运行的 Grafana，默认地址为 `http://127.0.0.1:3000/`，可通过 `VITE_QTRADER_GRAFANA_URL` 配置。指标看板在当前标签页进入 `/observability`；
- Grafana 运行监控采用中文面板标题、图例和告警状态，面板副标题解释统计含义。「模型运行」展示滚动 5 分钟的模型耗时 P95 和调用错误率，无调用时无样本。P95 为分桶估算，达到 30 秒时实际值可能更高。告警触发条件在看板中以中文显示，由 Prometheus 按原规则独立评估。[运行监控配置](../../client/infra/grafana/operations/overview.json) · [告警规则](../../client/infra/grafana/operations/alerts.yml)；
- **页面路径不得与 Flask 具体路由同名**：`/metrics` 已被 Prometheus 文本端点占用，页面若定成 `/metrics` 会出现「点侧边栏能进、按 F5 得到纯文本」。`tests/test_spa_route_no_collision.py` 永久守卫此约束，后续新页面同样适用。

**组件测试** `client/ui/src/pages/__tests__/MetricsPage.test.ts`（9 条）：

| 用例 | 断言 |
|---|---|
| 渲染不报错 | mock 四个接口返回正常数据 → `mount` 不抛；`.metrics-card` 数量为 4 |
| 空数据不崩（一） | 空态（`p95: null`、`count: 0`、`note: "无样本"`、`groups: []`）→ 渲染 `--` 与 `无样本`，无 `NaN` / `undefined` |
| 空数据不崩（二） | 接口返回 `data: null` → 仍渲染四张卡骨架，不抛异常 |
| 切换窗口交互 | 把 `select.metrics-window` 的值设为 `all` 并 `trigger('change')` → `getMetricQuantiles` +3、`getTokenUsage` +1 |
| 样本不足提示 | `low_sample: true` → `.metrics-warn` 文本含 `样本不足` |
| 触顶提示 | `capped: true` → 提示含 `P95 已超过统计上限` |
| 缺单价不显示 0 元 | `status: 'pricing_missing'` 的行 → 状态列含 `单价未配置`、成本列为 `--` |
| 刷新按钮 | 点击 `.metrics-refresh` 触发重新加载 |
| 分组表 | `groups` 非空时渲染 `.metrics-group-table` |

**测试命名**：必须为 `*.test.ts`。`client/ui/vitest.config.ts` 的 `include` 只收 `*.test.ts` / `*.test.tsx`，写成 `*.spec.ts` 会被静默跳过（假绿）。

---

## 6. 验收标准

### 6.1 查询层与前端

- [x] `client/infra/quantile.py` 的 `histogram_quantile` / `quantiles` / `read_histogram` 签名与 §4.1 一致
- [x] 纯算法用例：Prometheus 同口径插值示例四个分位逐值命中（`0.3 / 0.85 / 0.925 / 0.985`）
- [x] 纯函数边界：空数据（四个分位全 `None`）/ 单样本 / 全落最后桶（`capped=true`、`sum=330.0`）
- [x] 桶边界不硬编码：`read_histogram` 的桶边界与 `metrics.py::setup_metrics` 的三组 `buckets=` 逐元素相等；零观测时从指标对象 `_upper_bounds` 回退
- [x] 分组与排序正确（`llm` 按 `model`、`tool` 按 `tool_name`、`agent` 无分组；`samples` 降序）
- [x] 窗口语义：响应含 `window_semantics` / `since` / `since_ts` / `samples`；`window=2h` → `400` 且 `msg` 含「滑动窗口」
- [x] 空数据返回 `200` + `ok is True` + `p95 is None` + `count == 0` + `note == "无样本"`
- [x] 参数校验：`metric=foo` → `400` + `ok is False` + `data is None`；`metric` 缺省为 `agent`
- [x] 存储查询异常降级为空态（不冒泡）；非法 window 仍抛 `ValueError` 由 API 转 400
- [x] 单价表外置可配；缺单价 → `None` + `pricing_missing`；不返回 0 元；护栏不抛异常
- [x] Token 端点空态与排序正确
- [x] 前端页面、路由 `/observability`、侧边栏入口、图标齐备；指标相关 8 个测试文件 37 条全绿
- [x] 页面路径不与 Flask 路由冲突，由 `tests/test_spa_route_no_collision.py` 守卫
- [x] `/metrics` 与 `/api/health` 响应不变

### 6.2 采集与持久化（本 spec 的完成条件）

- [x] **采集链路有真实写入（§3）**：2026-10-21 实测一次真实对话后，
  - `agent_llm_call` 落 1 行，`call_key` / `trace_id` / `model=deepseek-v4.1-flash` / `duration_ms` / `ttft_ms` / tokens / 成本齐全；
  - `agent_conversation` 落 1 行，`trace_id` 与 LLM 行一致、`llm_calls=1`；
  - `/quantiles?metric=llm` 的 `groups[].group_key` 是真实生效模型名，`/tokens` 的 `models[].model` 与之一致；
  - 同一请求不重复计数：`meta` / `completed` / `failed` 三条事件按 `response_id` 合并成一行；
  - 供应商未返回 `usage` 时 `input_tokens`/`output_tokens` 保持 `NULL` + `usage_missing=1`，不写 0；
  - 测试：`tests/test_metrics_window.py`（20 条）、`tests/test_agent_observability.py`（32 条）锁定写入与聚合。
- [x] **持久化跨重启**：2026-10-21 实测 —— 写入后杀掉 Flask 并重启，`/quantiles?metric=llm&window=all` 仍返回 `count=1`、`p50=7.834898`，`/tokens` 仍返回 `total_tokens=38169`、`total_cost=0.002655 CNY`（改造前此处归零）。
- [x] **成本冻结**：成本在写入时按调用时段计价并落库；查询只读行内成本，不按当前单价重算。
- [x] **单价表已填**：`model.pricing` 为 DeepSeek 峰谷价（CNY，`per_1m`，schema 真源见 `spec 100`）；未知模型仍返回 `pricing_missing`。
- [x] 前端门禁：指标相关 `vue-tsc --noEmit` 零错误；`vitest run` 8 文件 37 条全绿。
  - **实测口径（2026-10-21）**：全量 `vue-tsc --noEmit` 仍有 **2 条既有错误**（`src/pages/strategy/BacktestParamsDrawer.vue` 的 `baseSchemas` / `sizingSchemas` 可能为 `undefined`），与本次改动无关、未修复。
- [x] **全量回归零新增失败**：`pytest tests/` 为 `23 failed / 3343 passed`；用同一份 `settings.yaml` 在改动前代码（`b5fdb67`）上跑相同失败文件，失败集合完全一致（19 条，另 4 条为全量顺序下的既有波动）。
- [x] `spec/README.md` 索引状态更新为 `implemented`。

### 6.3 已取消的验收项

- ~~成本基线落盘~~：2026-10-21 用户决策删除。理由：明细表持久化后历史成本随时可查，冻结一份累计快照不再是唯一数据源；且原「基线」定义（路由关闭时同批请求的成本）本就属于重放器职责。
- ~~`tests/test_metrics_wiring.py` / `demo/_probe_metrics_wiring.py`~~：由 `tests/test_metrics_window.py` + `tests/test_agent_observability.py` 覆盖同一行为。

---

## 7. 风险与前置依赖

**前置依赖**：

1. `prometheus-client>=0.17.0`（`requirements.txt`，已装）—— 仅供根路径 `/metrics` 文本端点；
2. **MySQL `QTrader` 库**（建表见 `Mysql/QTrader.sql` / `local_db._SCHEMA`）；库不可用时看板降级空态，对话主流程不受影响；
3. `observability.metrics.enabled=true`（`client/settings.yaml`，当前为 true）—— 影响 Prometheus 写入，不影响明细表落库。

**风险等级**：低。

| # | 风险 | 影响 | 缓解（写进契约） |
|---|---|---|---|
| R1 | 样本少时分位不可信 | 数字被当成结论 | `samples` / `low_sample` / `min_samples_recommended`，前端固定提示（§4.6） |
| R2 | ~~`+Inf` 桶截断~~ **已消除（2026-10-21）** | — | 持久化后分位用原始样本 nearest-rank 精确计算，`capped` 恒 `false` |
| R3 | ~~进程重启归零~~ **已消除（2026-10-21）** | — | 明细写入 MySQL；实测重启后 `window=all` 数据仍在 |
| R4 | ~~桶内线性插值偏差~~ **看板路径已消除** | — | `histogram_quantile` 仅作为纯函数保留与单测，不再参与看板查询 |
| R5 | 单价来源不可考 | 成本数字整条链失信 | 未配置即 `pricing_missing`；成本按调用时段冻结在行内，不按当前价重算 |
| R6 | 采集断链静默（2026-10-19 已发生一次） | 看板「能打开、没有数」且被误认为已实现 | §6.2 真实写入验收 + `tests/test_metrics_window.py` 锁聚合 |
| R7 | 组件测试写成 `*.spec.ts` 永不执行（假绿） | 组件测试形同不存在 | 命名为 `*.test.ts`；验收须确认 `vitest run` 输出中列出该文件 |
| R8 | 框架事件钩子在流式执行下可能不触发 | 路径 A 失效 | 已用真实流式对话实测（§6.2），事件正常触发 |
| R9 | 明细表按调用量增长，无自动清理 | 长期运行后表变大 | 明确列为非目标（§2.3）；单机低流量足够，需要时另开 spec |
| R10 | 流式重试导致 `ttft_ms > duration_ms` | 单次记录看似矛盾 | `duration_ms` 取框架 telemetry（最后一次尝试），TTFT 取首个 delta；两者口径不同，已在表注释写明 |

### 7.1 已知局限：~~桶分辨率决定分位精度~~

**已不适用（2026-10-21）**：看板分位改读原始样本后，精度只受样本量影响，不再受 buckets 分辨率限制。`histogram_quantile` 仍保留，用于 `/metrics` 相关纯函数测试。

---

## 8. 实现锚点

**查询层**：

- `client/infra/quantile.py`：`histogram_quantile` / `quantile` / `read_histogram` / `quantiles` / `snapshot` / `started_at` / `SUPPORTED_METRICS` / `GROUP_BY_LABEL` / `MIN_SAMPLES_RECOMMENDED` / `LOW_SAMPLE_THRESHOLD` / `NO_SAMPLE_NOTE`
  - `quantiles()` 统一走 `_window_payload` → MySQL；`read_histogram` 仅保留给纯函数测试与 `/metrics` 对照
- `client/infra/metrics_window.py`：`WindowStore.query` / `count` / `timeseries` / `token_samples` / `token_summary` / `quality` / `conversations` / `clear`（`clear` 强制校验 `_test` 库）；`parse_window` / `WINDOWS` / `BUCKET_SECONDS`
- `client/services/agent_call_storage.py`：`record_llm_call`（upsert by `call_key`）/ `record_tool_call` / `record_conversation` / `fetch_llm_calls` / `fetch_tool_calls` / `fetch_conversations` / `earliest_ts`
- `client/services/llm_cost.py`：`PRICING_MISSING` / `load_pricing` / `estimate_cost` / `estimate_cost_detail` / `read_token_usage` / `build_cost_report` / `build_cost_report_from_window` / `_sample_cost`（优先读冻结成本）
- `client/app/metrics_api.py`：`metrics_bp` / `get_quantiles` / `get_tokens` / `get_timeseries` / `get_ttft` / `get_quality` / `get_conversations` / `get_trace` / `get_overview`
- `client/app/server.py`：`create_app` 内注册 `metrics_bp`
- `client/ui/src/api/metrics.ts`；`client/ui/src/pages/MetricsPage.vue`；`client/ui/src/components/metrics/*`；`client/ui/src/components/icons/IconMetrics.vue`；`client/ui/src/router/index.ts`；`client/ui/src/components/layout/Sidebar.vue`

**数据库**：

- `Mysql/QTrader.sql` + `client/services/local_db.py::_SCHEMA`：`agent_llm_call` / `agent_tool_call` / `agent_conversation` 三张表（DDL 双份同步）

**采集层**：

- `client/infra/agent_observability.py`：`install` / `handle_event` / `begin_trace` / `finish_trace` / `reset_for_tests`；
  订阅 `model.requesting|streaming|meta|status|completed|failed`、`action.started|completed|failed` 等事件；
  写入 `window_store.record_llm_call` / `record_tool_call` / `record_conversation` / `record_ttft`
- `client/infra/metrics.py`：Prometheus 指标（`record_llm_latency` / `record_tool_latency` / `record_usage_missing` / `record_agent_conversation` 等）
- `client/app/agent.py`：`stream_options.include_usage=true`
- `client/app/server.py`：`create_app()` 安装事件 hook；`/api/local/agent/observability` 返回采集统计
- `client/app/chat_api.py`：`chat_stream` 生成 `trace_id` 并在 SSE `meta` 中下发；supervisor 线程 `begin_trace` / `finish_trace`
- `client/settings.yaml`：`model.pricing_currency: CNY` + `model.pricing`（DeepSeek 峰谷价，schema 见 `spec 100`）

**测试**：

- `tests/test_metrics_window.py`（20）：窗口过滤、nearest-rank、分组、token 汇总、质量、对话排序、`clear` 库名护栏
- `tests/test_metrics_quantile.py`（16）：纯算法 + DB 载荷 + 降级
- `tests/test_metrics_api.py`（35）：端点契约与窗口聚合
- `tests/test_llm_cost.py`：计价、缺价、峰谷、成本冻结
- `tests/test_agent_observability.py`（32）：事件解析、去重、usage_missing、TTFT、trace
- `tests/test_observability.py`：Prometheus 指标对象与 buckets 不变
- 前端：`api/metrics.test.ts`（5）+ `pages/__tests__/MetricsPage.test.ts`（11）+ `components/metrics/__tests__/*`（21）

**文档 / 示例**：

- `docs/2026-10-16-指标看板Phase2实测记录.md`（历史记录，其中桶精度结论已被持久化取代）
- `demo/_probe_agent_observability.py`、`demo/_verify_metrics_board.py`

---

## 9. 兼容性影响

**新增**：

- `client.services.agent_call_storage`（明细写入与查询）
- 三张 MySQL 表：`agent_llm_call` / `agent_tool_call` / `agent_conversation`
- `GET /api/local/metrics/quantiles` / `tokens` / `timeseries` / `ttft` / `quality` / `conversations` / `trace/<id>` / `overview`（GET-only，不受 `csrf_protect` 影响；无鉴权）
- `client/ui/src/api/metrics.ts`、`client/ui/src/pages/MetricsPage.vue`、`client/ui/src/components/metrics/*`、`IconMetrics.vue`

**修改**：

- `client/infra/metrics_window.py`：数据源由进程内 `deque` 改为 MySQL 明细表；删除通用写入接口
  （`record` / `record_counter` / `record_llm` / `record_tool` / `record_tokens`），
  改为语义化的 `record_llm_call` / `record_tool_call` / `record_conversation` / `record_ttft`；
  读方法签名不变
- `client/infra/quantile.py`：`quantiles()` 统一读库；`read_histogram` 保留为纯函数路径
- `client/services/llm_cost.py`：`build_cost_report_from_window` 优先读落库冻结成本，仅 `pending` 样本补算
- `client/services/local_db.py::_SCHEMA` + `Mysql/QTrader.sql`：新增三张表（DDL 双份同步）
- `client/app/metrics_api.py`：窗口端点数据源改为库；响应 `window_semantics` 的 `all` 值为 `cumulative_all_time`
- `client/settings.yaml`：`model.pricing` 已填 DeepSeek 峰谷价
- `client/ui/src/api/metrics.ts`：`window_semantics` 联合类型增加 `cumulative_all_time`

**不改**：

- `client/ui/src/types` 的 `ApiResponse`
- `client/infra/metrics.py` 的指标名、buckets、`record_*` / `track_*` 签名
- 根路径 `/metrics`（Prometheus 文本）与 `/api/health` 响应

**弃用**：

- `metrics_window.WindowStore` 的内存写入接口（`record` / `record_counter` / `record_tokens` / `record_llm` / `record_tool`）
- `tests/test_metrics_wiring.py` / `demo/_probe_metrics_wiring.py` 计划（由现有测试覆盖，不再单独建）

---

## 10. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-10-16 | 初稿：延迟分位查询与 Token 成本看板 |
| 2026-10-16 | 查询层与前端落地：`quantile.py` / `llm_cost.py` / `metrics_api.py` + `MetricsPage.vue` / 路由 / 侧边栏；后端 59 条、前端 14 条用例。实现期勘误：`read_histogram` 的 `buckets` 含 `+Inf`，对外载荷才剔除；带标签 Histogram 零观测时 REGISTRY 不可见，桶边界回退读 `_upper_bounds` |
| 2026-10-16 | 页面路径由 `/metrics` 改为 `/observability`：前者与 Prometheus 文本端点同名，F5 会得到纯文本；新增 `tests/test_spa_route_no_collision.py` 永久守卫 |
| 2026-10-19 | **前提复核发现采集断链**：`spec 97` Phase 5（提交 `401d425`）退役旧轨道时删除了 LLM 延迟 / Token / 工具延迟的唯一写入点且未迁移。本 spec 新增 §3 采集契约、§6.2 真实写入验收与风险 R6，状态重新阻塞。查询层与前端契约不变 |
| 2026-10-19 | **全文重写**：按项目实况重组为「实况 → 采集契约 → 查询契约 → 基线契约 → 验收」，行号锚点改为符号引用，错误码与 `note` 拼接口径按实现如实记录，测试数量改用实测值 |
| 2026-10-21 | **指标持久化 + 删除成本基线（partially → implemented）**：用户决策「指标应该是持久化的」「成本基线作用不大，可以删除」。① 新增三张 MySQL 明细表与 `agent_call_storage.py`，`metrics_window` 改为按窗口从库聚合，看板不再随重启归零；② 分位改用原始样本 nearest-rank，桶截断与插值偏差（原风险 R2/R4）随之消除；③ 成本在 token 到达时按调用时段计价并冻结在行内，查询不按当前价重算历史；④ 删除 §5 成本基线契约（原依赖方 `spec 91` 已整体删除，见索引变更记录）；⑤ `window_semantics` 的 `all` 改为 `cumulative_all_time`。实测：重启后 `window=all` 仍返回 `count=1` / `total_tokens=38169` / `¥0.002655`；全量回归 `23 failed / 3343 passed`，失败集合与改动前完全一致 |
