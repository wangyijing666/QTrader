<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { getTaskState, stopTask, triggerTask } from '@/api/tasks'
import type { ReportBackfillHistory, ReportKind } from '@/api/dataCenter'
import type { TaskItem } from '@/types'
import CollectionProgressPanel from './CollectionProgressPanel.vue'

const props = defineProps<{ kind: ReportKind; latest?: ReportBackfillHistory | null; busy: boolean }>()
const emit = defineEmits<{ updated: []; active: [running: boolean] }>()
const key = 'report_backfill'
const task = ref<TaskItem>()
const checking = ref(true)
const sending = ref(false)
const pendingStatus = ref(false)
const commandError = ref('')
const statusError = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let request = 0
let disposed = false

const scopeKind = (state?: TaskItem): ReportKind | undefined => {
  const scope = state?.scope
  return scope && 'report_kind' in scope ? scope.report_kind : undefined
}
const activeKind = computed(() => scopeKind(task.value))
const activeTitle = computed(() => activeKind.value === 'brief' ? '盘前晨报' : '盘后复盘')
const progress = computed(() => task.value?.collection_progress)
const latestResult = computed(() => props.latest?.result)
const statusLabels = { filled: '已补全', skipped: '已有记录', unavailable: '数据未就绪', failed: '失败' }
const latestLabel = computed(() => {
  if (props.latest?.status === 'cancelled') return '本次补全已停止'
  if (props.latest?.status === 'failed') return '本次补全有未完成项'
  return latestResult.value?.total === 0 ? '近 30 天没有待补日期' : '本次补全已完成'
})

async function refreshStatus(): Promise<void> {
  if (disposed) return
  clearTimeout(timer)
  const current = ++request
  try {
    const response = await getTaskState(key)
    if (current !== request) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得补全任务状态')
    const before = task.value
    const next = response.data
    task.value = next
    statusError.value = ''
    emit('active', next.running)
    if ((pendingStatus.value && !next.running)
      || (before?.running && scopeKind(before) === props.kind
        && (!next.running || before.collection_progress?.done !== next.collection_progress?.done))) {
      emit('updated')
    }
    pendingStatus.value = false
  } catch (cause: unknown) {
    if (current === request) statusError.value = cause instanceof Error ? cause.message : '补全状态读取失败'
  } finally {
    if (current === request) {
      checking.value = false
      if (task.value?.running || pendingStatus.value) timer = setTimeout(() => void refreshStatus(), 2500)
    }
  }
}

async function control(action: 'start' | 'stop'): Promise<void> {
  sending.value = true
  commandError.value = ''
  try {
    if (action === 'start') {
      const response = await triggerTask(key, { scope: { report_kind: props.kind } })
      if (response.code !== 200 || !response.data ||
        (!response.data.triggered && response.data.reason !== 'running')) {
        throw new Error(response.msg || '启动补全失败')
      }
    } else {
      const response = await stopTask(key)
      if (response.code !== 200 || !response.data) throw new Error(response.msg || '请求停止失败')
    }
    pendingStatus.value = true
    await refreshStatus()
  } catch (cause: unknown) {
    commandError.value = cause instanceof Error ? cause.message : '补全操作失败'
  } finally {
    sending.value = false
  }
}

onMounted(() => void refreshStatus())
onBeforeUnmount(() => {
  disposed = true
  ++request
  clearTimeout(timer)
})
</script>

<template>
  <section class="report-backfill" aria-label="补全近 30 天报表">
    <div class="backfill-toolbar">
      <button type="button" class="report-backfill-start"
              :disabled="checking || sending || pendingStatus || task?.running || busy" @click="control('start')">补全近 30 天</button>
      <span>{{ kind === 'brief' ? '仅补齐已到期交易日缺少的行情快照。' : '仅处理这段时间内已到期且缺报的交易日。' }}</span>
      <button v-if="task?.running && activeKind === kind" type="button"
              :disabled="sending || task.cancel_requested" @click="control('stop')">
        {{ task.cancel_requested ? '正在停止…' : '停止补全' }}
      </button>
    </div>
    <p v-if="commandError || statusError" class="backfill-error" role="alert">{{ commandError || statusError }}</p>
    <div v-if="task?.running" class="backfill-progress">
      <p role="status">{{ activeTitle }} · {{ progress?.phase ?? '正在读取补全范围' }}
        <template v-if="progress?.current"> · {{ progress.current }}</template>
      </p>
      <CollectionProgressPanel compact label="近 30 天报表补全进度" :progress="progress" />
      <p class="backfill-meta">
        <span v-if="progress?.batch">{{ progress.batch }}</span>
        <span v-for="(metric, name) in progress?.metrics" :key="name">{{ name }} {{ metric[0] }} {{ metric[1] }}</span>
      </p>
    </div>
    <div v-else-if="latest" class="backfill-result">
      <p role="status">{{ latestLabel }}<template v-if="latest.error"> · {{ latest.error }}</template></p>
      <p v-if="latestResult?.start_date" class="backfill-meta">
        <span>{{ latestResult.start_date }} 至 {{ latestResult.end_date }}</span>
        <span v-if="latestResult.total">已补全 {{ latestResult.filled }} 天</span>
        <span v-if="latestResult.skipped">已有记录 {{ latestResult.skipped }} 天</span>
      </p>
      <details v-if="Object.keys(latestResult?.day_results ?? {}).length">
        <summary>逐日结果</summary>
        <ul>
          <li v-for="(day, date) in latestResult?.day_results" :key="date">
            <time :datetime="String(date)">{{ date }}</time> · {{ statusLabels[day.status] }}
            <template v-if="day.reason"> · {{ day.reason }}</template>
          </li>
        </ul>
      </details>
    </div>
  </section>
</template>

<style scoped>
.report-backfill {
  flex: none;
  margin-block-end: var(--space-3);
  padding: var(--space-2) var(--space-4);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface);
  font-size: var(--text-sm);
}
.backfill-toolbar, .backfill-meta { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-2) var(--space-3); }
.backfill-toolbar span, .backfill-meta { color: var(--color-text-secondary); }
.backfill-toolbar button {
  min-block-size: 34px;
  padding: var(--space-1) var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  color: var(--color-text);
  background: var(--color-surface);
}
.backfill-toolbar .report-backfill-start { border-color: var(--color-primary-hover); background: var(--color-primary-hover); color: white; }
.report-backfill-start:not(:disabled):hover { background: var(--color-primary-active); }
.backfill-toolbar button:disabled { opacity: .55; }
.backfill-toolbar button:focus-visible, summary:focus-visible { outline: 2px solid var(--color-primary-hover); outline-offset: 1px; }
.backfill-progress, .backfill-result, .backfill-error { margin-block-start: var(--space-2); }
.backfill-meta, details { margin-block-start: var(--space-1); }
.backfill-error { color: var(--color-danger); }
details ul { max-block-size: 9rem; overflow: auto; margin-block: var(--space-1); padding-inline-start: var(--space-4); }
</style>
