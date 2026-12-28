<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { executionError, getExecutionEvents, type ExecutionEvent } from '@/api/observability'
import {
  conclusionToolBudgetId, evidenceEventLabel, evidencePayloadId, evidenceTime, modelToolSources,
} from '@/utils/executionEvidence'
import EvidencePayload from './EvidencePayload.vue'
import ToolIdentity from './ToolIdentity.vue'

const props = defineProps<{
  traceId: string
  spanId?: string
  existingPayloads?: Array<string | null>
  liveRevision?: number
}>()

const items = ref<ExecutionEvent[]>([])
const next = ref<number | null>(0)
const loading = ref(false)
let refreshing = false
const error = ref('')
const openedSources = ref(new Set<string>())
const entries = computed(() => items.value.map((event) => ({
  event,
  sources: modelToolSources(event.data),
  rawToolId: event.event_type === 'tool.framework.delivery' ? evidencePayloadId(event.data?.raw_tool_payload_id) : null,
  conclusionBudgetId: conclusionToolBudgetId(event.data),
})))
let request: AbortController

async function loadPage(live = false) {
  const cursor = live ? (items.value[items.value.length - 1]?.seq ?? 0) : next.value
  if (loading.value || refreshing || cursor === null) return
  const controller = request
  if (live) refreshing = true
  else loading.value = true
  try {
    const page = await getExecutionEvents(props.traceId, cursor, props.spanId, controller.signal)
    if (controller.signal.aborted) return
    error.value = ''
    items.value = [...items.value, ...page.items]
    next.value = page.next_after_seq
  } catch (cause: unknown) {
    if (!controller.signal.aborted) error.value = executionError(cause, '事件读取失败')
  } finally {
    if (!controller.signal.aborted) {
      loading.value = false
      refreshing = false
    }
  }
}

function openSources(id: string, event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open) openedSources.value.add(id)
}

watch(() => [props.traceId, props.spanId], (_value, _previous, onCleanup) => {
  const controller = new AbortController()
  request = controller
  onCleanup(() => controller.abort())
  items.value = []
  openedSources.value.clear()
  next.value = 0
  loading.value = false
  refreshing = false
  void loadPage()
}, { immediate: true })

watch(() => props.liveRevision, () => {
  if (next.value === null) void loadPage(true)
})
</script>

<template>
  <section class="evidence-events" :aria-label="spanId ? '节点事件' : '执行时间线'" :aria-busy="loading">
    <ol v-if="items.length" class="event-list">
      <li v-for="{ event: entry, sources, rawToolId, conclusionBudgetId } in entries" :key="entry.event_id"
        class="event-item">
        <time :datetime="entry.occurred_at">{{ evidenceTime(entry.occurred_at) }}</time>
        <div class="event-content">
          <div class="event-name">{{ evidenceEventLabel(entry.event_type) }}</div>
          <details v-if="sources.length" class="event-metadata tool-sources"
            @toggle="openSources(entry.event_id, $event)">
            <summary>工具结果来源</summary>
            <ul v-if="openedSources.has(entry.event_id)" class="tool-source-list">
              <li v-for="source in sources" :key="source.actionId">
                <ToolIdentity :name="source.name === '工具调用' ? null : source.name" />
                <span v-if="source.reused"> · 缓存复用</span>
                <ul v-if="source.positions.length" class="tool-positions" aria-label="实际请求位置">
                  <li v-for="position in source.positions" :key="position.location">
                    <code>{{ position.location }}</code>
                    <span v-if="position.note"> · {{ position.note }}</span>
                  </li>
                </ul>
                <p v-else-if="source.omission">{{ source.omission }}</p>
                <EvidencePayload v-if="source.rawPayloadId" :trace-id="traceId" :payload-id="source.rawPayloadId"
                  label="工具原始返回" />
                <EvidencePayload v-if="source.deliveryPayloadId" :trace-id="traceId"
                  :payload-id="source.deliveryPayloadId" label="框架交付和裁剪记录" />
              </li>
            </ul>
          </details>
          <EvidencePayload v-if="rawToolId && !existingPayloads?.includes(rawToolId)" :trace-id="traceId"
            :payload-id="rawToolId" label="工具原始返回" />
          <EvidencePayload v-if="conclusionBudgetId" :trace-id="traceId" :payload-id="conclusionBudgetId"
            label="收尾工具材料的字符预算" />
          <details v-if="entry.data && Object.keys(entry.data).length" class="event-metadata">
            <summary>记录字段</summary>
            <pre>{{ JSON.stringify(entry.data, null, 2) }}</pre>
          </details>
          <EvidencePayload
            v-if="entry.payload_id && !existingPayloads?.includes(entry.payload_id)"
            :key="entry.payload_id" :trace-id="traceId" :payload-id="entry.payload_id"
            :label="entry.payload_label || '查看关联正文'" :expired="!!entry.expired_at"
          />
        </div>
      </li>
    </ol>
    <p v-if="loading" class="event-note" role="status">正在读取事件…</p>
    <p v-else-if="!error && !items.length" class="event-note">当前没有已提交的事件。</p>
    <p v-if="error" class="event-error" role="alert">{{ error }}</p>
    <button v-if="error || (next !== null && items.length)" type="button" class="event-action"
      :disabled="loading" @click="loadPage(next === null)">{{ error ? '重试读取事件' : '加载更多事件' }}</button>
  </section>
</template>

<style scoped>
.evidence-events { min-width: 0; }
.event-list { margin: 0; padding: 0; list-style: none; }
.event-item {
  display: grid;
  grid-template-columns: minmax(75px, 7rem) minmax(0, 1fr);
  border-block-end: 1px solid var(--color-border-light);
  gap: var(--space-2);
  padding-block: var(--space-2);
}
.event-item time {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  font-variant-numeric: tabular-nums;
}
.event-content { min-width: 0; overflow-wrap: anywhere; }
.event-name { font-weight: 600; }
.event-metadata { margin-block-start: var(--space-1); font-size: var(--text-sm); color: var(--color-text-secondary); }
.event-metadata summary { cursor: pointer; }
.event-metadata pre {
  margin: var(--space-1) 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.tool-source-list {
  list-style: none;
  margin: var(--space-1) 0 0;
  padding: 0;
}
.tool-source-list > li { padding-block: var(--space-2); }
.tool-source-list > li + li { border-block-start: 1px solid var(--color-border-light); }
.tool-positions { margin-block: var(--space-1); padding-inline-start: var(--space-4); }
.event-note, .event-error { margin-block: var(--space-2); }
.event-note { color: var(--color-text-secondary); }
.event-error { color: var(--color-danger); }
.event-action {
  margin-block: var(--space-2);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  padding: var(--space-1) var(--space-2);
  color: var(--color-primary);
  background: var(--color-surface);
  cursor: pointer;
}
.event-action:focus-visible, summary:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.event-action:hover:not(:disabled) { background: var(--color-surface-hover); }
.event-action:disabled { opacity: .55; cursor: default; }
@container (max-width: 520px) {
  .event-item { grid-template-columns: minmax(0, 1fr); gap: 0; }
}
</style>
