<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { getReportCalendar, type ReportCalendar, type ReportCalendarDay, type ReportKind } from '@/api/dataCenter'
import { runReview } from '@/api/reviews'
import { useOperationStore } from '@/stores/operation'
import DataCenterHeader from './DataCenterHeader.vue'
import ReportBackfillPanel from './ReportBackfillPanel.vue'
import { fmtFullTime } from './taskFormat'

const props = defineProps<{ kind: ReportKind }>()
const operations = useOperationStore()
const weekdays = ['一', '二', '三', '四', '五', '六', '日']
const labels = {
  generated: '已生成', archived: '已归档', backfilled: '已补全', legacy: '旧版记录', closed: '休市', future: '未到',
  unverified: '待核验', running: '运行中', postponed: '已推迟', failed: '失败',
  skipped: '已跳过', cancelled: '已中断',
}
const coverageReasons: Record<string, string> = {
  missing_dates: '该交易日缺少有效日 K', missing_previous: '缺少上一交易日行情',
  missing_baseline: '前五个交易日缺少日 K 覆盖基数', insufficient_coverage: '该交易日日 K 覆盖未达标',
}
const calendar = ref<ReportCalendar>()
const month = ref<string>()
const selectedDate = ref('')
const loading = ref(false)
const running = ref(false)
const backfillActive = ref(false)
const error = ref('')
const runMessage = ref('')
let request = 0

const brief = computed(() => props.kind === 'brief')
const title = computed(() => brief.value ? '盘前晨报' : '盘后复盘')
const currentMonth = computed(() => month.value ?? calendar.value?.month)
const monthLabel = computed(() => {
  if (!currentMonth.value) return ''
  const [year, value] = currentMonth.value.split('-')
  return `${year} 年 ${Number(value)} 月`
})
const firstWeekday = computed(() => calendar.value
  ? (new Date(`${calendar.value.month}-01T00:00:00Z`).getUTCDay() + 6) % 7 : 0)
const days = computed(() => calendar.value?.days ?? [])
const selected = computed(() => days.value.find(day => day.date === selectedDate.value))
const counts = computed(() => {
  const due = days.value.filter(day => !['closed', 'future', 'unverified', 'pending'].includes(day.status))
  const done = due.filter(day => day.status === (brief.value ? 'generated' : 'archived')).length
  const legacy = due.filter(day => day.status === 'legacy').length
  const backfilled = due.filter(day => day.status === 'backfilled').length
  return { due: due.length, done, legacy, backfilled, open: due.length - done - legacy - backfilled }
})
const viewable = computed(() => selected.value && selected.value.status !== 'unverified'
  && (brief.value || (!isInactive(selected.value) && selected.value.status !== 'pending')))

function dayLabel(status: ReportCalendarDay['status']): string {
  if (status === 'missing') return brief.value ? '未生成' : '未归档'
  if (status === 'pending') return brief.value ? '待生成' : '待收盘'
  return labels[status]
}

function isInactive(day: ReportCalendarDay): boolean {
  return day.status === 'closed' || day.status === 'future'
}

async function load(): Promise<void> {
  const current = ++request
  loading.value = true
  error.value = ''
  try {
    const response = await getReportCalendar(props.kind, month.value)
    if (current !== request) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得报表月历')
    const next = response.data
    calendar.value = next
    if (!next.days?.some(day => day.date === selectedDate.value && !isInactive(day))) {
      selectedDate.value = next.days?.filter(day => !isInactive(day)).pop()?.date ?? ''
    }
  } catch (cause: unknown) {
    if (current === request) error.value = cause instanceof Error ? cause.message : '报表月历读取失败'
  } finally {
    if (current === request) loading.value = false
  }
}

function moveMonth(step: number): void {
  if (!currentMonth.value) return
  const target = new Date(`${currentMonth.value}-01T00:00:00Z`)
  target.setUTCMonth(target.getUTCMonth() + step)
  runMessage.value = ''
  month.value = target.toISOString().slice(0, 7)
}

function selectDay(day: ReportCalendarDay): void {
  selectedDate.value = day.date
  runMessage.value = ''
}

async function backfillReview(): Promise<void> {
  if (!selected.value?.can_run || running.value || backfillActive.value) return
  const target = selected.value.date
  const current = request
  const operation = operations.start(`正在补做 ${target} 的复盘`, 'ui')
  running.value = true
  runMessage.value = ''
  try {
    const response = await runReview(target)
    const result = response.data
    if (response.code !== 200 || result?.trade_date !== target) {
      throw new Error(response.msg || '未取得所选交易日的复盘结果')
    }
    if (result.status === 'unavailable' || result.status === 'waiting') {
      const reason = result.report?.reason
      const coverage = result.report?.coverage
      const message = `${coverageReasons[reason ?? ''] ?? reason ?? '复盘数据未就绪'}${coverage?.count != null ? `（${coverage.count} / ${coverage.baseline} 只）` : ''}`
      throw new Error(message)
    }
    if (result.status !== 'archived' && result.status !== 'preview') throw new Error('所选交易日未完成复盘')
    runMessage.value = result.status === 'archived' ? `${target} 复盘已归档` : `${target} 已有复盘记录`
    operations.complete(operation, runMessage.value)
    if (current === request) await load()
  } catch (cause: unknown) {
    runMessage.value = cause instanceof Error ? cause.message : '补做复盘失败'
    operations.fail(operation, runMessage.value)
  } finally {
    running.value = false
  }
}

watch(month, () => void load(), { immediate: true })
onBeforeUnmount(() => { ++request })
</script>

<template>
  <DataCenterHeader :title="title" :description="brief
    ? '按交易日核对盘前晨报，历史日期可查看盘前行情回算。'
    : '按交易日核对归档，收盘后可查看已核验内容或补做缺档。'">
    <button type="button" class="dataset-action report-refresh" :disabled="loading || running" @click="load">刷新</button>
  </DataCenterHeader>

  <ReportBackfillPanel :kind="kind" :latest="calendar?.last_backfill" :busy="running"
                       @updated="load" @active="backfillActive = $event" />

  <div class="report-board">
    <section class="report-month" :aria-label="`${title}月历`" :aria-busy="loading">
      <div class="month-heading">
        <h2>交易日月历</h2>
        <div v-if="currentMonth && calendar" class="month-controls" aria-label="报表月历换月">
          <button type="button" aria-label="上月" :disabled="loading || running" @click="moveMonth(-1)">上月</button>
          <span>{{ monthLabel }}</span>
          <button type="button" aria-label="下月" :disabled="loading || running || currentMonth >= calendar.today.slice(0, 7)"
                  @click="moveMonth(1)">下月</button>
        </div>
      </div>
      <p v-if="error" class="calendar-error" role="alert">{{ error }}</p>
      <p v-else-if="loading && (!calendar || calendar.month !== currentMonth)" class="calendar-note">正在读取月历…</p>
      <template v-else-if="calendar && days.length">
        <dl class="month-counts" aria-label="本月报表覆盖">
          <div><dt>{{ brief ? '应生成' : '应复盘' }}</dt><dd>{{ counts.due }} 天</dd></div>
          <div><dt>{{ brief ? '已生成' : '已归档' }}</dt><dd>{{ counts.done }} 天</dd></div>
          <div v-if="counts.legacy"><dt>旧版记录</dt><dd>{{ counts.legacy }} 天</dd></div>
          <div v-if="counts.backfilled"><dt>已补全</dt><dd>{{ counts.backfilled }} 天</dd></div>
          <div><dt>未完成</dt><dd>{{ counts.open }} 天</dd></div>
        </dl>
        <div class="weekdays" aria-hidden="true"><span v-for="day in weekdays" :key="day">{{ day }}</span></div>
        <div class="day-grid">
          <span v-for="blank in firstWeekday" :key="`blank-${blank}`" aria-hidden="true"></span>
          <button v-for="day in days" :key="day.date" class="report-day" type="button"
                  :data-state="day.status" :disabled="loading || running || isInactive(day)"
                  :aria-label="`${day.date}，${dayLabel(day.status)}`" :aria-pressed="day.date === selectedDate"
                  :aria-current="day.date === calendar.today ? 'date' : undefined" @click="selectDay(day)">
            <span>{{ Number(day.date.slice(-2)) }}<small v-if="day.date === calendar.today" class="today">今</small></span>
            <small>{{ dayLabel(day.status) }}</small>
          </button>
        </div>
      </template>
      <p v-else class="calendar-note">本月暂无可显示的日期。</p>
    </section>

    <section class="report-detail" aria-label="所选交易日">
      <template v-if="selected && !error && calendar?.month === currentMonth">
        <div class="date-heading" role="status">
          <h2><time :datetime="selected.date">{{ selected.date }}</time></h2>
          <span :data-state="selected.status">{{ dayLabel(selected.status) }}</span>
        </div>
        <p v-if="selected.reason">上次执行 · {{ selected.reason }}</p>
        <p v-else-if="selected.status === 'unverified'">交易日历未覆盖这一天，暂无法判断是否缺报。</p>
        <p v-else-if="selected.status === 'legacy'">{{ brief
          ? '该日留有旧版晨报任务记录。'
          : '该日留有旧版复盘记录，可查看已保存的内容。' }}</p>
        <p v-if="selected.market_as_of">行情截至 {{ selected.market_as_of }}</p>
        <p v-if="selected.finished_at">任务结束于 {{ fmtFullTime(selected.finished_at) }}</p>
        <div class="report-actions">
          <button v-if="selected.can_run" type="button" class="report-run" :disabled="loading || running || backfillActive" @click="backfillReview">
            {{ running ? '正在补做…' : '补做复盘' }}
          </button>
          <RouterLink v-if="viewable" :to="{ path: `/${kind}`, query: { date: selected.date } }">
            {{ brief ? '打开当日晨报页' : '查看当日复盘' }}
          </RouterLink>
        </div>
        <progress v-if="running" aria-label="正在补做所选交易日的复盘"></progress>
        <p v-if="runMessage" role="status">{{ runMessage }}</p>
      </template>
    </section>
  </div>
</template>

<style scoped>
.report-board {
  display: grid;
  grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr);
  min-block-size: 0;
  overflow: auto;
  overscroll-behavior: contain;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface);
}
.report-month, .report-detail { padding: var(--space-4); }
.report-detail { border-inline-start: 1px solid var(--color-border-light); overflow-wrap: anywhere; }
.report-detail:empty { display: none; }
.month-heading, .month-controls, .month-counts, .date-heading, .report-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2) var(--space-3);
}
.month-heading { justify-content: space-between; }
.month-heading h2, .date-heading h2 { font-size: var(--text-lg); }
.month-controls, .month-counts, .report-day, .date-heading { font-variant-numeric: tabular-nums; }
.month-controls button, .report-run {
  min-block-size: 34px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  color: var(--color-text);
  background: var(--color-surface);
}
.month-controls button:not(:disabled):hover { background: var(--color-surface-hover); }
.month-controls button:disabled { opacity: .55; }
.month-counts, .calendar-note, .calendar-error, .report-detail p { margin-block-start: var(--space-3); }
.month-counts, .calendar-note, .weekdays, .report-detail p { color: var(--color-text-secondary); }
.month-counts div { display: flex; align-items: baseline; gap: var(--space-1); }
.month-counts dd { color: var(--color-text); font-weight: 650; }
.month-counts, .month-controls, .calendar-note, .calendar-error, .report-detail p { font-size: var(--text-sm); }
.calendar-error { color: var(--color-danger); }
.weekdays, .day-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: var(--space-1); }
.weekdays { margin-block: var(--space-3) var(--space-2); text-align: center; font-size: var(--text-sm); }
.report-day {
  display: grid;
  align-content: center;
  gap: 2px;
  min-inline-size: 0;
  min-block-size: 54px;
  padding: var(--space-1) 1px;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-sm);
  background: var(--color-surface);
  color: var(--color-text);
  line-height: 1.3;
}
.report-day small { font-size: var(--text-xs); color: var(--color-text-secondary); }
.report-day .today { margin-inline-start: 2px; color: var(--color-primary-hover); }
.report-day:is([data-state='generated'], [data-state='archived'], [data-state='backfilled']) { background: var(--color-down-bg); }
:is([data-state='generated'], [data-state='archived'], [data-state='backfilled']) small,
.date-heading :is([data-state='generated'], [data-state='archived'], [data-state='backfilled']) {
  color: var(--color-down);
}
.report-day:is([data-state='future'], [data-state='closed']) { color: var(--color-text-muted); background: var(--color-surface-hover); }
:is([data-state='missing'], [data-state='postponed']) small, .date-heading :is([data-state='missing'], [data-state='postponed']) {
  color: var(--color-warning);
}
[data-state='failed'] small, .date-heading [data-state='failed'] { color: var(--color-danger); }
.report-day[aria-pressed='true'] { border-color: var(--color-primary-hover); box-shadow: inset 0 0 0 1px var(--color-primary-hover); }
.report-day:not(:disabled):hover { border-color: var(--color-primary-hover); }
button:focus-visible, a:focus-visible { outline: 2px solid var(--color-primary-hover); outline-offset: 1px; }
.date-heading span { color: var(--color-text-secondary); font-size: var(--text-sm); font-weight: 600; }
.report-actions, .report-detail progress { margin-block-start: var(--space-3); }
.report-actions a { color: var(--color-primary-hover); text-underline-offset: 3px; }
.report-run { background: var(--color-primary-hover); border-color: var(--color-primary-hover); color: var(--color-surface); }
.report-run:not(:disabled):hover { background: var(--color-primary-active); }
.report-run:disabled { opacity: .6; }
.report-detail progress { max-inline-size: 100%; accent-color: var(--color-primary-hover); }
@container (max-width: 760px) {
  .report-board { grid-template-columns: minmax(0, 1fr); }
  .report-detail { border-inline-start: 0; border-block-start: 1px solid var(--color-border-light); }
}
@container (max-width: 430px) {
  .report-month, .report-detail { padding: var(--space-2); }
}
</style>
