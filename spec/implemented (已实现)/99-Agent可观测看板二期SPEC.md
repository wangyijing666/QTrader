# Agent 可观测看板二期 SPEC（时间窗口 / 指标扩展 / 追踪）

- **状态**：implemented
- **领域**：infra / ai-agent
- **更新于**：2026-10-20
- **负责人**：QTrader

> **当前一句话**：一期（累计口径的四张卡）与二期（5m / 1h / 24h / 7d 窗口、TTFT、
> 趋势、质量代理、单次对话追踪）已全部落地；后端 124 条指标测试、前端 30 条看板测试
> 全绿，浏览器实测五个窗口与追踪抽屉可用。

## 1. 背景 / 目标

spec 92 一期只提供 `window=all`（Prometheus 累计），页面无法回答「最近一小时怎么样」。
本 spec 补齐：

1. 进程内滑动窗口样本（5m / 1h / 24h / 7d / all）；
2. 指标扩展：请求量、LLM/工具调用数、失败率、缓存/推理 token、TTFT、质量代理；
3. 前端整体重设计：统一四级字号、指标 tooltip、趋势图、追踪抽屉；
4. 单次对话按 `trace_id` 回放事件（瀑布图）。

## 2. 契约

指标说明可通过指针悬停或键盘聚焦打开，显示区域限制在视口内。按 Escape、滚动、调整窗口或移出焦点后收起。

### 2.1 窗口语义

| window | 数据源 | `window_semantics` | 说明 |
|---|---|---|---|
| `all` | `agent_llm_call` / `agent_tool_call` / `agent_conversation` | `cumulative_all_time` | **全部历史**（2026-10-21 持久化后） |
| `5m` / `1h` / `24h` / `7d` | `client/infra/metrics_window.py` | `rolling_window` | 按 `called_at` 从库过滤，**重启不丢** |

- 非法 window 一律 **HTTP 400**，`msg` 含「滑动窗口」，禁止静默降级；
- 响应必须带 `since` / `since_ts` / `samples` / `truncated`；
- `truncated` 在持久化后恒为 `false`（库不设样本上限，也不丢旧样本）。

### 2.2 新增 / 扩展端点（`/api/local/metrics` 前缀）

```text
GET /quantiles?metric=agent|llm|tool&window=...
GET /tokens?window=...
GET /ttft?window=...
GET /timeseries?metric=requests|llm_calls|tool_calls|tool_failures|tokens|p95_agent|p95_llm|p95_tool&window=...
GET /quality?window=...
GET /conversations?window=...&limit=50
GET /trace/<trace_id>
GET /overview?window=...
```

- `/timeseries` 空桶补 0，保证折线连续；
- `/trace` 只读最近 7 天 JSONL，单次最多 500 条，找不到时返回空数组而非 500；
- `/overview` 一次返回 KPI、三组分位、Token 和质量。各项使用同一截止时刻，同一请求内每张明细表的相同窗口只读取一次。输入输出 Token 趋势共享同批明细，告警的相邻时间窗互不重叠。
- 明细 SQL 读取失败时相应接口返回 HTTP 500 和 `{"code":500,"ok":false,"msg":"…","data":null}`。提示不含数据库连接信息。只有成功读取且没有记录才能呈现无样本。回归覆盖底层查询异常、空窗口和独立刷新，见 `tests/test_metrics_api.py`。

### 2.3 指标定义

| 指标 | 计算口径 |
|---|---|
| 对话数 | `finish_trace` 写入的 conversation 样本数 |
| LLM 调用数 | 有 `model.requesting` 的真实请求数（合成直答不计） |
| 工具调用数 / 失败率 | `action.completed` / `action.failed`，失败率 = 失败数 / 调用数 |
| 端到端延迟 | `finish_trace` 的 `elapsed_ms` |
| LLM 延迟 | `model.completed/model.status` 的 `duration_ms` |
| 工具延迟 | `action.started` → `action.completed` 的事件时间差 |
| TTFT | `model.requesting` → 首个 `model.streaming` 的事件时间差 |
| 零工具直答率 | `tool_calls == 0` 的对话占比 |
| 平均轮次 | 对话的 `llm_calls` 均值 |
| Token 缺失 | `model.meta` 无 usage 的真实请求数 |

### 2.4 前端契约

- 窗口切换：5 个按钮，切换后 KPI / 延迟 / Token / 质量 / 趋势 / 对话同步刷新；
- 窗口写 URL `?window=...`，刷新后保持。筛选按钮和卡片角标使用「5 分钟」「1 小时」「24 小时」「7 天」「全部」，接口仍接收原窗口标识。仅累计本次进程的数据标为「本次启动以来」；
- 工具耗时分组、成本归因、失败列表及执行证据共用同一份中文工具名和用途。表格和节点详情同时提供英文标识，便于核对原始记录。调用树用中文名称快速定位工具。没有中文记录的工具显示「工具用途未登记」并保留原始标识。
- 延迟区直接解释 P50、P90、P95、P99。四张耗时卡分别说明对话、模型调用、工具执行和首段流式内容的计时范围，单位用「秒」。趋势切换、词元用量、成本归因和质量指标随统计内容显示中文含义；
- 看板用中文展示已知对话结局、评测模式和校验项。模型名称、工具标识和轨迹编号保留用于核对记录；
- 字号只允许四级：32px 主数值 / 16px 标题 / 13px 正文 / 12px 辅助；
- 空数据、单块失败、样本不足、触顶、单价缺失都有明确状态，不出现 `NaN` / `undefined`；
- 对话和评测归档共用复盘面板。调用树与节点详情分区；宽屏并列，窄屏普通对话点击节点后切到详情，可返回调用树。宽屏默认检查有错误证据的失败节点，其次检查路由或根节点；窄屏先看调用顺序，直接点回复中的工具则进入对应节点。父节点有可核验的关联时，可从详情直接打开。事件时间线和评测对话可独立切换，Esc 关闭。
- 普通聊天在同一 AI 面板内展示执行回溯：宽屏将回复和回溯并排，窄屏在聊天与回溯间切换。回溯显示可展开的本轮问题和已发生的澄清续接；返回对话时保留会话、草稿、消息和原滚动位置，并将焦点还给打开回溯的控件。指标看板和评测试次仍使用抽屉。
- 普通对话和看板最近对话通过 `GET /api/local/metrics/trace/<id>/review` 单次读取本机留存事件，并以同一批事件构建概览、调用树和时间线。读取不受七日窗口或看板清除起点限制，最多展示 500 条事件，超限明确标记；旧时间线仅返回用于展示的摘要字段。评测读取独立试次归档，失败重试仍使用原报告和试次。未绑定 Trace 的历史回复明确提示，不根据时间猜测关联；已绑定但无事件时明确提示缺档。
- 2026-11-14 主应用浏览器验收：16 条早于旧接口查询窗口的留存 Trace 均能构建调用树。两种澄清在刷新后可沿发起轮和续轮双向核对；真实报价失败轮 `本地记录-174` 在对话及工具节点均显示数据源未连接，宽屏并排、窄屏切换均已检查。该结果计作失败回溯验收，不计作报价成功。
- 回复下方默认收起成功的工具明细，保留失败提示和逐项节点入口。「查看轨迹」默认进入复盘概览，呈现子任务结果、已归档原因、本轮起止时间及耗时最长的三个路由、模型或工具节点。耗时仅排序，不能相加当作端到端耗时。概览里的工具关联限定在同一轮宿主任务编号且命中唯一工具，其他情况进入根节点查看子任务证据；不把子流程自己的任务编号误当成路由编号。调用树、原事件时间线与发起轮或继续轮入口仍可访问。
- 节点详情区分功能证据、性能和时间：仅展示已采集的路由子项、工具白名单参数与返回摘要、失败原因或错误类型、耗时及其来源、已采集的首 Token 延迟、Token 与费用、开始结束时间和父节点。框架工具业务错误即使处在完成事件中也标为失败；同名工具按执行身份关联。缺失数据明确提示，不按时间推测节点，不补造历史证据。
- **表格固定高度 + 分页**：通用 `DataTable`，LLM/工具/Token 表每页 5 行、表体固定
  220px，最近对话每页 10 行、表体固定 320px；表头 sticky，`rows` 变化回到第 1 页；
  延迟卡统一 `min-height: 560px`，单列布局下也等高；
- **成本**：Token 卡按调用时段展示成本（峰谷、缓存命中拆分），契约见
  `spec/implemented (已实现)/100-Agent成本峰谷计价SPEC.md`。

## 3. 实现锚点

后端：

- `client/infra/metrics_window.py`：`WindowStore` / `store` / `parse_window` / `timeseries` / `token_summary` / `quality` / `conversations`
- `client/infra/agent_observability.py`：`handle_event` / `handle_stream_event`（TTFT）/ `finish_trace`（agent + conversation 样本）/ `load_trace`
- `client/infra/quantile.py`：`_window_payload`，`quantiles(metric, window)` 分流
- `client/services/llm_cost.py`：`_assemble_report` / `build_cost_report_from_summary`
- `client/app/metrics_api.py`：8 个端点
- `client/app/server.py`：安装事件 hook（已在一期完成）

前端：

- `client/ui/src/api/metrics.ts`：窗口类型、8 个请求函数、payload 类型
- `client/ui/src/utils/metricFormat.ts`：统一格式化与固定文案
- `client/ui/src/components/metrics/`：`MetricInfo` / `StatCard` / `LatencyCard` / `TrendChart` / `TraceDrawer`
- `client/ui/src/pages/MetricsPage.vue`：容器、KPI、趋势、Token、质量、对话表

测试：

- 后端：`tests/test_metrics_window.py`（17 条）、`tests/test_metrics_api.py`（新增窗口/趋势/质量/trace/overview/ttft 契约）、`tests/test_agent_observability.py`（TTFT、端到端写入）
- 前端：`src/pages/__tests__/MetricsPage.test.ts`（9 条）+ `src/components/metrics/__tests__/*`（16 条）

## 4. 验证口径

```bash
.venv/Scripts/python -m pytest tests/test_metrics_window.py tests/test_metrics_api.py \
  tests/test_metrics_quantile.py tests/test_llm_cost.py tests/test_agent_observability.py -q
# 126 passed

cd client/ui
npx vue-tsc --noEmit          # 仅剩 BacktestParamsDrawer 两个既存错误
npx vitest run                # 78 文件 / 758 例
npx vite build
```

浏览器实测（`/observability?window=1h`）：

```text
KPI: 对话 1 / LLM 2 / 工具 1 / 失败率 0.0%
端到端 P95 12.178s · LLM P95 4.496s · 工具 P95 0.234s · TTFT 3.675s
5m / 1h / 24h 切换后数据与 URL 同步
tooltip hover 可见；对话行点击打开追踪抽屉，显示事件偏移与耗时
```

## 5. 已知限制（必须如实展示）

1. 窗口样本从 MySQL 查询，重启后保留。看板清除只改变可见统计起点。
2. 明细查询不截断，长窗口仍需读取其范围内的所有样本。
3. TTFT 只取首个 delta，流式路径若被上层提前取消则该次无 TTFT；
4. trace 回放扫描 JSONL，受限于最近 7 天与单次 500 条；
5. 仅在未清除过看板且 `all` 的成本明细读取成功、没有模型样本时，沿用 Prometheus 累计估算。查询故障时不能使用累计数。
6. 成本依赖 `model.pricing` 单价表，未配置的模型需明确提示。

## 6. 兼容性影响

- 一期端点保留，新增 `window` 参数向后兼容（默认 `all`）；
- 非法窗口从「一律 400」变为「合法窗口 200 + 非法 400」，相关测试已同步；
- 前端 `MetricsPage.vue` 重写，旧 DOM class（`.metrics-card` 等）不再存在，页面测试已重写；
- 无新增 Python / npm 依赖。

## 7. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-10-20 | 初版：窗口存储、8 个端点、TTFT、趋势、质量代理、追踪抽屉、前端重设计 |
