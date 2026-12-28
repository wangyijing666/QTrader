<script setup lang="ts">
defineOptions({ name: 'MetricsPage' })
/**
 * 指标看板（spec 92 一期 + 二期）
 *
 * 结构：时间窗口 → 概览 → 延迟分布 → 趋势 → 词元成本 → 对话质量 → 最近对话。
 *
 * 三条硬约束：
 * 1. 样本不足、超出统计上限和单价缺失时明确提示；
 * 2. 空数据不崩：null / undefined / NaN 一律渲染 `--`；
 * 3. 请求用 `Promise.allSettled`，单块失败只影响该区域。
 *
 * 字号只允许四级：L1 32px 主数值 / L2 16px 标题 / L3 13px 正文 / L4 12px 辅助。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  getAlerts,
  getAttribution,
  getConversations,
  getEval,
  getEvalHistory,
  getEvalTrace,
  getOverview,
  getTimeseries,
  getTokenUsage,
  getTtft,
  getTraceReview,
  resetMetricsDashboard,
} from '@/api/metrics'
import type {
  AlertsPayload,
  AttributionPayload,
  ConversationsPayload,
  EvalHistoryPayload,
  EvalMessage,
  EvalPayload,
  MetricWindow,
  OverviewPayload,
  TimeseriesPayload,
  TokenUsage,
  TracePayload,
  TraceTreePayload,
  TrendMetric,
  TtftPayload,
} from '@/api/metrics'
import LatencyCard from '@/components/metrics/LatencyCard.vue'
import StatCard from '@/components/metrics/StatCard.vue'
import TraceDrawer from '@/components/metrics/TraceDrawer.vue'
import ExecutionIndex from '@/components/metrics/ExecutionIndex.vue'
import TrendChart from '@/components/metrics/TrendChart.vue'
import ToolIdentity from '@/components/metrics/ToolIdentity.vue'
import DataTable, { type DataColumn } from '@/components/metrics/DataTable.vue'
import {
  conversationOutcomeText,
  fmtCost,
  fmtDecimal,
  fmtInt,
  fmtRate,
  fmtSeconds,
  lowSampleText,
  p95Text,
} from '@/utils/metricFormat'

const WINDOWS: Array<{ value: MetricWindow; label: string }> = [
  { value: '5m', label: '5 分钟' },
  { value: '1h', label: '1 小时' },
  { value: '24h', label: '24 小时' },
  { value: '7d', label: '7 天' },
  { value: 'all', label: '全部' },
]

const TREND_TABS: Array<{
  value: TrendMetric
  label: string
  valueKey: 'count' | 'p95' | 'sum'
  unit: string
  description: string
}> = [
  {
    value: 'requests', label: '对话数', valueKey: 'count', unit: ' 次',
    description: '每个时段记录的对话次数。',
  },
  {
    value: 'p95_llm', label: '模型耗时（P95）', valueKey: 'p95', unit: ' 秒',
    description: '每个时段约 95% 的模型调用在图示时长内完成。没有样本的时段显示为 0。',
  },
  {
    value: 'tokens', label: '词元用量', valueKey: 'sum', unit: ' 词元',
    description: '每个时段记录的输入与输出词元总量。',
  },
]

const INFO = {
  agent: '从提交请求到本轮结束，包含模型调用和工具执行。约 95% 的对话在此时长内结束。',
  llm: '约 95% 的单次模型调用在此时长内完成。只统计模型请求本身的耗时。',
  tool: '约 95% 的单次工具执行在此时长内完成。只统计工具执行本身的耗时。',
  ttft: '从发起模型请求到收到第一段流式内容的时间。约 95% 的已采集流式调用在此时长内开始返回内容。',
  tokens: '词元是模型拆分文本后用于计量的单位。总用量为输入与输出之和。',
  cost: '费用按模型单价估算，合计只计入有单价的调用。',
  failureRate: '工具调用中执行失败的占比。',
  zeroTool: '没有调用工具就直接返回回复的对话占比。',
  avgRounds: '处理一次对话平均要调用模型多少次。',
  usageMissing: '网关未返回词元用量的调用次数。这些调用的用量和费用无法计入。',
  attribution: '在两次模型调用之间完成的工具，平分后一次模型调用的费用。',
  eval: '汇总任务通过情况、首个可见结果与整轮耗时，以及已采集的模型费用。',
}

const PRICING_MISSING_HINT = '部分模型单价未配置，成本合计不完整'

function windowLabel(value: MetricWindow | undefined): string | undefined {
  return WINDOWS.find((item) => item.value === value)?.label
}

function initialWindow(): MetricWindow {
  if (typeof window === 'undefined') return 'all'
  const raw = new URLSearchParams(window.location.search).get('window') || ''
  return WINDOWS.some((item) => item.value === raw) ? (raw as MetricWindow) : 'all'
}

const windowValue = ref<MetricWindow>(initialWindow())
const trendMetric = ref<TrendMetric>('requests')
const autoRefresh = ref(false)

const loading = ref(true)
const resetting = ref(false)
const resetError = ref('')
const dashboardSince = ref<string | null>(null)
let loadRequest = 0
let trendRequest = 0
const overview = ref<OverviewPayload | null>(null)
const ttft = ref<TtftPayload | null>(null)
const trend = ref<TimeseriesPayload | null>(null)
const conversations = ref<ConversationsPayload | null>(null)
const tokenFallback = ref<TokenUsage | null>(null)

const errors = ref({
  overview: false,
  ttft: false,
  trend: false,
  conversations: false,
  attribution: false,
})

const attribution = ref<AttributionPayload | null>(null)
const alerts = ref<AlertsPayload | null>(null)
const evalReport = ref<EvalPayload | null>(null)
const evalHistory = ref<EvalHistoryPayload | null>(null)
const evalSelection = ref<string>()
const evalError = ref('')
let evalRequest = 0

const drawerOpen = ref(false)
const drawerTraceId = ref('')
const drawerReportFile = ref<string>()
const trace = ref<TracePayload | null>(null)
const traceTree = ref<TraceTreePayload | null>(null)
const traceMessages = ref<EvalMessage[] | null>(null)
const traceLoading = ref(false)
const traceError = ref(false)
let traceRequest = 0

let timer: number | undefined

const quantiles = computed(() => overview.value?.quantiles || null)
const quality = computed(() => overview.value?.quality || null)
const failedTools = computed(() => quality.value?.top_failed_tools ?? [])
const tokens = computed(() => overview.value?.tokens || tokenFallback.value)
const kpi = computed(() => overview.value?.kpi || null)

const trendTab = computed(
  () => TREND_TABS.find((tab) => tab.value === trendMetric.value) || TREND_TABS[0],
)

const scopeText = computed(() => {
  if (dashboardSince.value) return `统计起点 ${dashboardSince.value}`
  return windowValue.value === 'all'
    ? '统计全部已留存记录'
    : '按记录时间统计所选时段'
})

const costText = computed(() => {
  if (!tokens.value) return '--'
  const symbol = tokens.value.currency === 'CNY' ? '¥' : (tokens.value.currency || '--')
  return `${symbol} ${fmtCost(tokens.value.totals?.total_cost)}`
})

const costSemanticsText = computed(() => {
  if (!tokens.value) return ''
  return tokens.value.cost_semantics === 'exact_by_call'
    ? '按调用时段计价'
    : '累计口径按当前时段估算'
})

const peakOffPeakText = computed(() => {
  const peak = tokens.value?.peak_tokens
  const offPeak = tokens.value?.off_peak_tokens
  if (!peak && !offPeak) return ''
  return `高峰 ${fmtInt(peak?.input)} 词元 · 空闲 ${fmtInt(offPeak?.input)} 词元`
})

const calendarDegraded = computed(() => Boolean(tokens.value?.calendar_degraded))

const tokenColumns = computed<DataColumn[]>(() => {
  const symbol = tokens.value?.currency === 'CNY'
    ? '¥'
    : (tokens.value?.currency || '--')
  return [
    { key: 'model', label: '模型', width: '30%' },
    { key: 'input_tokens', label: '输入', align: 'right',
      formatter: (row) => fmtInt(row.input_tokens) },
    { key: 'cached_tokens', label: '其中缓存命中', align: 'right',
      formatter: (row) => fmtInt(row.cached_tokens) },
    { key: 'output_tokens', label: '输出', align: 'right',
      formatter: (row) => fmtInt(row.output_tokens) },
    { key: 'total_cost', label: '成本', align: 'right',
      formatter: (row) => row.status === 'pricing_missing'
        ? '--'
        : `${symbol} ${fmtCost(row.total_cost)}` },
    { key: 'status', label: '状态',
      formatter: (row) => row.status === 'pricing_missing' ? '单价未配置' : '正常' },
  ]
})

const conversationColumns: DataColumn[] = [
  { key: 'ts_iso', label: '时间', width: '24%' },
  { key: 'duration_ms', label: '耗时', align: 'right',
    formatter: (row) => `${fmtInt(row.duration_ms)} 毫秒` },
  { key: 'llm_calls', label: '模型调用', align: 'right',
    formatter: (row) => fmtInt(row.llm_calls) },
  { key: 'tool_calls', label: '工具调用', align: 'right',
    formatter: (row) => fmtInt(row.tool_calls) },
  { key: 'outcome', label: '结束原因',
    formatter: (row) => row.outcome ? conversationOutcomeText(row.outcome) ?? `未登记（${row.outcome}）` : '--' },
  { key: 'trace_id', label: '轨迹编号',
    formatter: (row) => (row.trace_id || '--').slice(0, 8) },
]

// 成本归因三张表：数据条数随窗口增长（按轮次可达数十行），统一走分页
const attrToolColumns: DataColumn[] = [
  { key: 'tool_name', label: '工具', width: '42%' },
  { key: 'downstream_calls', label: '后续模型调用', align: 'right',
    formatter: (row) => fmtInt(row.downstream_calls) },
  { key: 'downstream_cost', label: '成本', align: 'right',
    formatter: (row) => (row.attributed ? fmtCost(row.downstream_cost) : '未归属') },
]

const attrTraceColumns: DataColumn[] = [
  { key: 'trace_id', label: '轨迹编号', width: '34%',
    formatter: (row) => (row.trace_id || '--').slice(0, 8) },
  { key: 'llm_calls', label: '模型调用', align: 'right',
    formatter: (row) => fmtInt(row.llm_calls) },
  { key: 'tool_calls', label: '工具调用', align: 'right',
    formatter: (row) => fmtInt(row.tool_calls) },
  { key: 'cost', label: '成本', align: 'right',
    formatter: (row) => fmtCost(row.cost) },
]

const attrRoundColumns: DataColumn[] = [
  { key: 'round', label: '轮次', width: '22%',
    formatter: (row) => `第 ${row.round} 轮` },
  { key: 'input_tokens', label: '输入', align: 'right',
    formatter: (row) => fmtInt(row.input_tokens) },
  { key: 'output_tokens', label: '输出', align: 'right',
    formatter: (row) => fmtInt(row.output_tokens) },
  { key: 'cost', label: '成本', align: 'right',
    formatter: (row) => fmtCost(row.cost) },
]

const hasPricingMissing = computed(
  () => (tokens.value?.totals?.pricing_missing_models?.length ?? 0) > 0,
)

function markUrl(value: MetricWindow) {
  if (typeof window === 'undefined') return
  const url = new URL(window.location.href)
  url.searchParams.set('window', value)
  window.history.replaceState(null, '', url.toString())
}

async function loadAll() {
  if (resetting.value) return
  const requestId = ++loadRequest
  loading.value = true
  const [ov, tt, cv, at, al] = await Promise.allSettled([
    getOverview(windowValue.value),
    getTtft(windowValue.value),
    getConversations(windowValue.value, 20),
    getAttribution(windowValue.value),
    getAlerts(windowValue.value === 'all' ? '24h' : windowValue.value),
    loadEval(),
  ])
  if (requestId !== loadRequest) return

  if (ov.status === 'fulfilled') {
    overview.value = ov.value ?? null
    if (ov.value) dashboardSince.value = ov.value.dashboard_since ?? null
    errors.value.overview = false
    tokenFallback.value = null
  } else {
    errors.value.overview = true
    // overview 失败时至少让 Token 卡独立尝试一次
    const fallback = await getTokenUsage(windowValue.value).catch(() => null)
    if (requestId !== loadRequest) return
    tokenFallback.value = fallback
  }

  if (tt.status === 'fulfilled') {
    ttft.value = tt.value ?? null
    errors.value.ttft = false
  } else {
    errors.value.ttft = true
  }

  if (cv.status === 'fulfilled') {
    conversations.value = cv.value ?? null
    errors.value.conversations = false
  } else {
    errors.value.conversations = true
  }

  if (at.status === 'fulfilled') {
    attribution.value = at.value ?? null
    errors.value.attribution = false
  } else {
    attribution.value = null
    errors.value.attribution = true
  }

  alerts.value = al.status === 'fulfilled' ? (al.value ?? null) : null

  await loadTrend()
  if (requestId === loadRequest) loading.value = false
}

async function clearDashboard() {
  if (resetting.value || !window.confirm(
    '清除后，所有时间窗口将从新的起点统计，旧评测将从看板隐藏。普通聊天、正式基线和归档轨迹仍会保留。确定清除吗？',
  )) return
  resetting.value = true
  resetError.value = ''
  try {
    const result = await resetMetricsDashboard()
    dashboardSince.value = result.dashboard_since
    ++loadRequest
    ++trendRequest
    ++evalRequest
    ++traceRequest
    overview.value = ttft.value = trend.value = conversations.value = tokenFallback.value = null
    attribution.value = alerts.value = evalReport.value = evalHistory.value = null
    evalSelection.value = undefined
    evalError.value = ''
    drawerOpen.value = false
  } catch {
    resetError.value = '未能确认清除结果，请刷新核对统计起点。'
    return
  } finally {
    resetting.value = false
  }
  await loadAll()
}

async function loadEval(offset = evalHistory.value?.offset ?? 0) {
  const requestId = ++evalRequest
  const [report, history] = await Promise.allSettled([
    getEval(evalSelection.value),
    getEvalHistory(offset),
  ])
  if (requestId !== evalRequest) return
  if (report.status === 'fulfilled') evalReport.value = report.value
  if (history.status === 'fulfilled') evalHistory.value = history.value
  evalError.value = report.status === 'rejected' ? '评测报告读取失败'
    : history.status === 'rejected' ? '评测历史读取失败' : ''
}

function selectEval(event: Event) {
  evalSelection.value = (event.target as HTMLSelectElement).value || undefined
  void loadEval()
}

async function loadTrend() {
  const requestId = ++trendRequest
  try {
    const result = await getTimeseries(trendMetric.value, windowValue.value)
    if (requestId !== trendRequest) return
    trend.value = result ?? null
    errors.value.trend = false
  } catch {
    if (requestId !== trendRequest) return
    trend.value = null
    errors.value.trend = true
  }
}

function setWindow(value: MetricWindow) {
  if (windowValue.value === value) return
  windowValue.value = value
  markUrl(value)
  loadAll()
}

function setTrend(metric: TrendMetric) {
  trendMetric.value = metric
  loadTrend()
}

function isNewFailure(item: { assertion: string; case_id: string }): boolean {
  return (evalReport.value?.new_failures || []).some(
    ([assertion, caseId]) => assertion === item.assertion && caseId === item.case_id,
  )
}

function evalElapsed(ms: number | null | undefined): string {
  return ms == null ? '未采集' : `${fmtSeconds(ms / 1000)} 秒`
}

const EVAL_ASSERTION_LABELS: Record<string, string> = {
  tool_choice: '工具调用正确性',
  role_boundary: '角色权限边界',
  structured: '结构化输出合法性',
  truncation_notice: '输出截断说明',
  no_fabricated_numbers: '数字来源校验',
  tool_desc_complete: '工具描述完整性',
}

const EVAL_TRIAL_STATUS = { passed: '通过', failed: '任务失败', execution_error: '执行异常', not_run: '未执行' }
const EVAL_USAGE_STATUS = { measured: '已计价', missing: '未采集', partial: '用量不全',
  unpriced: '未完整计价', no_model: '未调用模型' }
const EVAL_EVIDENCE_STATUS = { verified: '证据已核验', missing: '证据缺失', incomplete: '证据不完整', unavailable: '证据查询失败' }

function startTrace(traceId: string, reportFile?: string): number {
  drawerOpen.value = true
  drawerTraceId.value = traceId
  drawerReportFile.value = reportFile
  traceLoading.value = true
  traceError.value = false
  trace.value = null
  traceTree.value = null
  traceMessages.value = null
  return ++traceRequest
}

async function openTrace(traceId: string) {
  if (!traceId) return
  const requestId = startTrace(traceId)
  try {
    const result = await getTraceReview(traceId)
    if (requestId !== traceRequest) return
    trace.value = result.trace
    traceTree.value = result.tree
  } catch {
    if (requestId === traceRequest) traceError.value = true
  } finally {
    if (requestId === traceRequest) traceLoading.value = false
  }
}

function openExecution(traceId: string) {
  startTrace(traceId)
  traceLoading.value = false
}

async function openEvalTrace(traceId: string, reportFile = evalReport.value?.report_file) {
  if (!reportFile) return
  const requestId = startTrace(traceId, reportFile)
  try {
    const result = await getEvalTrace(reportFile, traceId)
    if (requestId !== traceRequest) return
    trace.value = result.trace
    traceTree.value = result.tree
    traceMessages.value = result.messages
  } catch {
    if (requestId === traceRequest) traceError.value = true
  } finally {
    if (requestId === traceRequest) traceLoading.value = false
  }
}

function syncTimer() {
  if (timer) {
    window.clearInterval(timer)
    timer = undefined
  }
  if (autoRefresh.value) {
    timer = window.setInterval(loadAll, 30000)
  }
}

watch(autoRefresh, syncTimer)
onMounted(loadAll)
onBeforeUnmount(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<template>
  <div class="metrics-page">
    <div class="metrics-toolbar">
      <div class="window-switch" role="group" aria-label="时间窗口">
        <button
          v-for="item in WINDOWS"
          :key="item.value"
          type="button"
          class="window-btn"
          :class="{ active: windowValue === item.value }"
          :aria-pressed="windowValue === item.value"
          @click="setWindow(item.value)"
        >
          {{ item.label }}
        </button>
      </div>
      <button type="button" class="toolbar-btn" :disabled="resetting" @click="loadAll">刷新</button>
      <label class="auto-refresh">
        <input v-model="autoRefresh" type="checkbox" />
        自动刷新（30 秒）
      </label>
      <button type="button" class="toolbar-btn reset-btn" :disabled="resetting" @click="clearDashboard">
        {{ resetting ? '正在清除…' : '清除看板数据' }}
      </button>
      <span class="scope-text">{{ scopeText }}</span>
      <span v-if="loading" class="loading-text">加载中…</span>
    </div>
    <div v-if="resetError" class="reset-error" role="alert">{{ resetError }}</div>

    <!-- 相对变化告警 -->
    <div
      v-if="(alerts?.alerts?.length || 0) > 0"
      class="alert-bar"
      data-testid="alerts-bar"
    >
      <span
        v-for="item in alerts?.alerts"
        :key="item.metric"
        class="alert-item"
        :class="`alert-${item.level}`"
      >
        {{ item.message }}
      </span>
    </div>

    <!-- KPI -->
    <div class="kpi-row">
      <div class="kpi-cell">
        <span class="kpi-label">对话数</span>
        <span class="kpi-value">{{ fmtInt(kpi?.conversations) }}</span>
      </div>
      <div class="kpi-cell">
        <span class="kpi-label">模型调用次数</span>
        <span class="kpi-value">{{ fmtInt(kpi?.llm_calls) }}</span>
      </div>
      <div class="kpi-cell">
        <span class="kpi-label">工具调用次数</span>
        <span class="kpi-value">{{ fmtInt(kpi?.tool_calls) }}</span>
      </div>
      <div class="kpi-cell">
        <span class="kpi-label">工具失败率</span>
        <span class="kpi-value">{{ fmtRate(kpi?.tool_failure_rate) }}</span>
      </div>
    </div>

    <!-- 延迟 -->
    <div>
      <h2 class="section-title">延迟分布</h2>
      <p class="section-description">
        耗时以秒计。P50 是中位数，约一半样本在此时间内完成或开始输出。P90、P95、P99 分别对应约 90%、95%、99% 的样本。
      </p>
    </div>
    <div class="card-grid">
      <LatencyCard
        metric="agent"
        title="对话总耗时（P95）"
        :description="INFO.agent"
        :data="quantiles?.agent || null"
        :error="errors.overview"
        :loading="loading"
      />
      <LatencyCard
        metric="llm"
        title="模型调用耗时（P95）"
        :description="INFO.llm"
        :data="quantiles?.llm || null"
        :error="errors.overview"
        :loading="loading"
      />
      <LatencyCard
        metric="tool"
        title="工具执行耗时（P95）"
        :description="INFO.tool"
        :data="quantiles?.tool || null"
        :error="errors.overview"
        :loading="loading"
      />
      <StatCard
        title="首段输出等待（P95）"
        :value="p95Text(ttft)"
        unit="秒"
        :description="INFO.ttft"
        :error="errors.ttft"
        :loading="loading"
        metric-key="ttft"
      >
        <div class="quantile-grid">
          <div class="quantile-cell">
            <span class="quantile-label">P50</span>
            <span class="quantile-value">{{ fmtSeconds(ttft?.p50) }}</span>
          </div>
          <div class="quantile-cell">
            <span class="quantile-label">P90</span>
            <span class="quantile-value">{{ fmtSeconds(ttft?.p90) }}</span>
          </div>
          <div class="quantile-cell">
            <span class="quantile-label">P95</span>
            <span class="quantile-value">{{ fmtSeconds(ttft?.p95) }}</span>
          </div>
          <div class="quantile-cell">
            <span class="quantile-label">样本数</span>
            <span class="quantile-value">{{ fmtInt(ttft?.samples) }}</span>
          </div>
        </div>
        <div v-if="ttft?.low_sample" class="alert alert-warn">{{ lowSampleText(ttft) }}</div>
        <div v-if="ttft?.note" class="note">{{ ttft?.note }}</div>
      </StatCard>
    </div>

    <!-- 趋势 -->
    <h2 class="section-title">趋势</h2>
    <StatCard
      title="按时间变化"
      :subtitle="windowLabel(trend?.window)"
      :description="trendTab.description"
      :error="errors.trend"
      :loading="loading"
      metric-key="trend"
    >
      <div class="trend-tabs" role="group" aria-label="趋势指标">
        <button
          v-for="tab in TREND_TABS"
          :key="tab.value"
          type="button"
          class="trend-tab"
          :class="{ active: trendMetric === tab.value }"
          :aria-pressed="trendMetric === tab.value"
          @click="setTrend(tab.value)"
        >
          {{ tab.label }}
        </button>
      </div>
      <TrendChart
        :points="trend?.points || []"
        :value-key="trendTab.valueKey"
        :unit="trendTab.unit"
        :label="trendTab.label"
      />
    </StatCard>

    <!-- 词元与成本 -->
    <h2 class="section-title">词元与成本</h2>
    <StatCard
      title="词元用量与估算成本"
      :subtitle="tokens?.window_semantics === 'cumulative_since_start' ? '本次启动以来' : windowLabel(tokens?.window)"
      :value="fmtInt(tokens?.totals?.total_tokens)"
      unit="词元"
      :description="INFO.tokens"
      :info="INFO.cost"
      :error="errors.overview && !tokens"
      :loading="loading"
      metric-key="tokens"
    >
      <div class="token-stats">
        <span>输入 {{ fmtInt(tokens?.totals?.input_tokens) }}</span>
        <span>输出 {{ fmtInt(tokens?.totals?.output_tokens) }}</span>
        <span>缓存命中 {{ fmtInt(tokens?.totals?.cached_tokens) }}</span>
        <span>推理 {{ fmtInt(tokens?.totals?.reasoning_tokens) }}</span>
      </div>
      <div class="cost-row">
        <span>估算成本 {{ costText }}</span>
        <span class="cost-basis">{{ costSemanticsText }}</span>
        <span v-if="hasPricingMissing" class="alert alert-warn">{{ PRICING_MISSING_HINT }}</span>
      </div>
      <div v-if="peakOffPeakText" class="cost-row cost-muted">{{ peakOffPeakText }}</div>
      <div v-if="calendarDegraded" class="alert alert-warn">
        交易日历不可用，暂按工作日划分高峰
      </div>
      <div v-if="tokens?.note" class="note">{{ tokens?.note }}</div>

      <DataTable
        v-if="(tokens?.models?.length || 0) > 0"
        data-testid="token-table"
        :columns="tokenColumns"
        :rows="tokens?.models || []"
        :page-size="5"
        max-height="220px"
        row-key="model"
        empty-text="暂无词元用量"
      />
    </StatCard>

    <!-- 成本归因 -->
    <h2 class="section-title">成本归因</h2>
    <StatCard
      title="模型总费用"
      :subtitle="windowLabel(attribution?.window)"
      :value="fmtCost(attribution?.total_cost)"
      :description="INFO.attribution"
      :error="errors.attribution"
      :loading="loading"
      metric-key="attribution"
    >
      <div class="cost-row">
        <span>未归因 {{ fmtCost(attribution?.unattributed_cost) }}</span>
        <span v-if="attribution?.resend_cost" class="cost-basis">
          重发估算 {{ fmtCost(attribution.resend_cost.cost) }}（{{ fmtInt(attribution.resend_cost.tokens) }} 词元，未计入总费用）
        </span>
      </div>
      <div v-if="attribution?.note" class="note">{{ attribution.note }}</div>

      <div class="attr-grid">
        <div class="attr-block">
          <div class="attr-title">按工具（后续模型费用）</div>
          <DataTable
            data-testid="attr-tool-table"
            :columns="attrToolColumns"
            :rows="attribution?.by_tool || []"
            :page-size="6"
            max-height="232px"
            row-key="tool_name"
            empty-text="暂无工具调用"
          >
            <template #cell-tool_name="{ row }">
              <ToolIdentity :name="row.tool_name" />
            </template>
          </DataTable>
        </div>

        <div class="attr-block">
          <div class="attr-title">按对话</div>
          <DataTable
            data-testid="attr-trace-table"
            :columns="attrTraceColumns"
            :rows="attribution?.by_trace || []"
            :page-size="6"
            max-height="232px"
            row-key="trace_id"
            empty-text="暂无对话数据"
          />
        </div>
      </div>

      <div class="attr-block">
        <div class="attr-title">按轮次</div>
        <DataTable
          data-testid="attr-round-table"
          :columns="attrRoundColumns"
          :rows="attribution?.by_round || []"
          :page-size="6"
          max-height="232px"
          row-key="round"
          empty-text="暂无轮次数据"
        />
      </div>
    </StatCard>

    <h2 class="section-title">对话质量</h2>
    <StatCard
      title="调用与回复"
      :subtitle="windowLabel(quality?.window)"
      :error="errors.overview"
      :loading="loading"
      metric-key="quality"
    >
      <div class="quality-grid">
        <div class="quality-cell">
          <span class="quality-label">工具失败率</span>
          <span class="quality-value">{{ fmtRate(quality?.tool_failure_rate) }}</span>
          <span class="quality-hint">{{ INFO.failureRate }}</span>
        </div>
        <div class="quality-cell">
          <span class="quality-label">直接回答占比</span>
          <span class="quality-value">{{ fmtRate(quality?.zero_tool_rate) }}</span>
          <span class="quality-hint">{{ INFO.zeroTool }}</span>
        </div>
        <div class="quality-cell">
          <span class="quality-label">平均模型调用次数</span>
          <span class="quality-value">{{ fmtDecimal(quality?.avg_llm_calls) }}</span>
          <span class="quality-hint">{{ INFO.avgRounds }}</span>
        </div>
        <div class="quality-cell">
          <span class="quality-label">用量未上报的调用</span>
          <span class="quality-value">{{ fmtInt(quality?.usage_missing) }}</span>
          <span class="quality-hint">{{ INFO.usageMissing }}</span>
        </div>
      </div>
      <div v-if="failedTools.length" class="failed-tools">
        <p class="failed-title">失败最多的工具</p>
        <ul class="failed-list" role="list" aria-label="失败最多的工具">
          <li v-for="item in failedTools" :key="item.tool_name" class="failed-item">
            <ToolIdentity :name="item.tool_name" />
            <span class="failed-count">失败 {{ fmtInt(item.failures) }} 次</span>
          </li>
        </ul>
      </div>
    </StatCard>

    <!-- 行为评测 -->
    <h2 class="section-title">行为评测</h2>
    <StatCard
      title="行为评测"
      :value="evalReport?.available ? fmtRate(evalReport.observations?.function.trial_pass_rate ?? evalReport.pass_rate) : '--'"
      :description="INFO.eval"
      :loading="loading"
      metric-key="eval"
    >
      <div v-if="evalHistory?.reports?.length" class="eval-history">
        <label for="eval-history">评测历史</label>
        <select id="eval-history" :value="evalSelection ?? ''" @change="selectEval">
          <option value="">最新评测</option>
          <option v-for="item in evalHistory.reports" :key="item.report_file" :value="item.report_file">
            {{ item.label || (item.mode === 'live' ? '真实评测' : '模拟评测') }} · {{ item.started_at || item.report_file }}
          </option>
        </select>
        <button type="button" class="eval-trace-btn" :disabled="!evalHistory.offset"
          @click="loadEval(Math.max(0, evalHistory.offset - evalHistory.limit))">较新一页</button>
        <button type="button" class="eval-trace-btn" :disabled="!evalHistory.has_more"
          @click="loadEval(evalHistory.offset + evalHistory.limit)">更早一页</button>
      </div>
      <div v-if="evalError" class="eval-hint" role="status">{{ evalError }}</div>
      <div v-if="!evalReport?.available" class="eval-empty">
        {{ evalReport?.note || '尚未运行评测' }}
      </div>
      <template v-else>
        <div class="eval-head">
          <span class="eval-mode" :class="`eval-mode-${evalReport.mode}`">
            {{ evalReport.mode === 'live' ? '真实模型调用' : '模拟评测（规则校验）' }}
          </span>
          <span v-if="evalReport.mode === 'mock'" class="eval-hint">
            使用预设数据验证评测规则。
          </span>
          <span class="eval-time">{{ evalReport.started_at }}</span>
        </div>

        <div v-if="evalReport.note" class="eval-hint">{{ evalReport.note }}</div>
        <div v-if="evalReport.observation_limits?.function" class="eval-hint">
          功能不可比：{{ evalReport.observation_limits.function }}
        </div>
        <div v-if="evalReport.observation_limits?.performance" class="eval-hint">
          性能不可比：{{ evalReport.observation_limits.performance }}
        </div>
        <div v-if="evalReport.observation_limits?.cost" class="eval-hint">
          费用不可比：{{ evalReport.observation_limits.cost }}
        </div>

        <template v-if="evalReport.observations">
          <p class="eval-hint">
            {{ evalReport.label || '真实逐项评测' }} · {{ evalReport.dataset_id || '未声明数据快照' }}
            · 执行异常 {{ evalReport.observations.function.execution_errors }} 次
            <template v-if="evalReport.observations.function.not_run"> · 未执行 {{ evalReport.observations.function.not_run }} 次</template>
            <template v-if="evalReport.thresholds_met !== undefined"> · 自动门禁{{ evalReport.thresholds_met ? '通过' : '未通过' }}</template>
            <template v-if="evalReport.manual_review_required"> · 需人工复核</template>
          </p>
          <div class="eval-metrics">
            <div class="eval-cell">
              <span class="eval-label">整题通过 / 子任务通过</span>
              <span class="eval-value">
                {{ evalReport.observations.function.passed }}/{{ evalReport.observations.function.trial_count }}
                / {{ fmtRate(evalReport.observations.function.task_pass_rate) }}
              </span>
              <span class="eval-label">全试次通过 {{ fmtRate(evalReport.observations.function.all_trials_pass_rate) }}</span>
            </div>
            <div class="eval-cell">
              <span class="eval-label">首个可见结果等待（中位数）</span>
              <span class="eval-value">{{ evalElapsed(evalReport.observations.performance.first_visible_ms.p50) }}</span>
            </div>
            <div class="eval-cell">
              <span class="eval-label">整轮耗时（中位数）</span>
              <span class="eval-value">{{ evalElapsed(evalReport.observations.performance.duration_ms.p50) }}</span>
              <span class="eval-label">{{ evalReport.observations.performance.duration_ms.p95 == null
                ? 'P95 样本不足'
                : `约 95% 的试次在 ${evalElapsed(evalReport.observations.performance.duration_ms.p95)}内结束` }}</span>
            </div>
            <div class="eval-cell">
              <span class="eval-label">每个通过试次的模型费用</span>
              <span class="eval-value">{{ evalReport.observations.cost.per_passed == null
                ? (evalReport.observations.cost.total == null ? '费用未完整采集' : '无通过任务')
                : (evalReport.observations.cost.currency
                  ? `${fmtCost(evalReport.observations.cost.per_passed)} ${evalReport.observations.cost.currency}`
                  : '未调用模型') }}</span>
              <span class="eval-label">已完整计价 {{ evalReport.observations.cost.priced_trials }}/{{ evalReport.observations.function.trial_count }}</span>
              <span v-if="evalReport.observations.cost.no_model_trials" class="eval-label">
                未调用模型 {{ evalReport.observations.cost.no_model_trials }} 次
              </span>
            </div>
          </div>
          <div v-if="evalReport.trials?.length" class="eval-trials">
            <table class="attr-table eval-table" data-testid="eval-trials">
              <thead><tr><th>用例 / 试次</th><th>功能结论</th><th>首个结果</th><th>整轮</th><th>模型调用</th><th>模型费用</th><th>轨迹</th></tr></thead>
              <tbody>
                <tr v-for="row in evalReport.trials" :key="`${row.case_id}-${row.trial}`">
                  <td>{{ row.case_id }} / {{ row.trial }}</td>
                  <td :title="row.reason">{{ EVAL_TRIAL_STATUS[row.status] }}</td>
                  <td>{{ evalElapsed(row.first_visible_ms) }}</td>
                  <td>{{ evalElapsed(row.duration_ms) }}</td>
                  <td>{{ row.usage.llm_calls ?? '未采集' }}</td>
                  <td>{{ row.usage.cost == null || row.usage.status === 'no_model'
                    ? EVAL_USAGE_STATUS[row.usage.status] : `${fmtCost(row.usage.cost)} ${row.usage.currency}` }}</td>
                  <td><template v-if="row.execution_evidence">
                    <button v-if="row.trace_id && row.execution_evidence.root_recorded"
                      class="eval-trace-btn" type="button" @click="openExecution(row.trace_id)">查看执行证据</button>
                    <span v-if="row.execution_evidence.status !== 'verified'" :title="row.execution_evidence.reason">
                      {{ EVAL_EVIDENCE_STATUS[row.execution_evidence.status] }}
                    </span>
                  </template>
                    <span v-else-if="row.archive_status === 'missing'">归档缺失</span>
                    <span v-else-if="row.archive_status === 'incomplete'">归档不完整</span>
                    <button v-else-if="row.trace_id" class="eval-trace-btn" type="button" @click="openEvalTrace(row.trace_id)">查看轨迹</button>
                    <span v-else>未采集</span></td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
        <template v-else>
        <div class="eval-metrics">
          <div class="eval-cell">
            <span class="eval-label">工具选择准确率</span>
            <span class="eval-value">{{ fmtRate(evalReport.metrics?.tool_selection_accuracy) }}</span>
          </div>
          <div class="eval-cell">
            <span class="eval-label">数字字面未溯源率</span>
            <span class="eval-value">{{ fmtRate(evalReport.metrics?.hallucination_rate) }}</span>
          </div>
          <div class="eval-cell">
            <span class="eval-label">记忆命中率</span>
            <span class="eval-value">
              {{ evalReport.metrics?.memory_hit_rate == null ? '待接入' : fmtRate(evalReport.metrics.memory_hit_rate) }}
            </span>
          </div>
          <div class="eval-cell">
            <span class="eval-label">阈值达标</span>
            <span class="eval-value">{{ evalReport.thresholds_met ? '是' : '否' }}</span>
          </div>
        </div>

        <table class="attr-table eval-table">
          <thead><tr><th>断言</th><th>通过率</th></tr></thead>
          <tbody>
            <tr v-for="(value, name) in evalReport.by_assertion" :key="name">
              <td class="attr-name" :title="name">{{ EVAL_ASSERTION_LABELS[name] ?? name }}</td>
              <td>{{ value == null ? '未测' : fmtRate(value) }}</td>
            </tr>
          </tbody>
        </table>
        </template>

        <div class="eval-block">
          <div class="attr-title">失败明细</div>
          <div v-if="(evalReport.failures?.length || 0) === 0" class="attr-empty">无失败</div>
          <table v-else class="attr-table">
            <thead><tr><th>用例</th><th>断言</th><th>详情</th></tr></thead>
            <tbody>
              <tr
                v-for="item in evalReport.failures"
                :key="`${item.assertion}-${item.case_id}`"
                :class="{ 'eval-new': isNewFailure(item) }"
              >
                <td class="attr-name">{{ item.case_id }}</td>
                <td :title="item.assertion">{{ EVAL_ASSERTION_LABELS[item.assertion] ?? item.assertion }}</td>
                <td class="eval-detail">{{ item.detail }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="(evalReport.new_failures?.length || 0) > 0" class="alert alert-warn">
            比基线新增失败 {{ evalReport.new_failures?.length }} 条
          </div>
        </div>
      </template>
    </StatCard>

    <!-- 最近对话 -->
    <h2 class="section-title">最近对话</h2>
    <StatCard
      title="最近对话"
      subtitle="点击一行查看追踪详情"
      :error="errors.conversations"
      :loading="loading"
    >
      <DataTable
        data-testid="conversations-table"
        :columns="conversationColumns"
        :rows="conversations?.conversations || []"
        :page-size="10"
        max-height="320px"
        :row-key="(row) => row.trace_id || row.ts"
        empty-text="当前窗口暂无对话"
        clickable
        @row-click="openTrace(String($event.trace_id || ''))"
      />
    </StatCard>

    <ExecutionIndex @select="openExecution" />

    <TraceDrawer
      :open="drawerOpen"
      :trace="trace"
      :tree="traceTree"
      :trace-id="drawerTraceId"
      :messages="traceMessages"
      :loading="traceLoading"
      :error="traceError"
      follow-links
      @close="drawerOpen = false"
      @related="openTrace"
      @retry="drawerReportFile ? openEvalTrace(drawerTraceId, drawerReportFile) : openTrace(drawerTraceId)"
    />
  </div>
</template>

<style scoped>
.metrics-page {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  color: var(--color-text);
}

.metrics-toolbar {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.window-switch {
  display: inline-flex;
  padding: 2px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
}

.window-btn {
  padding: 5px 10px;
  border: 0;
  border-radius: var(--radius-sm);
  background: none;
  color: var(--color-text-secondary);
  font-family: inherit;
  font-size: var(--text-base);
  cursor: pointer;
}

.window-btn.active {
  background: var(--color-primary);
  color: #fff;
}

.toolbar-btn {
  padding: 6px 12px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: inherit;
  font-family: inherit;
  font-size: var(--text-base);
  cursor: pointer;
}

.toolbar-btn:hover {
  background: var(--color-surface-hover);
}

.toolbar-btn:disabled {
  opacity: 0.6;
  cursor: default;
}

.reset-btn,
.reset-error {
  color: var(--color-danger);
}

.reset-error {
  font-size: var(--text-sm);
}

.auto-refresh {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--color-text-secondary);
  font-size: var(--text-base);
}

.scope-text,
.loading-text {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.kpi-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}

.kpi-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--space-3) var(--space-4);
  background: var(--color-surface);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
}

.kpi-label {
  color: var(--color-text-muted);
  font-size: var(--text-base);
}

.kpi-value {
  font-family: var(--font-mono);
  font-size: var(--text-2xl);
  font-weight: 600;
}

.section-title {
  margin: var(--space-2) 0 0;
  font-size: var(--text-lg);
  font-weight: 600;
}

.section-description {
  margin: var(--space-1) 0 0;
  color: var(--color-text-secondary);
  font-size: var(--text-base);
  line-height: 1.5;
}

.card-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-3);
  align-items: stretch;
}

/* 窄屏（含被右侧面板挤压）降为单列，避免卡片被压得过窄 */
@media (max-width: 900px) {
  .card-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

/* 同行卡片由 grid stretch 拉齐；不再写死 560px（内容少时会留下大片空白） */
.card-grid > * {
  min-height: 0;
}

.quantile-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-2);
}

.quantile-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 8px;
  background: var(--color-surface-hover);
  border-radius: var(--radius-sm);
}

.quantile-label {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.quantile-value {
  font-family: var(--font-mono);
  font-size: var(--text-base);
}

.trend-tabs {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 6px;
}

.trend-tab {
  padding: 4px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-full);
  background: var(--color-surface);
  color: var(--color-text-secondary);
  font-family: inherit;
  font-size: var(--text-base);
  cursor: pointer;
}

.trend-tab.active {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.token-stats,
.cost-row {
  display: flex;
  gap: var(--space-3);
  flex-wrap: wrap;
  color: var(--color-text-secondary);
  font-size: var(--text-base);
}

.cost-basis,
.cost-muted {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.quality-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: var(--space-3);
}

.quality-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-3);
  background: var(--color-surface-hover);
  border-radius: var(--radius-md);
}

.quality-label {
  color: var(--color-text-muted);
  font-size: var(--text-base);
}

.quality-value {
  font-family: var(--font-mono);
  font-size: var(--text-xl);
  font-weight: 600;
}

.quality-hint {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  line-height: 1.5;
}

.failed-tools {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  font-size: var(--text-base);
}

.failed-title {
  color: var(--color-text-muted);
}

.failed-list {
  list-style: none;
}

.failed-item {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-2) 0;
}

.failed-item + .failed-item {
  border-top: 1px solid var(--color-border);
}

.failed-count {
  flex-shrink: 0;
  white-space: nowrap;
  font-size: var(--text-sm);
  padding: 2px 8px;
  border-radius: var(--radius-full);
  background: rgba(243, 156, 18, 0.12);
  color: var(--color-warning);
}

.alert {
  padding: 6px 8px;
  border-left: 2px solid var(--color-warning);
  border-radius: var(--radius-sm);
  font-size: var(--text-sm);
}

.alert-warn {
  background: rgba(243, 156, 18, 0.08);
  color: var(--color-warning);
}

.note {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.eval-empty {
  padding: var(--space-3);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.eval-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: var(--space-2);
}

.eval-mode {
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  background: var(--color-surface-hover);
  font-size: var(--text-sm);
}

.eval-mode-mock {
  color: var(--color-warn, #d69e2e);
}

.eval-mode-live {
  color: #2f9e6e;
}

.eval-hint {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.eval-time {
  margin-left: auto;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.eval-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-2);
  margin-bottom: var(--space-3);
}

.eval-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2);
  border-radius: var(--radius-md);
  background: var(--color-surface-hover);
}

.eval-label {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.eval-value {
  font-family: var(--font-mono);
  font-size: var(--text-lg);
}

.eval-table {
  margin-bottom: var(--space-3);
}

.eval-trials {
  overflow-x: auto;
}

.eval-history {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin-bottom: var(--space-3);
  font-size: var(--text-sm);
}

.eval-history select {
  min-width: 0;
  max-width: 100%;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  background: var(--color-surface);
  font: inherit;
}

.eval-history button:disabled {
  cursor: default;
  opacity: 0.5;
  text-decoration: none;
}

.eval-trace-btn {
  color: inherit;
  text-decoration: underline;
  cursor: pointer;
}

.eval-block {
  margin-top: var(--space-2);
}

.eval-detail {
  overflow: hidden;
  max-width: 320px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.eval-new {
  background: rgba(214, 158, 46, 0.1);
}

.alert-bar {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: var(--space-2);
}

.alert-item {
  padding: 6px 10px;
  border-left: 3px solid;
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
}

.alert-warn {
  border-color: var(--color-warn, #d69e2e);
  background: rgba(214, 158, 46, 0.08);
  color: var(--color-warn, #d69e2e);
}

.alert-info {
  border-color: var(--color-text-muted);
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
}

.attr-grid {
  display: grid;
  /* 侧边 AI 面板展开时内容区会变窄，固定两列会把表头挤成一团；
     auto-fit + 最小列宽让窄容器自动降为单列 */
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: var(--space-3);
}

.attr-block {
  margin-top: var(--space-3);
  min-width: 0;
}

.attr-title {
  margin-bottom: 6px;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.attr-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-sm);
}

.attr-table th {
  padding: 4px 6px;
  border-bottom: 1px solid var(--color-border-light);
  color: var(--color-text-muted);
  font-weight: 500;
  text-align: left;
}

.attr-table td {
  padding: 4px 6px;
  border-bottom: 1px solid var(--color-border-light);
}

.attr-name {
  overflow: hidden;
  font-family: var(--font-mono);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.attr-empty {
  padding: var(--space-2);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}
</style>
