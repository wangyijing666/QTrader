<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  executionError, executionMissing, getExecution, getExecutionClarifications, getExecutionSpans, listExecutions,
  type ClarificationLink, type ExecutionDetail, type ExecutionSpan,
} from '@/api/observability'
import { evidenceEventLabel, evidenceTime, executionState } from '@/utils/executionEvidence'
import type { ToolCallInfo } from '@/types'
import EvidenceEvents from './EvidenceEvents.vue'
import { getToolPresentation } from '@/utils/toolPresentation'
import EvidencePayload from './EvidencePayload.vue'
import ToolIdentity from './ToolIdentity.vue'

const toolSpanKinds = new Set(['tool', 'tool_consumption', 'presentation_tool'])

const props = defineProps<{ traceId?: string; taskRunId?: number; canFollow?: boolean; toolTarget?: ToolCallInfo | null }>()
const emit = defineEmits<{ legacy: []; related: [traceId: string] }>()

const execution = ref<ExecutionDetail | null>(null)
const spans = ref<ExecutionSpan[]>([])
const nextCursor = ref<string | null>(null)
const clarifications = ref<ClarificationLink[]>([])
const nextClarification = ref<number | null>(null)
const loadingClarifications = ref(false)
const clarificationError = ref('')
const selectedId = ref('')
const panel = ref<HTMLElement>()
const loading = ref(false)
const loadingSpans = ref(false)
const refreshing = ref(false)
const refreshError = ref('')
const liveRevision = ref(0)
const error = ref('')
const spanError = ref('')
const absent = ref(false)
const legacy = ref(false)
const view = ref<'nodes' | 'timeline'>('nodes')
const timelineOpened = ref(false)
let request: AbortController
let inspectedTarget: ToolCallInfo | null = null

const selected = computed(() => spans.value.find((span) => span.span_id === selectedId.value))
const byId = computed(() => new Map(spans.value.map((span) => [span.span_id, span])))
const tree = computed(() => {
  const children = new Map<string | null, ExecutionSpan[]>()
  for (const span of spans.value) {
    const parent = span.parent_span_id && byId.value.has(span.parent_span_id) ? span.parent_span_id : null
    const siblings = children.get(parent) ?? []
    siblings.push(span)
    children.set(parent, siblings)
  }
  const rows: Array<{ span: ExecutionSpan; depth: number }> = []
  const visited = new Set<string>()
  function append(span: ExecutionSpan, depth: number) {
    if (visited.has(span.span_id)) return
    visited.add(span.span_id)
    rows.push({ span, depth })
    for (const child of children.get(span.span_id) ?? []) append(child, depth + 1)
  }
  for (const span of children.get(null) ?? []) append(span, 0)
  for (const span of spans.value) append(span, 0)
  return rows
})

/** 请求新的根记录时清理旧执行的页和正文，防止切换会话后串结果。 */
async function reload() {
  request?.abort()
  const controller = new AbortController()
  request = controller
  inspectedTarget = null
  execution.value = null
  spans.value = []
  nextCursor.value = null
  clarifications.value = []
  nextClarification.value = null
  loadingClarifications.value = false
  clarificationError.value = ''
  selectedId.value = ''
  loadingSpans.value = false
  refreshing.value = false
  refreshError.value = ''
  liveRevision.value = 0
  error.value = ''
  spanError.value = ''
  legacy.value = false
  absent.value = false
  loading.value = true
  const fromTrace = props.traceId
  const taskRunId = props.taskRunId
  try {
    const traceId = fromTrace || (taskRunId != null
      ? (await listExecutions({ task_run_id: taskRunId, limit: 1 }, controller.signal)).items[0]?.trace_id
      : undefined)
    if (controller.signal.aborted) return
    if (!traceId) {
      absent.value = true
      return
    }
    const detail = await getExecution(traceId, controller.signal)
    if (controller.signal.aborted) return
    if (detail.record_version !== 2) {
      error.value = `执行证据版本 ${detail.record_version} 暂无法查看`
      return
    }
    execution.value = detail
    void readSpans()
    if (detail.session_id && (detail.entrypoint === 'chat.web' || detail.entrypoint === 'chat.feishu')) {
      void readClarifications(detail.trace_id)
    }
  } catch (cause: unknown) {
    if (controller.signal.aborted) return
    if (fromTrace && taskRunId == null && executionMissing(cause)) {
      legacy.value = true
      emit('legacy')
    } else {
      error.value = executionError(cause, '执行证据读取失败')
    }
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}

async function readSpans() {
  const traceId = execution.value?.trace_id
  if (!traceId || loadingSpans.value || refreshing.value) return
  const controller = request
  loadingSpans.value = true
  spanError.value = ''
  try {
    const page = await getExecutionSpans(traceId, nextCursor.value ?? undefined, controller.signal)
    if (controller.signal.aborted) return
    spans.value = [...spans.value, ...page.items]
    nextCursor.value = page.next_cursor
  } catch (cause: unknown) {
    if (!controller.signal.aborted) spanError.value = executionError(cause, '节点读取失败')
  } finally {
    if (!controller.signal.aborted) loadingSpans.value = false
  }
}

/** 刷新已展开的节点范围并保留选择，终态到达时也同步最后一页。 */
async function refreshRunning() {
  const current = execution.value
  if (!current || current.status !== 'running' || refreshing.value || loadingSpans.value) return
  const controller = request
  const visibleCount = spans.value.length
  refreshing.value = true
  try {
    const detail = await getExecution(current.trace_id, controller.signal)
    if (controller.signal.aborted) return
    const first = await getExecutionSpans(current.trace_id, undefined, controller.signal)
    if (controller.signal.aborted) return
    const updated = [...first.items]
    let cursor = first.next_cursor
    while (cursor && updated.length < visibleCount) {
      const page = await getExecutionSpans(current.trace_id, cursor, controller.signal)
      if (controller.signal.aborted) return
      updated.push(...page.items)
      cursor = page.next_cursor
    }
    execution.value = detail
    spans.value = updated
    nextCursor.value = cursor
    spanError.value = ''
    refreshError.value = ''
    liveRevision.value++
  } catch (cause: unknown) {
    if (!controller.signal.aborted) refreshError.value = executionError(cause, '实时证据更新失败')
  } finally {
    if (!controller.signal.aborted) refreshing.value = false
  }
}

async function readClarifications(traceId: string) {
  if (loadingClarifications.value) return
  const controller = request
  loadingClarifications.value = true
  clarificationError.value = ''
  try {
    const page = await getExecutionClarifications(traceId, nextClarification.value ?? 0, controller.signal)
    if (controller.signal.aborted) return
    clarifications.value = [...clarifications.value, ...page.items]
    nextClarification.value = page.next_after_seq
  } catch (cause: unknown) {
    if (!controller.signal.aborted) clarificationError.value = executionError(cause, '澄清关联读取失败')
  } finally {
    if (!controller.signal.aborted) loadingClarifications.value = false
  }
}

async function inspect(spanId: string) {
  selectedId.value = spanId
  await nextTick()
  panel.value?.focus({ preventScroll: true })
  panel.value?.scrollIntoView({ block: 'nearest' })
}

function showTimeline() {
  timelineOpened.value = true
  view.value = 'timeline'
}

function owningTask(node: ExecutionSpan): string | null {
  const visited = new Set<string>()
  let current: ExecutionSpan | undefined = node
  while (current && !visited.has(current.span_id)) {
    if (current.task_id !== null) return current.task_id
    visited.add(current.span_id)
    current = current.parent_span_id ? byId.value.get(current.parent_span_id) : undefined
  }
  return null
}

watch(() => [props.toolTarget, spans.value, nextCursor.value, loadingSpans.value], () => {
  const target = props.toolTarget
  if (!target || target === inspectedTarget || loadingSpans.value || refreshing.value) return
  if (target.evidence_span_id) {
    if (selectedId.value !== target.evidence_span_id && byId.value.has(target.evidence_span_id)) {
      inspectedTarget = target
      void inspect(target.evidence_span_id)
    }
    return
  }
  if (target.task_id == null || nextCursor.value !== null) return
  const candidates = spans.value.filter((node) => node.name === target.name && owningTask(node) === String(target.task_id))
  const consumers = candidates.filter((node) => node.kind === 'tool_consumption')
  const matches = consumers.length ? consumers : candidates.filter((node) => node.kind === 'tool')
  if (matches.length === 1 && matches[0].span_id !== selectedId.value) {
    inspectedTarget = target
    void inspect(matches[0].span_id)
  }
})

watch(() => [props.traceId, props.taskRunId], () => {
  view.value = 'nodes'
  timelineOpened.value = false
  void reload()
}, { immediate: true })

watch(() => execution.value?.status, (status, _previous, onCleanup) => {
  if (status !== 'running') return
  let stopped = false
  const poll = async () => {
    await refreshRunning()
    if (!stopped) timer = setTimeout(poll, 2000)
  }
  let timer = setTimeout(poll, 2000)
  onCleanup(() => {
    stopped = true
    clearTimeout(timer)
  })
})
onBeforeUnmount(() => request?.abort())
</script>

<template>
  <section v-if="!legacy" class="execution-evidence" aria-label="执行证据" :aria-busy="loading">
    <p v-if="loading" class="evidence-note" role="status">正在读取执行证据…</p>
    <p v-else-if="absent" class="evidence-note">这次任务没有已保存的执行证据。</p>
    <div v-else-if="error" class="evidence-error">
      <p role="alert">{{ error }}</p>
      <button type="button" class="evidence-control" @click="reload">重试</button>
    </div>
    <template v-else-if="execution">
      <dl class="execution-status">
        <div><dt>执行状态</dt><dd>{{ executionState(execution.status) }}</dd></div>
        <div><dt>{{ execution.entrypoint.startsWith('chat.') ? '回答覆盖' : '业务结局' }}</dt><dd>{{ executionState(execution.outcome) }}</dd></div>
        <div><dt>记录归档</dt><dd>{{ executionState(execution.evidence_state) }}</dd></div>
      </dl>
      <p v-if="execution.error_code" class="evidence-error">错误标识 {{ execution.error_code }}</p>
      <details v-if="execution.missing?.length" class="run-metadata">
        <summary>缺失证据（{{ execution.missing.length }}）</summary>
        <ul>
          <li v-for="(missing, index) in execution.missing" :key="index">
            {{ missing.event_type || missing.reason }}
            <template v-if="missing.event_type"> · {{ missing.reason }}</template>
            <code v-if="missing.span_id">{{ missing.span_id }}</code>
          </li>
        </ul>
      </details>
      <details class="run-metadata">
        <summary>执行标识与版本</summary>
        <dl>
          <dt>执行标识</dt><dd>{{ execution.trace_id }}</dd>
          <dt>入口</dt><dd>{{ execution.entrypoint }}</dd>
          <dt>开始时间</dt><dd>{{ evidenceTime(execution.started_at) }}</dd>
          <dt>记录版本</dt><dd>{{ execution.record_version }}</dd>
          <template v-if="execution.task_run_id != null"><dt>任务历史 ID</dt><dd>{{ execution.task_run_id }}</dd></template>
          <template v-if="execution.plan_execution_id"><dt>计划审批</dt><dd>{{ execution.plan_execution_id }}</dd></template>
          <template v-if="execution.index_run_id != null"><dt>索引运行</dt><dd>{{ execution.index_run_id }}</dd></template>
          <template v-if="execution.otel_trace_id"><dt>OpenTelemetry</dt><dd>{{ execution.otel_trace_id }}</dd></template>
          <template v-if="execution.code_version"><dt>代码版本</dt><dd>{{ execution.code_version }}</dd></template>
          <template v-if="execution.config_fingerprint"><dt>配置指纹</dt><dd>{{ execution.config_fingerprint }}</dd></template>
          <template v-if="execution.origin_trace_id">
            <dt>来源执行</dt>
            <dd>
              <button v-if="canFollow" type="button" class="evidence-control"
                @click="emit('related', execution.origin_trace_id)">{{ execution.origin_trace_id }}</button>
              <span v-else>{{ execution.origin_trace_id }}</span>
            </dd>
          </template>
        </dl>
      </details>

      <details v-if="clarifications.length || clarificationError || loadingClarifications"
        class="run-metadata clarification-links" :aria-busy="loadingClarifications">
        <summary>关联澄清</summary>
        <ul v-if="clarifications.length">
          <li v-for="link in clarifications" :key="link.seq">
            <button v-if="canFollow" type="button" class="evidence-control" @click="emit('related', link.peer_trace_id)">
              查看<template v-if="link.task_id">子任务 {{ link.task_id }} 的</template>{{ link.direction === 'origin' ? '发起轮' : '续答轮' }}
            </button>
            <span v-else>{{ link.direction === 'origin' ? '发起轮' : '续答轮' }} {{ link.peer_trace_id }}</span>
            <time :datetime="link.started_at">{{ evidenceTime(link.started_at) }}</time>
          </li>
        </ul>
        <p v-if="loadingClarifications" class="evidence-note" role="status">正在读取澄清关联…</p>
        <p v-if="clarificationError" class="evidence-error" role="alert">{{ clarificationError }}</p>
        <button v-if="clarificationError || nextClarification != null" type="button" class="evidence-control"
          :disabled="loadingClarifications" @click="readClarifications(execution.trace_id)">
          {{ clarificationError ? '重试读取澄清关联' : '加载更多澄清关联' }}
        </button>
      </details>

      <details v-if="execution.calls" class="run-metadata">
        <summary>本轮调用计数</summary>
        <dl>
          <dt>已登记的模型逻辑请求</dt><dd>{{ execution.calls.model_requests }}</dd>
          <dt>已确认的模型请求尝试</dt><dd>{{ execution.calls.model_attempts }}</dd>
          <template v-if="execution.calls.model_attempts_unconfirmed">
            <dt>未确认的模型尝试</dt><dd>{{ execution.calls.model_attempts_unconfirmed }}</dd>
          </template>
          <dt>已确认的工具执行</dt><dd>{{ execution.calls.tool_executions }}</dd>
          <template v-if="execution.calls.tool_executions_unconfirmed">
            <dt>未确认的工具执行</dt><dd>{{ execution.calls.tool_executions_unconfirmed }}</dd>
          </template>
          <dt>工具结果消费</dt><dd>{{ execution.calls.tool_consumptions }}</dd>
        </dl>
      </details>

      <div class="evidence-toolbar">
        <div class="evidence-views" role="group" aria-label="证据视图">
          <button type="button" class="view-button" :aria-pressed="view === 'nodes'" @click="view = 'nodes'">执行树</button>
          <button type="button" class="view-button" :aria-pressed="view === 'timeline'" @click="showTimeline">事件时间线</button>
        </div>
        <button type="button" class="evidence-control" :disabled="refreshing"
          @click="execution.status === 'running' ? refreshRunning() : reload()">刷新证据</button>
      </div>
      <p v-if="refreshError" class="evidence-error" role="status">{{ refreshError }}</p>

      <div v-show="view === 'nodes'" class="node-workspace">
        <section class="node-navigation" aria-label="执行节点" :aria-busy="loadingSpans">
          <ol v-if="tree.length" class="node-list">
            <li v-for="item in tree" :key="item.span.span_id">
              <button type="button" class="node-button" :aria-pressed="item.span.span_id === selectedId"
                :style="{ '--node-depth': Math.min(8, item.depth) }" @click="inspect(item.span.span_id)">
                <span :title="item.span.name">{{
                  toolSpanKinds.has(item.span.kind)
                    ? getToolPresentation(item.span.name).label
                    : evidenceEventLabel(item.span.name)
                }}</span>
                <small>
                  {{ executionState(item.span.status) }}
                  <template v-if="item.span.attempt_index != null"> · 尝试 {{ item.span.attempt_index }}</template>
                  <template v-if="item.span.duration_ms != null"> · {{ Math.round(item.span.duration_ms) }} 毫秒</template>
                </small>
                <small v-if="item.span.parent_missing">父节点缺失</small>
                <small v-else-if="item.span.parent_span_id && !byId.has(item.span.parent_span_id)">父节点待加载</small>
              </button>
            </li>
          </ol>
          <p v-if="loadingSpans" class="evidence-note" role="status">正在读取节点…</p>
          <p v-else-if="!spanError && !tree.length" class="evidence-note">当前没有已提交的节点。</p>
          <p v-if="spanError" class="evidence-error" role="alert">{{ spanError }}</p>
          <button v-if="spanError || nextCursor" type="button" class="evidence-control"
            :disabled="loadingSpans || refreshing" @click="readSpans">{{ spanError ? '重试读取节点' : '加载更多节点' }}</button>
        </section>
        <section v-if="selected" :key="selected.span_id" ref="panel" class="node-inspector"
          aria-label="节点详情" tabindex="-1">
          <h3>
            <ToolIdentity v-if="toolSpanKinds.has(selected.kind)" :name="selected.name" />
            <template v-else>{{ selected.name }}</template>
          </h3>
          <dl class="node-facts">
            <dt>节点类别</dt><dd>{{ selected.kind }} · {{ selected.owner }}</dd>
            <dt>状态</dt><dd>{{ executionState(selected.status) }}</dd>
            <template v-if="selected.task_id != null"><dt>子任务</dt><dd>{{ selected.task_id }}</dd></template>
            <template v-if="selected.logical_request_id"><dt>逻辑请求</dt><dd>{{ selected.logical_request_id }}</dd></template>
            <template v-if="selected.response_presence"><dt>响应状态</dt><dd>{{ executionState(selected.response_presence) }}</dd></template>
            <template v-if="selected.response_id"><dt>响应标识</dt><dd>{{ selected.response_id }}</dd></template>
            <template v-if="selected.error_code"><dt>错误标识</dt><dd>{{ selected.error_code }}</dd></template>
          </dl>
          <EvidencePayload v-if="selected.input_payload_id" :trace-id="execution.trace_id"
            :payload-id="selected.input_payload_id" :label="selected.kind === 'model_attempt' ? '实际模型请求' : '实际输入'" />
          <EvidencePayload v-if="selected.output_payload_id" :trace-id="execution.trace_id"
            :payload-id="selected.output_payload_id" :label="selected.kind === 'model_attempt' ? '原始响应' : '节点输出'" />
          <h4>处理事件</h4>
          <EvidenceEvents :trace-id="execution.trace_id" :span-id="selected.span_id"
            :existing-payloads="[selected.input_payload_id, selected.output_payload_id]" :live-revision="liveRevision" />
        </section>
        <p v-else-if="tree.length" class="evidence-note">选择节点查看实际正文和处理事件。</p>
      </div>
      <EvidenceEvents v-if="timelineOpened" v-show="view === 'timeline'" :trace-id="execution.trace_id"
        :live-revision="liveRevision" />
    </template>
  </section>
</template>

<style scoped>
.execution-evidence { min-width: 0; color: var(--color-text); }
.execution-status {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(8rem, 100%), 1fr));
  gap: var(--space-2);
  margin: 0;
  padding: var(--space-3);
  background: var(--color-surface-hover);
  border-radius: var(--radius-sm);
}
.execution-status dt, .node-facts dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
.execution-status dd { margin: var(--space-1) 0 0; font-weight: 600; }
.evidence-note, .evidence-error { margin-block: var(--space-2); }
.evidence-note { color: var(--color-text-secondary); }
.evidence-error { color: var(--color-danger); overflow-wrap: anywhere; }
.run-metadata { margin-block: var(--space-2); min-width: 0; }
.run-metadata summary { cursor: pointer; color: var(--color-text-secondary); }
.run-metadata dl, .node-facts {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: var(--space-1) var(--space-3);
  margin: var(--space-2) 0;
  overflow-wrap: anywhere;
}
.run-metadata dd, .node-facts dd { margin: 0; min-width: 0; }
.run-metadata code { overflow-wrap: anywhere; }
.clarification-links ul { padding-inline-start: var(--space-4); overflow-wrap: anywhere; }
.clarification-links li { margin-block: var(--space-2); }
.clarification-links time { margin-inline-start: var(--space-2); color: var(--color-text-secondary); }
.evidence-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  border-block-end: 1px solid var(--color-border);
  margin-block: var(--space-3);
}
.evidence-views { display: flex; flex-wrap: wrap; gap: var(--space-2); }
.evidence-control, .view-button {
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  padding: var(--space-1) var(--space-2);
  color: var(--color-primary);
  background: var(--color-surface);
  cursor: pointer;
  overflow-wrap: anywhere;
  max-width: 100%;
}
.evidence-toolbar > .evidence-control { margin-block-end: var(--space-1); }
.view-button { border: 0; border-block-end: 2px solid transparent; border-radius: 0; color: var(--color-text-secondary); }
.view-button[aria-pressed='true'] { border-block-end-color: var(--color-primary); color: var(--color-text); font-weight: 600; }
.evidence-control:hover:not(:disabled), .view-button:hover, .node-button:hover { background: var(--color-surface-hover); }
.evidence-control:disabled { cursor: default; opacity: .55; }
button:focus-visible, summary:focus-visible, .node-inspector:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.node-workspace { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.45fr); gap: var(--space-4); }
.node-navigation, .node-inspector { min-width: 0; }
.node-list {
  margin: 0 0 var(--space-2);
  padding: 0;
  list-style: none;
  max-block-size: min(55vh, 29rem);
  overflow: auto;
  overscroll-behavior: contain;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-sm);
}
.node-list li + li { border-block-start: 1px solid var(--color-border-light); }
.node-button {
  display: grid;
  gap: var(--space-1);
  width: 100%;
  padding: var(--space-2);
  padding-inline-start: calc(var(--space-2) + var(--node-depth) * 0.42rem);
  border: 0;
  background: var(--color-surface);
  color: var(--color-text);
  text-align: start;
  overflow-wrap: anywhere;
  cursor: pointer;
}
.node-button:focus-visible { outline-offset: -2px; }
.node-button[aria-pressed='true'] { background: var(--color-surface-hover); color: var(--color-primary); font-weight: 600; }
.node-button small { color: var(--color-text-secondary); font-size: var(--text-sm); }
.node-inspector h3, .node-inspector h4 { margin: 0 0 var(--space-2); overflow-wrap: anywhere; font-size: var(--text-base); }
.node-inspector h4 { margin-block-start: var(--space-3); }
@container (max-width: 610px) {
  .node-workspace { grid-template-columns: minmax(0, 1fr); gap: var(--space-2); }
  .node-list { max-block-size: 16rem; }
}
</style>
