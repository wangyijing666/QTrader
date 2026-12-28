<script setup lang="ts">
/** 单次对话追踪抽屉：调用树、事件及可用的评测对话。 */
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import type { EvalMessage, SpanEvidence, TracePayload, TraceTreePayload, TraceTreeSpan } from '@/api/metrics'
import type { ToolCallInfo } from '@/types'
import { conversationOutcomeText, fmtInt } from '@/utils/metricFormat'
import { getToolPresentation } from '@/utils/toolPresentation'
import ExecutionEvidence from './ExecutionEvidence.vue'
import ToolIdentity from './ToolIdentity.vue'

const props = defineProps<{
  open: boolean
  trace: TracePayload | null
  tree?: TraceTreePayload | null
  messages?: EvalMessage[] | null
  loading?: boolean
  error?: boolean
  traceId?: string
  taskRunId?: number
  followLinks?: boolean
  embeddedId?: string
  toolTarget?: ToolCallInfo | null
}>()

const emit = defineEmits<{ close: []; related: [traceId: string]; retry: [] }>()

const tab = ref<'overview' | 'tree' | 'events' | 'messages'>('tree')
const collapsed = ref<Set<string>>(new Set())
const selected = ref<string | null>(null)
const inspecting = ref(false)
const closeButton = ref<HTMLButtonElement>()
const panel = ref<HTMLElement>()
const detailElement = ref<HTMLElement>()
const spanList = ref<HTMLElement>()
const container = ref<HTMLDialogElement | HTMLDivElement>()
const legacy = ref(false)
const headingId = useId()
const evidenceId = computed(() => {
  const id = props.traceId || props.trace?.trace_id
  return id && /^[0-9a-f]{32}$/.test(id) ? id : undefined
})
const hasEvidenceIdentity = computed(() => !!evidenceId.value || props.taskRunId != null)
const title = computed(() => {
  if (props.taskRunId != null) return '任务执行详情'
  if (props.embeddedId) return '执行回溯'
  if (props.messages != null) return '评测归档追踪'
  return hasEvidenceIdentity.value && !legacy.value ? '执行追踪' : '对话追踪'
})
watch(() => [evidenceId.value, props.taskRunId, props.open], () => { legacy.value = false })

const summary = computed(() => props.trace?.summary || null)
const events = computed(() => [...(props.trace?.events || [])].sort((a, b) => a.ts - b.ts))
const firstTs = computed(() => (events.value.length ? Number(events.value[0].ts) : 0))
const maxDuration = computed(() => {
  const values = events.value
    .map((e) => Number(e.duration_ms || 0))
    .filter((v) => v > 0)
  return values.length ? Math.max(...values) : 0
})

interface FlatSpan {
  span: TraceTreeSpan
  depth: number
}

const allSpans = computed<FlatSpan[]>(() => {
  const root = props.tree?.root
  if (!root) return []
  const out: FlatSpan[] = []
  const walk = (span: TraceTreeSpan, depth: number) => {
    out.push({ span, depth })
    for (const child of span.children || []) walk(child, depth + 1)
  }
  walk(root, 0)
  return out
})

const flatSpans = computed(() => {
  const hidden = new Set<string>()
  return allSpans.value.filter(({ span }) => {
    if (span.parent_id && (collapsed.value.has(span.parent_id) || hidden.has(span.parent_id))) {
      hidden.add(span.span_id)
      return false
    }
    return true
  })
})

const selectedSpan = computed(() => allSpans.value.find(({ span }) => span.span_id === selected.value)?.span)
const parentSpan = computed(() => allSpans.value.find(({ span }) => span.span_id === selectedSpan.value?.parent_id)?.span)
const taskResults = computed(() => props.tree?.root?.events?.find(event => event.type === 'routing.outcomes')?.tasks ?? [])
const failedTask = computed(() => taskResults.value.find(task => task.status === 'failed'))

const failedSpan = computed(() => allSpans.value.find(({ span }) =>
  span.status === 'error' && ['tool', 'model', 'routing'].includes(span.kind)
  && span.events?.some(event => event.failure_reason || event.error_kind),
)?.span ?? allSpans.value.find(({ span }) =>
  span.status === 'error' && ['tool', 'model', 'routing'].includes(span.kind),
)?.span)
const failedRoute = computed(() => failedSpan.value?.kind === 'routing'
  ? failedSpan.value.events?.find(event => event.error_kind) : undefined)

const reviewTasks = computed(() => {
  const toolsByTask = new Map<number, Set<TraceTreeSpan>>()
  for (const { span } of allSpans.value) {
    if (span.kind !== 'tool') continue
    for (const event of span.events ?? []) {
      // 子流程可以使用自己的任务编号，只有宿主工具与路由结果共用编号。
      if (event.source !== 'chat_subtasks' || event.task_id == null) continue
      const matches = toolsByTask.get(event.task_id) ?? new Set<TraceTreeSpan>()
      matches.add(span)
      toolsByTask.set(event.task_id, matches)
    }
  }
  return taskResults.value.map(task => {
    const matches = toolsByTask.get(task.task_id)
    const [tool] = matches?.size === 1 ? matches : []
    const terminal = tool?.events?.find(event => event.output || event.failure_reason || event.error_kind)
    const reason = terminal?.failure_reason || (task.reason_code ? conditionReasons[task.reason_code] || task.reason_code : terminal?.error_kind)
    return { ...task, reason, planStatus: terminal?.output?.plan_status, span: tool ?? props.tree?.root }
  })
})

const slowSpans = computed(() => allSpans.value.map(({ span }) => span)
  .filter(span => span.duration_ms != null && ['routing', 'model', 'tool'].includes(span.kind))
  .sort((a, b) => b.duration_ms! - a.duration_ms!)
  .slice(0, 3))

const originTraces = computed(() => [...new Set(props.tree?.root?.events?.flatMap(event =>
  event.type === 'clarification.resumed' && event.origin_trace_id && event.origin_trace_id !== props.traceId
    ? [event.origin_trace_id] : [],
) ?? [])])

const targetSpan = computed(() => {
  const target = props.toolTarget
  if (!target) return undefined
  const code = target.args?.code || target.args?.stock_code
  const symbol = (value: unknown) => String(value ?? '').toUpperCase().replace(/\.(SH|SZ|BJ)$/, '')
  const matches = allSpans.value.filter(({ span }) => {
    if (span.kind !== 'tool' || span.name !== target.name) return false
    if (target.task_id != null) return span.events?.some(event => event.task_id === target.task_id)
    const inputs = span.events?.flatMap(event => event.input?.code == null ? [] : [event.input.code]) ?? []
    return !code || !inputs.length || inputs.some(value => symbol(value) === symbol(code))
  })
  return matches.length === 1 ? matches[0].span : undefined
})

const treeWindow = computed(() => {
  const root = props.tree?.root
  if (!root) return { start: 0, total: 0 }
  let start = root.start_ts ?? Infinity
  let end = root.end_ts ?? 0
  const walk = (span: TraceTreeSpan) => {
    if (span.start_ts != null) {
      start = Math.min(start, span.start_ts)
      end = Math.max(end, span.start_ts + (span.duration_ms ?? 0))
    }
    if (span.end_ts != null) end = Math.max(end, span.end_ts)
    for (const child of span.children || []) walk(child)
  }
  walk(root)
  const total = Math.max(0, end - start)
  return { start, total }
})

watch(
  () => [props.open, props.tree, props.traceId, props.toolTarget],
  () => {
    collapsed.value = new Set()
    const root = props.tree?.root
    const route = failedTask.value ? undefined : root?.children.find(span => span.kind === 'routing')
    selected.value = targetSpan.value?.span_id
      ?? (!props.toolTarget && root?.kind === 'run' ? (failedSpan.value ?? route ?? root).span_id : null)
    inspecting.value = !!targetSpan.value
    tab.value = !props.toolTarget && (props.embeddedId || taskResults.value.length) ? 'overview' : 'tree'
  },
  { immediate: true },
)

async function revealSpan(span: TraceTreeSpan, revealAncestors = true) {
  const fromOverview = tab.value === 'overview'
  tab.value = 'tree'
  if (revealAncestors) collapsed.value = new Set()
  selected.value = span.span_id
  inspecting.value = true
  await nextTick()
  if (detailElement.value && getComputedStyle(detailElement.value).getPropertyValue('--stacked-inspector').trim() === '1') {
    if (props.embeddedId && panel.value) panel.value.scrollTop = 0
    else detailElement.value.scrollIntoView?.({ block: 'start' })
    detailElement.value.focus({ preventScroll: true })
  } else if (detailElement.value) {
    detailElement.value.scrollTop = 0
    if (fromOverview) detailElement.value.focus()
  }
}

async function returnToTree() {
  inspecting.value = false
  await nextTick()
  const active = spanList.value?.querySelector<HTMLButtonElement>('.is-selected .tree-name')
  active?.scrollIntoView?.({ block: 'center' })
  active?.focus({ preventScroll: true })
}

watch(targetSpan, (span) => {
  if (props.open && span) void revealSpan(span)
}, { flush: 'post' })

watch(() => props.traceId, () => {
  if (panel.value) panel.value.scrollTop = 0
  if (props.embeddedId && props.open) closeButton.value?.focus({ preventScroll: true })
}, { flush: 'post' })

watch(() => props.open, async (open) => {
  if (!open) {
    if (container.value instanceof HTMLDialogElement && container.value.open) container.value.close()
    return
  }
  await nextTick()
  if (!props.open) return
  if (container.value instanceof HTMLDialogElement) {
    if (!container.value.open) container.value.showModal()
  } else {
    closeButton.value?.focus()
  }
}, { immediate: true })

function toggle(spanId: string) {
  const next = new Set(collapsed.value)
  if (next.has(spanId)) next.delete(spanId)
  else next.add(spanId)
  collapsed.value = next
}

function barLeft(span: TraceTreeSpan): number {
  if (treeWindow.value.total <= 0) return 0
  const offset = Number(span.start_ts || 0) - treeWindow.value.start
  return Math.min(99, Math.max(0, (offset / treeWindow.value.total) * 100))
}

function treeBarWidth(span: TraceTreeSpan): string {
  const pct = treeWindow.value.total > 0 ? ((span.duration_ms ?? 0) / treeWindow.value.total) * 100 : 0
  return `${Math.max(1, Math.min(100 - barLeft(span), pct))}%`
}

function kindLabel(kind: TraceTreeSpan['kind']): string {
  return { run: '执行', turn: '轮次', model: '模型', tool: '工具', routing: '路由' }[kind]
}

function spanLabel(span: TraceTreeSpan): string {
  if (span.kind === 'tool') return getToolPresentation(span.name).label
  if (span.kind !== 'run') return span.name
  return span === props.tree?.root ? '本轮对话' : span.events?.find(event => event.agent_name)?.agent_name || '子流程'
}

const fieldLabels: Record<string, string> = {
  code: '标的', period: '周期', count: '请求条数', page_size: '每页条数', scope: '查询范围',
  outcome: '业务结果', last_price: '快照价', change_pct: '涨跌幅 (%)', as_of: '快照时间',
  items_count: '返回条数', last_date: '最后一条日期', data_source: '数据源', refresh_status: '刷新状态', timestamp: '数据时间',
  trade_date: '查询日期', depends_on: '条件依赖', if_up: '上涨时效', kind: '任务类型',
  plan_status: '计划状态', expires_at: '有效期截止', plan_version_id: '计划版本',
  disclosure_status: '公告查询状态', verification_status: '正文核验',
  search_tavily_mcp: 'Tavily MCP', search_agently: 'Agently 搜索', search_ddgs: 'ddgs 搜索',
  search_cache: '搜索缓存',
  financial_status: '本地财务', research_status: '研报', media_status: '本地媒体索引', fund_status: '分时资金估算',
  freshness_status: '时效状态', freshness_as_of: '时效基准日',
}
const searchStatuses: Record<string, string> = {
  returned: '已返回候选', unavailable: '搜索工具未就绪', empty: '未返回候选',
  error: '请求失败', timeout: '请求超时', parse: '响应格式异常', missing_dep: '搜索依赖未安装',
  reused: '复用上次结果，来源状态来自原查询',
}
const outcomes: Record<string, string> = {
  completed: '已完成', no_data: '无数据', failed: '失败', stop: '正常结束', error: '失败',
  partial: '部分失败',
  waiting_clarification: '待澄清', waiting_confirmation: '待确认', skipped: '已跳过', unsupported: '不支持',
  condition_unmet: '条件未满足',
  active: '生效中', not_found: '未生成', expired: '已过期', executed: '已标记执行', cancelled: '已作废',
  available: '已取得索引', empty: '未查到记录', unavailable: '数据源不可用', index_only: '仅索引，正文未核实',
  fresh: '有效', reference: '可按日期引用', session_snapshot: '休市快照', historical: '历史记录',
  stale: '已过期', unverified: '时点未核实',
}
function turnOutcome(value?: string): string {
  return value ? (conversationOutcomeText(value) ?? outcomes[value] ?? value) : '--'
}
const taskLabels: Record<string, string> = {
  quote: '个股行情', market: '市场概况', kline: 'K 线', account: '账户', news: '新闻', disclosure: '公司公告',
  plan: '生成计划', plan_read: '查询计划', role: '专业分析', direct: '直接回复',
  clarify: '意图澄清', trade_unsupported: '未接入交易',
  web: '联网搜索', order_read: '今日委托', deal_read: '今日成交',
  portfolio_review: '持仓分析', portfolio_guidance: '持仓操作建议',
}
const conditionReasons: Record<string, string> = {
  condition_quote_unavailable: '依赖的报价没有有效涨跌幅',
  condition_quote_stale: '报价快照不能证明当天涨跌',
  condition_not_up: '依赖的报价没有上涨',
  web_authorization_missing: '本轮没有独立的公网搜索命令',
}
const eventLabels: Record<string, string> = {
  'action.started': '开始调用', 'action.completed': '调用结束', 'action.failed': '调用失败', 'action.blocked': '调用被阻止',
  'model.requesting': '发起模型请求', 'model.completed': '模型返回结果', 'conversation_summary': '本轮结束',
  'model.request_failed': '模型请求失败', 'model.parse_failed': '模型输出解析失败',
  'model.validation_failed': '模型输出未通过校验', 'model.validation_error': '模型输出未通过校验',
  'model.failed': '模型执行失败', 'routing.timeout': '意图识别超时',
  'routing.invalid_plan': '路由结果不符合契约', 'routing.request_failed': '路由请求失败',
  'routing.empty_plan': '未识别到可执行任务', 'routing.planned': '已识别子任务', 'routing.cancelled': '意图识别已停止',
  'routing.outcomes': '子任务结果', 'clarification.requested': '发起澄清', 'clarification.resumed': '继续澄清',
  'action.approval_required': '等待确认', 'agent_execution.started': '开始执行',
  'model.meta': '模型用量', 'model.status': '模型状态',
}
const routeErrors: Record<string, string> = {
  unsupported_dependency: '仅条件新闻可引用前置报价',
  invalid_dependency_reference: '上涨条件须引用本轮较早的报价项',
  invalid_model_output: '模型未返回符合结构的子任务',
}
function routeIssueText(event: { error_kind?: string | null; task_id?: number; field?: string }): string {
  return [event.task_id ? '子任务 ' + event.task_id : '',
    event.field ? fieldLabels[event.field] || event.field : '',
    event.error_kind ? routeErrors[event.error_kind] || event.error_kind : ''].filter(Boolean).join(' · ')
}
const timeFormatter = new Intl.DateTimeFormat('zh-CN', {
  dateStyle: 'short', timeStyle: 'medium', hour12: false, timeZone: 'Asia/Shanghai',
})
function absoluteTime(ts?: number | null): string {
  if (ts == null || ts <= 0 || !Number.isFinite(ts)) return '未采集'
  return `${timeFormatter.format(ts)}.${String(Math.trunc(ts % 1000)).padStart(3, '0')}`
}
function evidenceFields(fields: SpanEvidence['input']): Array<[string, string]> {
  return Object.entries(fields || {}).map(([key, value]) => [
    fieldLabels[key] || key, key === 'outcome' || key.endsWith('_status')
      ? outcomes[String(value)] || String(value)
      : key.startsWith('search_') ? searchStatuses[String(value)] || String(value) : String(value),
  ])
}

function offsetText(ts: number): string {
  const delta = Math.max(0, Number(ts) - firstTs.value)
  return `+${(delta / 1000).toFixed(2)} 秒`
}

function barWidth(duration: number | null | undefined): string {
  if (!duration || maxDuration.value <= 0) return '0%'
  return `${Math.max(2, (Number(duration) / maxDuration.value) * 100)}%`
}

function closeEmbedded(event: KeyboardEvent) {
  if (!props.embeddedId) return
  event.stopPropagation()
  emit('close')
}

function nativeClose() {
  if (props.open && !props.embeddedId) emit('close')
}

onBeforeUnmount(() => {
  if (container.value instanceof HTMLDialogElement && container.value.open) container.value.close()
})
</script>

<template>
  <component v-if="open" :is="embeddedId ? 'div' : 'dialog'" ref="container"
    :class="embeddedId ? 'trace-embedded' : 'trace-overlay'" :closedby="embeddedId ? undefined : 'any'"
    :aria-labelledby="embeddedId ? undefined : headingId" @close="nativeClose">
    <aside ref="panel" :id="embeddedId" class="trace-panel" :role="embeddedId ? 'region' : undefined"
      :aria-label="embeddedId ? '本轮执行回溯' : undefined"
      @keydown.esc="closeEmbedded">
      <header class="trace-head">
        <div>
          <h2 :id="headingId" class="trace-title">{{ title }}</h2>
          <div class="trace-sub">{{ taskRunId != null ? `任务 #${taskRunId}` : trace?.trace_id || traceId || '--' }}</div>
        </div>
        <button v-if="embeddedId" ref="closeButton" type="button" class="trace-link trace-return" @click="emit('close')">返回对话</button>
        <button v-else ref="closeButton" type="button" autofocus class="trace-close" aria-label="关闭" @click="emit('close')">×</button>
      </header>
      <slot :legacy="legacy" />
      <ExecutionEvidence v-if="hasEvidenceIdentity" :trace-id="evidenceId" :task-run-id="taskRunId"
        :can-follow="followLinks" :tool-target="toolTarget" @legacy="legacy = true" @related="emit('related', $event)" />
      <details v-if="hasEvidenceIdentity && !legacy && messages?.length" class="trace-messages">
        <summary>评测归档对话</summary>
        <article v-for="(message, index) in messages" :key="index" class="trace-message">
          <strong>{{ message.role === 'user' ? '用户' : '助手' }}</strong>
          <div>{{ message.content }}</div>
        </article>
      </details>

      <template v-if="!hasEvidenceIdentity || legacy">
      <div v-if="loading" class="trace-state" role="status">正在加载执行轨迹…</div>
      <div v-else-if="error" class="trace-state trace-error" role="alert">
        轨迹加载失败。<button v-if="traceId" type="button" class="trace-link" @click="emit('retry')">重试</button>
      </div>
      <div v-else-if="!trace || (trace.event_count === 0 && !tree?.root && messages == null)" class="trace-state">
        没有找到这次对话的事件。该轨迹可能未采集，或归档文件已不在本机。
      </div>
      <template v-else>
        <div v-if="summary" class="trace-summary">
          <div class="summary-cell">
            <span class="summary-label">总耗时</span>
            <span class="summary-value">{{ summary.duration_ms != null ? `${fmtInt(summary.duration_ms)} 毫秒` : '未采集' }}</span>
          </div>
          <div class="summary-cell">
            <span class="summary-label">模型调用</span>
            <span class="summary-value">{{ fmtInt(summary.llm_calls) }}</span>
          </div>
          <div class="summary-cell">
            <span class="summary-label">工具调用</span>
            <span class="summary-value">{{ fmtInt(summary.tool_calls) }}</span>
          </div>
          <div class="summary-cell">
            <span class="summary-label">回合结束方式</span>
            <span class="summary-value">{{ turnOutcome(summary.outcome) }}</span>
          </div>
        </div>

        <div v-if="tree?.truncated" class="trace-notice" role="status">此轨迹已截断，以下仅显示保留的证据。</div>
        <div class="trace-tabs" role="tablist" aria-label="回溯视图">
          <button type="button" role="tab" :aria-selected="tab === 'overview'"
            :class="{ active: tab === 'overview' }" @click="tab = 'overview'">
            复盘概览
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="tab === 'tree'"
            :class="{ active: tab === 'tree' }"
            @click="tab = 'tree'"
          >
            调用树
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="tab === 'events'"
            :class="{ active: tab === 'events' }"
            @click="tab = 'events'"
          >
            事件时间线
          </button>
          <button
            v-if="messages != null"
            type="button"
            role="tab"
            :aria-selected="tab === 'messages'"
            :class="{ active: tab === 'messages' }"
            @click="tab = 'messages'"
          >
            评测对话
          </button>
        </div>

        <div v-if="tab === 'overview'" class="review-overview" role="tabpanel" aria-label="复盘概览">
          <section class="review-section">
            <h3>子任务结果</h3>
            <p v-if="!reviewTasks.length">未归档子任务结果。可在调用树或事件时间线核对已保留的记录。</p>
            <ol v-else class="review-list">
              <li v-for="task in reviewTasks" :key="task.task_id">
                <button v-if="task.span" type="button" class="review-row"
                  :aria-label="`查看子任务 ${task.task_id} 的节点证据`" @click="revealSpan(task.span)">
                  <span class="review-row-main">
                    <strong>{{ task.task_id }}. {{ taskLabels[task.kind] || task.kind }}</strong>
                    <small v-if="task.reason" :class="{ 'event-fail': task.status === 'failed' }">{{ task.reason }}</small>
                    <small v-else-if="task.status === 'failed'">未归档失败原因</small>
                  </span>
                  <span class="review-row-value" :class="{ 'event-fail': task.status === 'failed' }">
                    {{ outcomes[task.status || ''] || task.status || '未记录结果' }}
                    <small v-if="task.planStatus">{{ outcomes[String(task.planStatus)] || task.planStatus }}</small>
                  </span>
                  <svg aria-hidden="true" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor"><path d="m6 4 4 4-4 4" /></svg>
                </button>
              </li>
            </ol>
            <p v-if="failedRoute" class="event-fail">{{ routeIssueText(failedRoute) }}</p>
            <button v-if="failedSpan && !reviewTasks.some(task => task.span === failedSpan)" type="button"
              class="trace-link review-failure" @click="revealSpan(failedSpan)">
              查看失败节点：{{ spanLabel(failedSpan) }}
            </button>
            <button v-for="id in originTraces" v-show="followLinks" :key="id" type="button"
              class="trace-link review-failure" @click="emit('related', id)">查看发起轮轨迹</button>
          </section>
          <section class="review-section">
            <h3>耗时较长的环节</h3>
            <p v-if="!slowSpans.length">没有已采集的环节耗时。</p>
            <template v-else>
              <p>按节点耗时排序。并行和嵌套的耗时可能重叠。</p>
              <ul class="review-list">
                <li v-for="span in slowSpans" :key="span.span_id">
                  <button type="button" class="review-row" @click="revealSpan(span)">
                    <span class="review-row-main"><strong>{{ spanLabel(span) }}</strong><small>{{ kindLabel(span.kind) }}</small></span>
                    <span class="review-row-value">{{ fmtInt(span.duration_ms) }} 毫秒</span>
                    <svg aria-hidden="true" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor"><path d="m6 4 4 4-4 4" /></svg>
                  </button>
                </li>
              </ul>
            </template>
          </section>
          <section v-if="tree?.root" class="review-section">
            <h3>本轮时间 <small>北京时间</small></h3>
            <dl class="span-fields">
              <dt>开始</dt><dd>{{ absoluteTime(tree.root.start_ts) }}</dd>
              <dt>结束</dt><dd>{{ absoluteTime(tree.root.end_ts) }}</dd>
            </dl>
          </section>
        </div>

        <div v-else-if="tab === 'tree'" class="trace-tree" role="tabpanel" aria-label="调用树">
          <div v-if="!tree || !tree.root" class="trace-state">没有可展示的调用树</div>
          <template v-else>
            <div class="tree-meta">
              {{ tree.span_count }} 个节点 · {{ tree.event_count }} 条事件
              <span v-if="tree.ignored_synthetic" class="tree-muted">
                （忽略 {{ tree.ignored_synthetic }} 条合成事件）
              </span>
            </div>
            <p v-if="toolTarget && !targetSpan" class="trace-notice">无法唯一定位「{{ toolTarget.label }}」的 Span。请从调用树核对工具和参数。</p>
            <div v-if="failedSpan" class="trace-notice">
              <button type="button" class="trace-link" @click="revealSpan(failedSpan)">
                定位失败节点：{{ spanLabel(failedSpan) }}
              </button>
            </div>
            <div v-else-if="failedTask" class="trace-notice">
              <button type="button" class="trace-link" @click="revealSpan(tree.root)">
                查看未完成的子任务：{{ taskLabels[failedTask.kind] || failedTask.kind }}
              </button>
            </div>
            <div class="trace-workbench" :class="{ 'is-inspecting': inspecting }">
              <section ref="spanList" class="span-list" aria-label="调用树">
                <h2>调用顺序</h2>
                <div
                  v-for="item in flatSpans"
                  :key="item.span.span_id"
                  class="tree-row"
                  :class="{ 'is-error': item.span.status === 'error', 'is-selected': selected === item.span.span_id }"
                >
                  <div class="tree-line" :style="{ paddingLeft: `${Math.min(item.depth, 4) * 8}px` }">
                    <button
                      v-if="item.span.children.length"
                      type="button"
                      class="tree-toggle"
                      :aria-label="collapsed.has(item.span.span_id) ? '展开' : '折叠'"
                      :aria-expanded="!collapsed.has(item.span.span_id)"
                      @click="toggle(item.span.span_id)"
                    >
                      <svg aria-hidden="true" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor">
                        <path :d="collapsed.has(item.span.span_id) ? 'm6 4 4 4-4 4' : 'm4 6 4 4 4-4'" />
                      </svg>
                    </button>
                    <span v-else class="tree-toggle-placeholder"></span>
                    <span class="tree-kind" :data-kind="item.span.kind">{{ kindLabel(item.span.kind) }}</span>
                    <button type="button" class="tree-name"
                      :aria-label="spanLabel(item.span)"
                      :aria-expanded="selected === item.span.span_id" :title="item.span.name"
                      @click="revealSpan(item.span, false)">
                      <span>{{ spanLabel(item.span) }}</span>
                      <svg aria-hidden="true" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor"><path d="m6 4 4 4-4 4" /></svg>
                    </button>
                    <span v-if="item.span.status === 'running'" class="tree-tag">未记录结束</span>
                    <span v-if="item.span.status === 'error'" class="tree-tag event-fail">失败</span>
                    <span v-if="item.span.synthetic" class="tree-tag tree-synthetic">编排层</span>
                    <span v-if="item.span.orphan" class="tree-tag tree-orphan">孤儿</span>
                    <span v-if="item.span.tokens" class="tree-tag">
                      {{ fmtInt(item.span.tokens.input) }}→{{ fmtInt(item.span.tokens.output) }} 词元
                    </span>
                    <span v-if="item.span.duration_ms != null" class="tree-duration">
                      {{ fmtInt(item.span.duration_ms) }} 毫秒
                    </span>
                  </div>
                  <div v-if="item.span.start_ts != null" class="tree-bar-track">
                    <div
                      class="tree-bar"
                      :data-kind="item.span.kind"
                      :style="{ left: `${barLeft(item.span)}%`, width: treeBarWidth(item.span) }"
                    ></div>
                  </div>
                </div>
              </section>
              <article v-if="selectedSpan" ref="detailElement" class="span-detail" aria-label="节点详情" tabindex="-1">
                <header class="inspector-title">
                  <div>
                    <h2>
                      <ToolIdentity v-if="selectedSpan.kind === 'tool'" :name="selectedSpan.name" />
                      <template v-else>{{ spanLabel(selectedSpan) }}</template>
                    </h2>
                    <span>{{ kindLabel(selectedSpan.kind) }} · {{ { ok: '已完成', error: '失败', running: '未记录结束' }[selectedSpan.status] }}</span>
                  </div>
                  <button class="trace-link inspector-back" type="button" @click="returnToTree">返回调用树</button>
                </header>
                <section>
                  <h3>功能与证据</h3>
                  <p v-if="selectedSpan.orphan">缺少可唯一关联的起点或父节点。</p>
                  <p v-if="!selectedSpan.events?.length">未采集此节点的执行证据。</p>
                  <p v-else-if="selectedSpan.kind === 'tool' && !selectedSpan.events.some(event => event.output || event.failure_reason || event.error_kind)">
                    这次调用没有归档返回证据。
                  </p>
                  <div v-for="(event, index) in selectedSpan.events" :key="index" class="span-event">
                    <div class="span-event-head">
                      <strong>{{ eventLabels[event.type] || event.type }}</strong>
                      <time>{{ absoluteTime(event.ts) }}</time>
                    </div>
                    <p v-if="event.failure_reason || event.error_kind" class="event-fail">
                      {{ event.failure_reason || (event.type === 'routing.invalid_plan' ? routeIssueText(event) : event.error_kind) }}
                      <small v-if="event.failure_reason && event.error_kind">（{{ event.error_kind }}）</small>
                    </p>
                    <p v-if="event.source || event.task_id">{{ event.source }}<span v-if="event.task_id"> · 子任务 {{ event.task_id }}</span></p>
                    <p v-if="event.outcome">本轮结果：{{ turnOutcome(event.outcome) }}</p>
                    <p v-if="event.agent_name">执行角色：{{ event.agent_name }}</p>
                    <p v-if="event.clarification_id">澄清编号：{{ event.clarification_id }}</p>
                    <p v-if="event.execution_id">执行编号：{{ event.execution_id }} <span v-if="event.plan_version_id">· 版本 {{ event.plan_version_id }}</span> {{ event.state }}</p>
                    <p v-if="event.origin_trace_id && event.origin_trace_id !== trace?.trace_id">
                      <button v-if="followLinks" type="button" class="trace-link" @click="emit('related', event.origin_trace_id)">查看发起轮轨迹</button>
                      <span v-else>发起轮轨迹 {{ event.origin_trace_id }}</span>
                    </p>
                    <template v-for="[label, fields] in ([['调用参数', event.input], ['返回证据', event.output]] as const)" :key="label">
                      <div v-if="fields" class="evidence-group">
                        <small>{{ label }}</small>
                        <dl class="span-fields">
                          <template v-for="[key, value] in evidenceFields(fields)" :key="key">
                            <dt>{{ key }}</dt><dd>{{ value }}</dd>
                          </template>
                        </dl>
                      </div>
                    </template>
                    <ul v-if="event.tasks?.length" class="task-list">
                      <li v-for="task in event.tasks" :key="task.task_id">
                        {{ task.task_id }}. {{ taskLabels[task.kind] || task.kind }}
                        <span v-if="task.code"> · {{ task.code }}</span>
                        <span v-if="task.depends_on"> · 依赖子任务 {{ task.depends_on }}{{ task.if_up ? ' 上涨' : '' }}</span>
                        <span v-if="task.status"> · {{ outcomes[task.status] || task.status }}</span>
                        <span v-if="task.reason_code"> · {{ conditionReasons[task.reason_code] || task.reason_code }}</span>
                      </li>
                    </ul>
                    <p v-else-if="event.task_kinds?.length">{{ event.task_kinds.map(kind => taskLabels[kind] || kind).join('、') }}</p>
                  </div>
                </section>
                <section>
                  <h3>性能</h3>
                  <dl class="span-fields">
                    <dt>耗时</dt>
                    <dd>{{ selectedSpan.duration_ms == null ? '未采集' : `${fmtInt(selectedSpan.duration_ms)} 毫秒` }}
                      <span v-if="selectedSpan.duration_source === 'child_window'">（子节点时间范围）</span>
                      <span v-else-if="selectedSpan.duration_source === 'timestamps'">（起止事件时间差）</span>
                    </dd>
                    <template v-if="selectedSpan.kind === 'model'">
                      <dt>首段输出等待</dt><dd>{{ selectedSpan.ttft_ms == null ? '未采集' : `${fmtInt(selectedSpan.ttft_ms)} 毫秒` }}</dd>
                      <dt>输入 / 输出词元</dt><dd>{{ selectedSpan.tokens ? `${fmtInt(selectedSpan.tokens.input)} / ${fmtInt(selectedSpan.tokens.output)}` : '未采集' }}</dd>
                      <dt>费用</dt><dd>{{ selectedSpan.cost == null ? '未采集' : `${selectedSpan.cost.toFixed(6)} ${selectedSpan.currency || '（币种未记录）'}` }}</dd>
                    </template>
                  </dl>
                </section>
                <section>
                  <h3>时间与关联 <small>北京时间</small></h3>
                  <dl class="span-fields">
                    <dt>开始</dt><dd>{{ absoluteTime(selectedSpan.start_ts) }}</dd>
                    <dt>结束</dt><dd>{{ absoluteTime(selectedSpan.end_ts) }}</dd>
                    <dt>节点编号</dt><dd>{{ selectedSpan.span_id }}</dd>
                    <template v-if="selectedSpan.parent_id">
                      <dt>上级节点</dt>
                      <dd>
                        <button v-if="parentSpan" type="button" class="trace-link parent-span" @click="revealSpan(parentSpan)">
                          {{ spanLabel(parentSpan) }}
                        </button>
                        <span v-if="parentSpan" class="parent-span-id">{{ selectedSpan.parent_id }}</span>
                        <template v-else>{{ selectedSpan.parent_id }}</template>
                      </dd>
                    </template>
                  </dl>
                </section>
              </article>
              <div v-else class="trace-state">选择一个节点，查看执行证据、耗时和关联。</div>
            </div>
          </template>
        </div>

        <div v-else-if="tab === 'events'" class="trace-events" role="tabpanel" aria-label="事件时间线">
          <div v-if="!events.length" class="trace-state">没有保留这次执行的事件</div>
          <div v-for="(event, idx) in events" :key="idx" class="trace-event">
            <time class="event-offset" :title="absoluteTime(event.ts)">{{ offsetText(event.ts) }}</time>
            <div class="event-main">
              <div class="event-row">
                <span class="event-type">{{ event.event_type || '会话摘要' }}</span>
                <span v-if="event.model" class="event-tag">{{ event.model }}</span>
                <span v-if="event.action_name" class="event-tag">{{ event.action_name }}</span>
                <span v-if="event.success === false" class="event-tag event-fail">失败</span>
                <span v-if="event.duration_ms" class="event-duration">
                  {{ fmtInt(event.duration_ms) }} 毫秒
                </span>
              </div>
              <div v-if="event.success === false && (event.failure_reason || event.error_kind)" class="event-fail event-reason">
                {{ event.failure_reason || (event.event_type === 'routing.invalid_plan' ? routeIssueText(event) : event.error_kind) }}
              </div>
              <div v-if="event.clarification_id" class="event-reason">
                澄清 {{ event.clarification_id }}<template v-if="event.origin_trace_id && event.origin_trace_id !== trace?.trace_id">
                  · <button v-if="followLinks" type="button" class="trace-link" @click="emit('related', event.origin_trace_id)">查看发起轮轨迹</button>
                  <template v-else>发起轮轨迹 {{ event.origin_trace_id }}</template>
                </template>
              </div>
              <div v-if="event.event_type?.startsWith('plan_approval.')" class="event-reason">
                审批 {{ event.execution_id }}<template v-if="event.plan_version_id"> · 版本 {{ event.plan_version_id }}</template>
                <template v-if="event.error_kind"> · {{ event.error_kind }}</template>
              </div>
              <div class="event-bar-track">
                <div class="event-bar" :style="{ width: barWidth(event.duration_ms) }"></div>
              </div>
            </div>
          </div>
        </div>
        <div v-else class="trace-events trace-messages" role="tabpanel" aria-label="评测对话">
          <div v-if="!messages?.length" class="trace-state">这次评测未保留对话正文</div>
          <article v-for="(message, index) in messages" :key="index" class="trace-message">
            <strong>{{ message.role === 'user' ? '用户' : '助手' }}</strong>
            <div>{{ message.content }}</div>
          </article>
        </div>
      </template>
      </template>
    </aside>
  </component>
</template>

<style scoped>
.trace-overlay {
  position: fixed;
  inset-block: 0;
  inset-inline: auto 0;
  width: min(880px, 100vw);
  height: 100dvh;
  max-width: 100vw;
  max-height: 100dvh;
  box-sizing: border-box;
  padding: 0;
  border: 0;
  margin: 0;
  overflow: hidden;
  color: var(--color-text);
  background: var(--color-surface);
}
.trace-overlay:modal { overscroll-behavior: contain; }
.trace-overlay::backdrop {
  overflow: hidden;
  overscroll-behavior: contain;
  background: rgba(0, 0, 0, 0.35);
}

.trace-panel {
  --trace-padding: var(--space-5);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  width: min(880px, 100vw);
  container-type: inline-size;
  box-sizing: border-box;
  height: 100%;
  padding: var(--trace-padding);
  overflow-y: auto;
  overscroll-behavior: contain;
  background: var(--color-surface);
  box-shadow: var(--shadow-lg, 0 8px 24px rgba(0, 0, 0, 0.2));
}

.trace-embedded { min-width: 0; min-height: 0; }
.trace-embedded .trace-panel {
  width: 100%;
  box-shadow: none;
}
.trace-embedded .trace-summary {
  grid-template-columns: repeat(auto-fit, minmax(min(115px, 100%), 1fr));
  background: transparent;
  padding: var(--space-1) 0 var(--space-2);
}
.trace-return { flex: none; min-height: 32px; }

.trace-head {
  position: sticky;
  top: calc(-1 * var(--trace-padding));
  z-index: 1;
  margin: calc(-1 * var(--trace-padding)) calc(-1 * var(--trace-padding)) 0;
  padding: var(--trace-padding) var(--trace-padding) var(--space-3);
  background: var(--color-surface);
  border-bottom: 1px solid var(--color-border-light);
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-2);
}

.trace-title {
  margin: 0;
  font-size: var(--text-lg);
  font-weight: 600;
}

.trace-sub {
  margin-top: 2px;
  color: var(--color-text-muted);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
  word-break: break-all;
}

.trace-close {
  min-width: 32px;
  min-height: 32px;
  border: 0;
  background: none;
  color: var(--color-text-muted);
  font-size: var(--text-xl);
  line-height: 1;
  cursor: pointer;
}

.trace-state {
  padding: var(--space-4);
  color: var(--color-text-muted);
  font-size: var(--text-base);
}

.trace-error {
  color: var(--color-danger);
}

.trace-summary {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-2);
  padding: var(--space-3);
  background: var(--color-surface-hover);
  border-radius: var(--radius-md);
}

.summary-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.summary-label {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.summary-value {
  font-family: var(--font-mono);
  font-size: var(--text-base);
}

.trace-events {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.trace-message {
  padding: var(--space-3) 0;
  border-bottom: 1px solid var(--color-border);
}

.trace-message div {
  margin-top: var(--space-1);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.trace-event {
  display: flex;
  gap: var(--space-2);
  padding: 6px 0;
  border-bottom: 1px solid var(--color-border-light);
}

.event-offset {
  flex: 0 0 58px;
  color: var(--color-text-muted);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
}

.event-main {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.event-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.event-type {
  font-family: var(--font-mono);
  font-size: var(--text-base);
}

.event-tag {
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.event-fail {
  color: var(--color-danger);
}

.event-reason {
  font-size: var(--text-sm);
  overflow-wrap: anywhere;
}

.event-duration {
  margin-left: auto;
  color: var(--color-text-muted);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
}

.event-bar-track {
  height: 4px;
  border-radius: var(--radius-full);
  background: var(--color-border-light);
}

.event-bar {
  height: 100%;
  border-radius: var(--radius-full);
  background: #4f7cff;
}

.trace-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1);
  border-bottom: 1px solid var(--color-border-light);
}

.trace-tabs button {
  padding: 6px 12px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: none;
  color: var(--color-text-muted);
  font-size: var(--text-base);
  cursor: pointer;
}

.trace-tabs button.active {
  border-bottom-color: var(--color-primary);
  color: var(--color-text);
}

.review-overview { display: grid; gap: var(--space-4); }
.review-section h3 { margin: 0 0 var(--space-1); font-size: var(--text-base); }
.review-section h3 small, .review-section > p, .review-row-main small {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.review-section > p { margin: 0 0 var(--space-2); }
.review-list { list-style: none; padding: 0; margin: 0; border-top: 1px solid var(--color-border); }
.review-list li { border-bottom: 1px solid var(--color-border-light); }
.review-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto 14px;
  align-items: center;
  gap: var(--space-2);
  width: 100%;
  min-height: 40px;
  padding: var(--space-2) var(--space-1);
  border: 0;
  background: transparent;
  color: var(--color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.review-row:hover { background: var(--color-surface-hover); }
.review-row:focus-visible { outline: 2px solid var(--color-primary); outline-offset: -2px; }
.review-row svg { color: var(--color-primary); }
.review-row-main { display: grid; gap: 2px; overflow-wrap: anywhere; }
.review-row-main .event-fail { color: var(--color-danger); }
.review-row-value { font-size: var(--text-sm); font-variant-numeric: tabular-nums; }
.review-row-value small { display: block; color: var(--color-text-secondary); text-align: right; }
.review-failure { display: block; margin-top: var(--space-2); }

.trace-tree {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.trace-workbench {
  display: grid;
  gap: var(--space-3);
  grid-template-columns: minmax(0, 1fr);
}

.span-list, .span-detail { min-width: 0; }
.span-list h2, .inspector-title h2 {
  margin: 0 0 var(--space-2);
  color: var(--color-text);
  font-size: var(--text-base);
}

.inspector-title {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--space-2);
  margin-bottom: var(--space-3);
}
.inspector-title span { color: var(--color-text-secondary); }
.inspector-back { flex: none; }
.parent-span-id { display: block; color: var(--color-text-secondary); }

@container (max-width: 599px) {
  .trace-embedded .trace-workbench:not(.is-inspecting) .span-detail,
  .trace-embedded .trace-workbench.is-inspecting .span-list { display: none; }
}

@container (min-width: 600px) {
  .trace-workbench { grid-template-columns: minmax(0, 0.95fr) minmax(0, 1.05fr); }
  .span-list, .span-detail { max-height: max(320px, calc(100dvh - 335px)); overflow: auto; }
  .inspector-back { display: none; }
}

.tree-meta {
  padding: 0 0 var(--space-2);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.tree-muted {
  color: var(--color-text-muted);
}

.tree-row {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 4px 0;
  border-bottom: 1px solid var(--color-border-light);
}
.tree-row.is-selected { background: var(--color-primary-bg); }

.tree-row.is-error .tree-name {
  color: var(--color-danger);
}

.tree-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 20px;
}

.tree-toggle {
  flex: 0 0 20px;
  width: 16px;
  padding: 0;
  border: 0;
  background: none;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  cursor: pointer;
  display: grid;
  place-items: center;
}

.tree-toggle-placeholder {
  flex: 0 0 16px;
}

.tree-kind {
  min-width: 34px;
  padding: 1px 5px;
  border-radius: var(--radius-sm);
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  text-align: center;
}

.tree-kind[data-kind="run"] {
  color: #4f7cff;
}

.tree-kind[data-kind="turn"] {
  color: #9b7bd4;
}

.tree-kind[data-kind="tool"] {
  color: #2f9e6e;
}

.tree-name {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: 5px 2px;
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--color-text);
  font-size: var(--text-base);
  text-align: left;
  cursor: pointer;
}

.tree-name span {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tree-name svg { flex: none; margin-left: auto; color: var(--color-primary); }

.tree-name:hover, .tree-name[aria-expanded="true"] {
  background: var(--color-surface-hover);
  text-decoration: underline;
}

.tree-tag {
  padding: 1px 5px;
  border-radius: var(--radius-sm);
  background: var(--color-surface-hover);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  white-space: nowrap;
}

.tree-orphan {
  color: var(--color-warn, #d69e2e);
}

.tree-synthetic {
  color: var(--color-text-muted);
  font-style: italic;
}

.tree-duration {
  margin-left: auto;
  color: var(--color-text-muted);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
  white-space: nowrap;
}

.span-detail {
  --stacked-inspector: 1;
  scroll-margin-top: 96px;
  padding: var(--space-3);
  background: var(--color-surface-alt);
  border: 1px solid var(--color-border);
  overflow-wrap: anywhere;
}

.span-detail section + section {
  margin-top: var(--space-3);
  padding-top: var(--space-3);
  border-top: 1px solid var(--color-border);
}

.span-detail h3 {
  margin: 0 0 var(--space-2);
  font-size: var(--text-base);
}

.span-detail small, .span-event-head time, .span-fields dt {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.span-detail p, .task-list {
  margin: var(--space-1) 0;
}

.task-list { padding-left: 1.2em; }
.span-event + .span-event { margin-top: var(--space-2); }
.evidence-group { margin-top: var(--space-2); }
.trace-notice {
  margin: 0 0 var(--space-2);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.span-event-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-1) var(--space-3);
}

.span-fields {
  display: grid;
  grid-template-columns: minmax(6em, auto) 1fr;
  gap: 4px var(--space-2);
  margin: var(--space-1) 0 0;
}
.span-fields dd { margin: 0; }
.trace-link {
  padding: 2px 4px;
  border: 0;
  background: transparent;
  color: var(--color-primary);
  text-decoration: underline;
  cursor: pointer;
}

@media (max-width: 480px) {
  .trace-panel { --trace-padding: var(--space-3); }
  .tree-line .tree-tag:has(+ .tree-duration) { display: none; }
  .tree-line .event-fail:has(+ .tree-duration) { display: inline; }
}

@container (min-width: 600px) {
  .span-detail { --stacked-inspector: 0; }
  .tree-line .tree-tag:not(.event-fail) { display: none; }
}

.tree-bar-track {
  position: relative;
  height: 4px;
  border-radius: var(--radius-full);
  background: var(--color-border-light);
}

.tree-bar {
  position: absolute;
  height: 100%;
  border-radius: var(--radius-full);
  background: #4f7cff;
}

.tree-bar[data-kind="turn"] {
  background: #9b7bd4;
}

.tree-bar[data-kind="tool"] {
  background: #2f9e6e;
}
</style>
