<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { executionError, listExecutions, type ExecutionSummary } from '@/api/observability'
import { evidenceTime, executionState } from '@/utils/executionEvidence'

const emit = defineEmits<{ select: [traceId: string] }>()
const items = ref<ExecutionSummary[]>([])
const next = ref<string | null>(null)
const loading = ref(false)
const loaded = ref(false)
const error = ref('')
let request: AbortController | undefined

const entrypoints: Record<string, string> = {
  'chat.web': '网页对话', 'chat.feishu': '飞书对话',
  'plan.preview': '计划预览', 'plan.confirm': '计划确认',
  'news.analyze': '新闻精析', 'signal.review': '信号评审', 'review.run': '盘后复盘',
  'task.tdx_file_check': '通达信文件检测', 'task.tdx_import': '通达信日线导入', 'task.tdx_minute': '通达信分钟任务',
}

async function load(append = false) {
  if (loading.value) return
  const controller = new AbortController()
  request = controller
  loading.value = true
  error.value = ''
  try {
    const page = await listExecutions({ limit: 20, cursor: append ? next.value ?? undefined : undefined }, controller.signal)
    if (controller.signal.aborted) return
    items.value = append ? [...items.value, ...page.items] : page.items
    next.value = page.next_cursor
    loaded.value = true
  } catch (cause: unknown) {
    if (!controller.signal.aborted) error.value = executionError(cause, '执行记录读取失败')
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}

function onToggle(event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open && !loaded.value && !error.value) void load()
}

onBeforeUnmount(() => request?.abort())
</script>

<template>
  <details class="execution-index" @toggle="onToggle">
    <summary>执行证据记录</summary>
    <div class="execution-items" :aria-busy="loading">
      <button v-if="loaded" type="button" class="index-action" :disabled="loading" @click="load()">刷新记录</button>
      <p v-if="error" role="alert" class="index-error">
        {{ error }} <button type="button" class="index-action" @click="load()">重试</button>
      </p>
      <ol v-if="items.length">
        <li v-for="item in items" :key="item.trace_id">
          <button type="button" class="run-entry" @click="emit('select', item.trace_id)">
            <strong>{{ entrypoints[item.entrypoint] || item.entrypoint }}</strong>
            <time :datetime="item.started_at">{{ evidenceTime(item.started_at) }}</time>
            <span>{{ executionState(item.status) }} · {{ executionState(item.outcome) }}</span>
            <span>证据 {{ executionState(item.evidence_state) }}</span>
          </button>
        </li>
      </ol>
      <p v-if="loading" role="status">正在读取执行记录…</p>
      <p v-else-if="loaded && !items.length">当前没有已归档的执行记录。</p>
      <button v-if="next" type="button" class="index-action" :disabled="loading" @click="load(true)">加载更多记录</button>
    </div>
  </details>
</template>

<style scoped>
.execution-index {
  min-width: 0;
  border: 1px solid var(--color-border);
  background: var(--color-surface);
  border-radius: var(--radius-md);
}
.execution-index > summary {
  padding: var(--space-3) var(--space-4);
  font-weight: 600;
  cursor: pointer;
}
.execution-items { padding: 0 var(--space-4) var(--space-3); }
.execution-items ol { padding: 0; margin: var(--space-2) 0; list-style: none; }
.execution-items li { border-block-start: 1px solid var(--color-border-light); }
.execution-items p { color: var(--color-text-secondary); }
.execution-items .index-error { color: var(--color-danger); }
.run-entry {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-2) var(--space-4);
  padding: var(--space-2);
  width: 100%;
  text-align: start;
  border: 0;
  background: transparent;
  color: var(--color-text);
  cursor: pointer;
  overflow-wrap: anywhere;
}
.run-entry time, .run-entry span { color: var(--color-text-secondary); font-size: var(--text-sm); }
.run-entry time { font-variant-numeric: tabular-nums; }
.index-action {
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  padding: var(--space-1) var(--space-2);
  color: var(--color-primary);
  background: var(--color-surface);
  cursor: pointer;
}
.run-entry:hover, .index-action:hover:not(:disabled) { background: var(--color-surface-hover); }
.index-action:disabled { opacity: .55; cursor: default; }
.run-entry:focus-visible, .index-action:focus-visible, summary:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: -2px;
}
</style>
