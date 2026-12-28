/**
 * 指标看板 API（spec 92 一期 + 二期）
 *
 * 后端端点（`client/app/metrics_api.py`）：
 *   GET /api/local/metrics/quantiles?metric=agent|llm|tool&window=...
 *   GET /api/local/metrics/tokens?window=...
 *   GET /api/local/metrics/ttft?window=...
 *   GET /api/local/metrics/timeseries?metric=...&window=...
 *   GET /api/local/metrics/quality?window=...
 *   GET /api/local/metrics/conversations?window=...&limit=...
 *   GET /api/local/metrics/trace/<trace_id>
 *   GET /api/local/metrics/overview?window=...
 *
 * 风格对齐 `api/logs.ts`：`get<T>()` 后直接返回 `resp.data`（薄壳透传，不在前端重算分位）。
 */
import { get, post } from './client'
import type { ApiResponse } from '@/types'

/** 三个延迟指标键（= 接口 `metric` 的闭集取值） */
export type MetricKey = 'agent' | 'llm' | 'tool'

/** 时间窗口：`all` = 进程启动至今；其余为滚动窗口 */
export type MetricWindow = 'all' | '5m' | '1h' | '24h' | '7d'

/** 趋势图指标 */
export type TrendMetric =
  | 'requests'
  | 'llm_calls'
  | 'tool_calls'
  | 'tool_failures'
  | 'tokens'
  | 'p95_agent'
  | 'p95_llm'
  | 'p95_tool'

/**
 * metrics 端点的响应包裹。
 *
 * **为什么不直接改 `@/types` 的 `ApiResponse`**：`ApiResponse` 是全局公共类型（被 20+ 个
 * api 模块复用），为一个端点的 `ok` 字段去动公共契约会波及全量前端类型；spec 92 §2.4
 * 明确要求「前端在 `api/metrics.ts` 里显式声明为可选字段，不改 `ApiResponse`」。
 */
type MetricsEnvelope<T> = ApiResponse<T> & { ok?: boolean }

/** 分组行（llm 按 model / tool 按 tool_name；agent 无分组恒为 []） */
export interface MetricGroup {
  metric?: MetricKey
  group_label: string | null
  group_key: string
  samples: number
  count: number
  sum: number
  p50: number | null
  p90: number | null
  p95: number | null
  p99: number | null
  capped: boolean
  low_sample: boolean
  note: string | null
}

/** 分位端点载荷（spec 92 §2.4 逐字段写死，不得改名/删字段） */
export interface MetricQuantiles {
  metric: MetricKey
  metric_name: string
  window: MetricWindow
  window_semantics: 'cumulative_since_start' | 'cumulative_all_time' | 'rolling_window'
  since: string | null
  since_ts: number | null
  unit: 'seconds'
  /** 有限桶上界升序数组，**不含 +Inf**（从 REGISTRY 读出，前端据此算触顶提示的 maxBucket） */
  buckets: number[]
  group_label: string | null
  groups_by: string | null
  samples: number
  count: number
  sum: number
  p50: number | null
  p90: number | null
  p95: number | null
  p99: number | null
  /** p95 走 +Inf 回退分支（触顶）：此时 p95 是下界不是真值 */
  capped: boolean
  /** samples < 20：分位不可信 */
  low_sample: boolean
  min_samples_recommended: Record<'p50' | 'p90' | 'p95' | 'p99', number>
  groups: MetricGroup[]
  /** 窗口样本被截断（超出内存上限或进程未跑满窗口） */
  truncated?: boolean
  /** 闭集：null / "无样本" / "指标未启用（prometheus_client 未安装或 observability.metrics.enabled=false）" */
  note: string | null
}

/** 首 token 延迟载荷（结构与分位一致，metric 固定为 ttft） */
export interface TtftPayload extends Omit<MetricQuantiles, 'metric'> {
  metric: 'ttft'
}

/** Token 按模型行；`pricing_missing` 时三个 cost 与两个单价格全为 null（**绝不是 0**） */
export interface TokenModelRow {
  model: string
  input_tokens: number
  output_tokens: number
  total_tokens: number
  input_per_1k: number | null
  output_per_1k: number | null
  input_cost: number | null
  output_cost: number | null
  total_cost: number | null
  status: 'ok' | 'pricing_missing'
  /** 窗口口径才有的缓存/推理 token */
  cached_tokens?: number
  reasoning_tokens?: number
}

/** Token 端点载荷 */
export interface TokenUsage {
  window: MetricWindow
  window_semantics: 'cumulative_since_start' | 'cumulative_all_time' | 'rolling_window'
  /** 成本数据源：窗口样本逐次计价 / Prometheus 累计近似 */
  cost_source?: 'window_samples' | 'prometheus_counter'
  cost_semantics?: 'exact_by_call' | 'approximate'
  /** 计价方式：峰谷 / 混合 / 统一价 */
  pricing_basis?: 'peak_offpeak' | 'mixed' | 'uniform' | 'current_or_uniform'
  /** 交易日历不可用，高峰判定按工作日回退 */
  calendar_degraded?: boolean
  peak_tokens?: { input: number; cached: number; output: number } | null
  off_peak_tokens?: { input: number; cached: number; output: number } | null
  since: string | null
  since_ts: number | null
  currency: string
  note: string | null
  totals: {
    input_tokens: number
    output_tokens: number
    total_tokens: number
    /** 只累加 status === 'ok' 的模型；pricing_missing 的 token 计入 total_tokens 但不计成本 */
    total_cost: number
    pricing_missing_models: string[]
    cached_tokens?: number
    reasoning_tokens?: number
  }
  models: TokenModelRow[]
}

/** 趋势点 */
export interface TimeseriesPoint {
  ts: number
  ts_iso: string
  count: number
  sum: number
  p95: number | null
}

export interface TimeseriesPayload {
  metric: TrendMetric
  window: MetricWindow
  bucket_seconds: number
  points: TimeseriesPoint[]
}

/** 质量代理 */
export interface QualityPayload {
  window: MetricWindow
  window_semantics: 'cumulative_since_start' | 'cumulative_all_time' | 'rolling_window'
  since: string
  conversations: number
  tool_calls: number
  tool_failures: number
  tool_failure_rate: number | null
  zero_tool_conversations: number
  zero_tool_rate: number | null
  avg_llm_calls: number | null
  usage_missing: number
  top_failed_tools: Array<{ tool_name: string; failures: number }>
}

/** 对话列表行 */
export interface ConversationRow {
  ts: number
  ts_iso: string
  duration_ms: number
  llm_calls: number
  tool_calls: number
  outcome: string
  trace_id: string
  session_id: string
  final_chars: number
}

export interface ConversationsPayload {
  window: MetricWindow
  conversations: ConversationRow[]
}

/** trace 事件（JSONL 原样摘要） */
export interface TraceEvent {
  ts: number
  event_type?: string
  trace_id?: string
  agent_name?: string | null
  run_id?: string | null
  parent_run_id?: string | null
  model?: string
  duration_ms?: number | null
  action_name?: string
  success?: boolean
  failure_reason?: string
  clarification_id?: string
  origin_trace_id?: string
  execution_id?: string | null
  plan_version_id?: number | null
  error_kind?: string | null
  task_id?: number
  field?: string
  payload?: Record<string, unknown>
}

export interface TraceSummary extends TraceEvent {
  type: string
  duration_ms?: number | null
  llm_calls?: number
  tool_calls?: number
  outcome?: string
}

export interface TracePayload {
  trace_id: string
  event_count: number
  summary: TraceSummary | null
  events: TraceEvent[]
}

export interface SpanEvidence {
  type: string
  ts: number | null
  source?: string
  agent_name?: string
  task_id?: number
  failure_reason?: string
  error_kind?: string
  field?: string
  clarification_id?: string
  origin_trace_id?: string
  execution_id?: string
  plan_version_id?: number
  state?: string
  outcome?: string
  input?: Record<string, string | number | boolean>
  output?: Record<string, string | number | boolean>
  task_kinds?: string[]
  tasks?: Array<{ task_id: number; kind: string; code?: string; depends_on?: number; if_up?: string; status?: string; reason_code?: string }>
}

/** Trace 树节点（spec 93 §7.1） */
export interface TraceTreeSpan {
  span_id: string
  parent_id: string | null
  kind: 'run' | 'turn' | 'model' | 'tool' | 'routing'
  name: string
  start_ts: number | null
  end_ts?: number | null
  duration_source?: 'measured' | 'timestamps' | 'child_window' | null
  duration_ms: number | null
  ttft_ms?: number | null
  status: 'ok' | 'error' | 'running'
  tokens: {
    input: number
    output: number
    cached: number
    reasoning: number
  } | null
  cost: number | null
  currency?: string
  events?: SpanEvidence[]
  orphan?: boolean
  /** 框架编排层 run：没有独立事件，按 parent_run_id 推断出来的占位节点 */
  synthetic?: boolean
  children: TraceTreeSpan[]
}

export interface TraceTreePayload {
  trace_id: string
  event_count: number
  span_count: number
  truncated: boolean
  /** supervisor 直答合成事件数：无 requesting、无 usage，不建 span */
  ignored_synthetic?: number
  root: TraceTreeSpan | null
}

export interface TraceReviewPayload {
  trace: TracePayload
  tree: TraceTreePayload
}

/** 成本归因（spec 93 §7.2） */
export interface AttributionTraceRow {
  trace_id: string
  cost: number
  llm_calls: number
  tokens: number
  tool_calls: number
}

export interface AttributionToolRow {
  tool_name: string
  downstream_calls: number
  downstream_cost: number
  attributed: boolean
}

export interface AttributionRoundRow {
  round: number
  input_tokens: number
  output_tokens: number
  cost: number
  calls: number
}

export interface AttributionPayload {
  window: MetricWindow
  by_trace: AttributionTraceRow[]
  by_tool: AttributionToolRow[]
  by_round: AttributionRoundRow[]
  resend_cost: {
    estimated: boolean
    method: string
    tokens: number
    cost: number
    coefficient: number
  } | null
  total_cost: number
  unattributed_cost: number
  note: string | null
}

/** 相对变化告警（spec 93 §7.4） */
export interface AlertItem {
  metric: string
  level: 'warn' | 'info'
  current: number
  previous: number
  message: string
}

export interface AlertsPayload {
  window: MetricWindow
  alerts: AlertItem[]
  insufficient_data: boolean
}

/** 行为评测最新报告（spec 93 §2.6） */
export interface EvalFailure {
  case_id: string
  assertion: string
  detail: string
}

interface EvalLatency {
  count: number
  p50: number | null
  p95: number | null
  max: number | null
}

interface EvalTrial {
  case_id: string
  trial: number
  trace_id: string | null
  status: 'passed' | 'failed' | 'execution_error' | 'not_run'
  archive_status?: 'available' | 'missing' | 'incomplete'
  execution_evidence?: {
    record_version: 2
    status: 'verified' | 'missing' | 'incomplete' | 'unavailable'
    root_recorded: boolean
    reason?: string
  }
  reason?: string
  duration_ms: number | null
  first_visible_ms: number | null
  usage: {
    llm_calls: number | null
    cost: number | null
    currency: string | null
    status: 'measured' | 'missing' | 'partial' | 'unpriced' | 'no_model'
  }
}

export interface EvalPayload {
  available: boolean
  note: string | null
  report_file?: string
  mode?: 'mock' | 'live'
  started_at?: string
  case_count?: number
  assertion_instances?: number
  pass_rate?: number | null
  by_assertion?: Record<string, number | null>
  metrics?: {
    tool_selection_accuracy: number | null
    hallucination_rate: number | null
    memory_hit_rate: number | null
  }
  thresholds?: Record<string, number>
  thresholds_met?: boolean
  manual_review_required?: boolean
  failures?: EvalFailure[]
  new_failures?: [string, string][]
  fixed?: [string, string][]
  baseline_file?: string | null
  baseline_started_at?: string | null
  observation_limits?: { function?: string; performance?: string; cost?: string }
  run_id?: string | null
  label?: string | null
  dataset_id?: string | null
  observations?: {
    function: {
      trial_count: number
      passed: number
      failed: number
      execution_errors: number
      not_run?: number
      trial_pass_rate: number | null
      task_pass_rate: number | null
      all_trials_pass_rate: number | null
    }
    performance: { first_visible_ms: EvalLatency; duration_ms: EvalLatency }
    cost: { priced_trials: number; no_model_trials?: number; total: number | null; per_passed: number | null; currency: string | null }
  } | null
  trials?: EvalTrial[]
}

export interface EvalHistoryPayload {
  offset: number
  limit: number
  has_more: boolean
  reports: Array<{
    report_file: string
    mode: 'mock' | 'live'
    started_at: string | null
    label: string | null
    case_count: number
  }>
}

export interface EvalMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface EvalTracePayload {
  trace: TracePayload
  tree: TraceTreePayload
  messages: EvalMessage[]
}

export interface OverviewKpi {
  conversations: number
  llm_calls: number
  tool_calls: number
  tool_failures: number
  tool_failure_rate: number | null
}

export interface OverviewPayload {
  window: MetricWindow
  dashboard_since: string | null
  quantiles: Record<MetricKey, MetricQuantiles>
  tokens: TokenUsage
  quality: QualityPayload
  kpi: OverviewKpi
}

/** 取延迟分位 */
export async function getMetricQuantiles(
  metric: MetricKey,
  window: MetricWindow = 'all',
): Promise<MetricQuantiles> {
  const resp = (await get<MetricQuantiles>('/api/local/metrics/quantiles', {
    metric,
    window,
  })) as MetricsEnvelope<MetricQuantiles>
  return resp.data
}

/** 取 Token 用量与估算成本 */
export async function getTokenUsage(window: MetricWindow = 'all'): Promise<TokenUsage> {
  const resp = (await get<TokenUsage>('/api/local/metrics/tokens', {
    window,
  })) as MetricsEnvelope<TokenUsage>
  return resp.data
}

/** 取首 token 延迟 */
export async function getTtft(window: MetricWindow = 'all'): Promise<TtftPayload> {
  const resp = (await get<TtftPayload>('/api/local/metrics/ttft', {
    window,
  })) as MetricsEnvelope<TtftPayload>
  return resp.data
}

/** 取趋势序列 */
export async function getTimeseries(
  metric: TrendMetric,
  window: MetricWindow = 'all',
): Promise<TimeseriesPayload> {
  const resp = (await get<TimeseriesPayload>('/api/local/metrics/timeseries', {
    metric,
    window,
  })) as MetricsEnvelope<TimeseriesPayload>
  return resp.data
}

/** 取质量代理 */
export async function getQuality(window: MetricWindow = 'all'): Promise<QualityPayload> {
  const resp = (await get<QualityPayload>('/api/local/metrics/quality', {
    window,
  })) as MetricsEnvelope<QualityPayload>
  return resp.data
}

/** 取最近对话 */
export async function getConversations(
  window: MetricWindow = 'all',
  limit = 50,
): Promise<ConversationsPayload> {
  const resp = (await get<ConversationsPayload>('/api/local/metrics/conversations', {
    window,
    limit,
  })) as MetricsEnvelope<ConversationsPayload>
  return resp.data
}

/** 取单次 trace 的事件序列 */
export async function getTrace(traceId: string): Promise<TracePayload> {
  const resp = (await get<TracePayload>(
    `/api/local/metrics/trace/${encodeURIComponent(traceId)}`,
  )) as MetricsEnvelope<TracePayload>
  return resp.data
}

/** 取调用树（run → turn → model/tool） */
export async function getTraceTree(traceId: string): Promise<TraceTreePayload> {
  const resp = (await get<TraceTreePayload>(
    `/api/local/metrics/trace/${encodeURIComponent(traceId)}/tree`,
  )) as MetricsEnvelope<TraceTreePayload>
  return resp.data
}

/** 从同一份留存证据读取事件和调用树，不受看板统计起点限制。 */
export async function getTraceReview(traceId: string): Promise<TraceReviewPayload> {
  const resp = (await get<TraceReviewPayload>(
    `/api/local/metrics/trace/${encodeURIComponent(traceId)}/review`,
  )) as MetricsEnvelope<TraceReviewPayload>
  return resp.data
}

/** 取成本归因（按对话 / 工具 / 轮次） */
export async function getAttribution(
  window: MetricWindow = 'all',
): Promise<AttributionPayload> {
  const resp = (await get<AttributionPayload>('/api/local/metrics/attribution', {
    window,
  })) as MetricsEnvelope<AttributionPayload>
  return resp.data
}

/** 取相对变化告警 */
export async function getAlerts(window: MetricWindow = '24h'): Promise<AlertsPayload> {
  const resp = (await get<AlertsPayload>('/api/local/metrics/alerts', {
    window,
  })) as MetricsEnvelope<AlertsPayload>
  return resp.data
}

/** 取最新或指定的评测报告 */
export async function getEval(reportFile?: string): Promise<EvalPayload> {
  const url = '/api/local/metrics/eval'
  const resp = (await (reportFile ? get<EvalPayload>(url, { report_file: reportFile })
    : get<EvalPayload>(url))) as MetricsEnvelope<EvalPayload>
  return resp.data
}

export async function getEvalHistory(offset: number): Promise<EvalHistoryPayload> {
  const resp = (await get<EvalHistoryPayload>('/api/local/metrics/eval/history', { offset })) as MetricsEnvelope<EvalHistoryPayload>
  return resp.data
}

export async function getEvalTrace(reportFile: string, traceId: string): Promise<EvalTracePayload> {
  const url = `/api/local/metrics/eval/${encodeURIComponent(reportFile)}/trace/${encodeURIComponent(traceId)}`
  const resp = (await get<EvalTracePayload>(url)) as MetricsEnvelope<EvalTracePayload>
  return resp.data
}

/** 取首屏聚合数据 */
export async function getOverview(window: MetricWindow = 'all'): Promise<OverviewPayload> {
  const resp = (await get<OverviewPayload>('/api/local/metrics/overview', {
    window,
  })) as MetricsEnvelope<OverviewPayload>
  return resp.data
}

/** 重设看板统计起点，保留原始记录 */
export async function resetMetricsDashboard(): Promise<{ dashboard_since: string }> {
  const resp = await post<{ dashboard_since: string }>('/api/local/metrics/reset')
  return resp.data
}
