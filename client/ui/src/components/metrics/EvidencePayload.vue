<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { executionError, getExecutionPayload, type ExecutionPayload } from '@/api/observability'

const props = defineProps<{
  traceId: string
  payloadId: string
  label: string
  expired?: boolean
}>()

const chunk = ref<ExecutionPayload | null>(null)
const loading = ref(false)
const error = ref('')
let request: AbortController | undefined
let requestedIndex = 0
const integer = new Intl.NumberFormat('zh-CN')

/** 展开时只取当前块，切换执行时取消尚未完成的请求。 */
async function readChunk(index: number) {
  if (loading.value || props.expired) return
  requestedIndex = index
  const controller = new AbortController()
  request = controller
  loading.value = true
  error.value = ''
  try {
    const data = await getExecutionPayload(props.traceId, props.payloadId, index, controller.signal)
    if (!controller.signal.aborted) chunk.value = data
  } catch (cause: unknown) {
    if (!controller.signal.aborted) error.value = executionError(cause, '正文读取失败')
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}

function onToggle(event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open && !chunk.value && !error.value) void readChunk(0)
}

onBeforeUnmount(() => request?.abort())
</script>

<template>
  <details class="payload-details" @toggle="onToggle">
    <summary>
      {{ label }}
      <span v-if="expired" class="payload-annotation">已过期</span>
    </summary>
    <div class="payload-content" :aria-busy="loading">
      <p v-if="expired" class="payload-annotation">正文已过期。</p>
      <p v-if="loading" class="payload-annotation" role="status">正在读取正文…</p>
      <p v-if="error" class="payload-error" role="alert">
        {{ error }} <button type="button" class="payload-action" @click="readChunk(requestedIndex)">重试</button>
      </p>
      <template v-if="chunk">
        <p class="payload-annotation">
          {{ integer.format(chunk.stored_bytes) }} 字节
          <span v-if="chunk.redacted"> · 已脱敏</span>
          <span v-if="!chunk.capture_complete"> · 采集不完整</span>
          <span v-if="chunk.producer_complete === false"> · 生产者返回不完整</span>
        </p>
        <p v-if="chunk.source_trace_id" class="payload-annotation source-id">来源执行 {{ chunk.source_trace_id }}</p>
        <pre v-if="chunk.text" class="payload-body" tabindex="0" :aria-label="label">{{ chunk.text }}</pre>
        <p v-else class="payload-annotation">这个正文块为空。</p>
        <nav v-if="chunk.chunk_count > 1" class="chunk-controls" aria-label="正文章节">
          <button type="button" class="payload-action" :disabled="loading || chunk.chunk_index === 0"
            @click="readChunk(chunk.chunk_index - 1)">上一块</button>
          <span role="status">第 {{ chunk.chunk_index + 1 }} / {{ chunk.chunk_count }} 块</span>
          <button type="button" class="payload-action" :disabled="loading || chunk.next_chunk === null"
            @click="chunk.next_chunk !== null && readChunk(chunk.next_chunk)">下一块</button>
        </nav>
        <details class="payload-identity">
          <summary>正文校验信息</summary>
          <dl>
            <dt>已归档实体</dt><dd>{{ chunk.format }} · {{ integer.format(chunk.original_bytes) }} 字节</dd>
            <dt>正文 SHA-256</dt><dd>{{ chunk.sha256 }}</dd>
            <template v-if="chunk.source_payload_id"><dt>来源正文</dt><dd>{{ chunk.source_payload_id }}</dd></template>
          </dl>
        </details>
      </template>
    </div>
  </details>
</template>

<style scoped>
.payload-details {
  min-width: 0;
  border-block-end: 1px solid var(--color-border-light);
}
.payload-details > summary {
  padding-block: var(--space-2);
  font-weight: 600;
  cursor: pointer;
}
.payload-details > summary:focus-visible,
.payload-action:focus-visible,
.payload-body:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}
.payload-content { padding-block-end: var(--space-2); }
.payload-annotation, .payload-error { margin: 0 0 var(--space-2); }
.payload-annotation { color: var(--color-text-secondary); font-size: var(--text-sm); }
.payload-error { color: var(--color-danger); }
.source-id, dd { overflow-wrap: anywhere; }
.payload-body {
  padding: var(--space-3);
  margin: 0 0 var(--space-2);
  max-block-size: min(45vh, 27rem);
  overflow: auto;
  overscroll-behavior: contain;
  background: var(--color-surface-hover);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-sm);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: var(--text-sm);
  line-height: 1.55;
}
.chunk-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
  margin-block: var(--space-2);
  font-size: var(--text-sm);
}
.payload-action {
  color: var(--color-primary);
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  padding: var(--space-1) var(--space-2);
  cursor: pointer;
}
.payload-action:hover:not(:disabled) { background: var(--color-surface-hover); }
.payload-action:disabled { cursor: default; opacity: .55; }
.payload-identity { color: var(--color-text-secondary); font-size: var(--text-sm); }
.payload-identity summary { cursor: pointer; }
.payload-identity dl { margin-block: var(--space-2); }
.payload-identity dt { font-weight: 600; }
.payload-identity dd { margin: 0 0 var(--space-1); }
</style>
