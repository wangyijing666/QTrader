<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import {
  getSectorRotationDates, sectorRotationError,
  type RotationGroup, type RotationWindow, type SectorRotationCalendar, type SectorRotationDay, type SectorRotationWindowDiagnostics,
} from '@/api/sectorRotation'
import { getTaskState, stopTask, triggerTask } from '@/api/tasks'
import type { TaskItem } from '@/types'
import CollectionProgressPanel from './CollectionProgressPanel.vue'
import DataCenterHeader from './DataCenterHeader.vue'

const key = 'sector_rotation_backfill'
const weekdays = ['一', '二', '三', '四', '五', '六', '日']
const dayLabels = {
  ready: '已归档', partial: '部分归档', missing: '缺少归档', pending: '等待归档', blocked: '数据未就绪', non_trading: '休市',
}
const windowLabels = { ready: '可用', partial: '部分可用', unavailable: '暂不可用' }
const outcomeLabels: Record<string, string> = { ready: '已归档', partial: '部分归档', unavailable: '数据未就绪', failed: '失败' }

const route = useRoute()
const router = useRouter()
const calendar = ref<SectorRotationCalendar>()
const task = ref<TaskItem>()
const loadingCalendar = ref(false)
const checkingTask = ref(true)
const pendingStatus = ref(false)
const sending = ref(false)
const calendarError = ref('')
const statusError = ref('')
const commandError = ref('')
let calendarRequest = 0
let taskRequest = 0
let timer: ReturnType<typeof setTimeout> | undefined
let disposed = false

const requestedDate = computed(() => typeof route.query.date === 'string' ? route.query.date : undefined)
const group = computed<RotationGroup>(() => route.query.group === 'concept' ? 'concept' : 'industry')
const fundFlow = computed(() => route.query.metric === 'fund_flow')
const intraday = computed(() => route.query.metric === 'intraday')
const archiveMetric = computed(() => intraday.value ? 'intraday' : fundFlow.value ? 'fund_flow' : 'return')
const groupLabel = computed(() => group.value === 'concept' ? '重点概念' : '行业')
const month = computed(() => {
  if (typeof route.query.month === 'string') return route.query.month
  return requestedDate.value?.slice(0, 7)
})
const currentMonth = computed(() => month.value ?? calendar.value?.month)
const days = computed(() => group.value === calendar.value?.group && currentMonth.value === calendar.value.month
  && archiveMetric.value === (calendar.value.metric ?? 'return') ? calendar.value.days : [])
const selected = computed(() => {
  if (requestedDate.value) return days.value.find(day => day.date === requestedDate.value)
  return days.value.filter(day => day.status !== 'non_trading' && day.date <= (calendar.value?.today ?? '')).pop()
})
const windowDetails = computed(() => (selected.value?.windows ?? []).map(item => ({
  ...item, diagnosticLines: diagnosticLines(item.diagnostics),
})))
const pendingDays = computed(() => days.value.filter(day => day.can_backfill).length)
const completeDays = computed(() => days.value.filter(day => day.status === 'ready').length)
const partialDays = computed(() => days.value.filter(day => day.status === 'partial').length)
const blockedDays = computed(() => days.value.filter(day => day.status === 'blocked').length)
const firstWeekday = computed(() => currentMonth.value ? (new Date(`${currentMonth.value}-01T00:00:00Z`).getUTCDay() + 6) % 7 : 0)
const progress = computed(() => task.value?.collection_progress)
const lastResult = computed(() => task.value?.last_result)
const refreshTarget = computed(() => task.value?.target_date)
const lastResultMatches = computed(() => (lastResult.value?.group ?? 'industry') === group.value
  && fundFlow.value === (lastResult.value?.metric === 'fund_flow'))
const lastDays = computed(() => Object.entries<{ status: string; reason?: string }>(lastResult.value?.day_results ?? {}))
const isWorking = computed(() => task.value?.running || pendingStatus.value)
const canStart = computed(() => !checkingTask.value && !statusError.value && !sending.value && !isWorking.value)
const canRefreshDay = computed(() => canStart.value && !loadingCalendar.value && !calendarError.value
  && selected.value && selected.value.status !== 'non_trading' && selected.value.date <= (calendar.value?.today ?? ''))
const showLastResult = computed(() => lastResultMatches.value && (task.value?.last_run_at || lastResult.value || task.value?.last_error))
const lastDayOutcome = computed(() => refreshTarget.value ? lastResult.value?.day_results?.[refreshTarget.value] : undefined)
const lastReason = computed(() => lastDayOutcome.value?.reason || task.value?.last_error || lastResult.value?.reason)
const lastLabel = computed(() => {
  if (refreshTarget.value) {
    if (task.value?.cancelled || lastResult.value?.cancelled) return '所选日刷新已停止'
    if (lastResult.value?.postponed) return '所选日暂未就绪'
    if (task.value?.last_error || lastResult.value?.failed) return '所选日刷新失败'
    if (lastDayOutcome.value?.status === 'partial') return '所选日部分归档'
    if (lastDayOutcome.value?.status === 'ready') return lastDayOutcome.value.archived ? '所选日归档已更新' : '所选日已有归档'
    return '所选日刷新已结束'
  }
  if (task.value?.cancelled || lastResult.value?.cancelled) return '上次补全已停止'
  if (task.value?.last_error || lastResult.value?.failed) return '上次补全有失败日期'
  if (lastResult.value?.postponed) return '上次补全待数据就绪'
  if (lastResult.value?.total === 0) return '上次扫描无待补日期'
  if (lastResult.value?.partial || lastResult.value?.blocked) return '上次补全有未完成日期'
  return '上次补全已结束'
})

async function loadCalendar(): Promise<void> {
  const current = ++calendarRequest
  const requestedGroup = group.value
  const metric = archiveMetric.value
  loadingCalendar.value = true
  calendarError.value = ''
  try {
    const response = await (metric === 'return' ? getSectorRotationDates(month.value, requestedGroup)
      : getSectorRotationDates(month.value, requestedGroup, metric))
    if (current !== calendarRequest) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得板块轮动月历')
    if (response.data.group !== requestedGroup) throw new Error('月历返回的板块类别与请求不一致。')
    if (metric !== (response.data.metric ?? 'return')) throw new Error('月历返回的归档指标与请求不一致。')
    calendar.value = response.data
  } catch (cause: unknown) {
    if (current === calendarRequest) calendarError.value = sectorRotationError(cause, '板块轮动月历读取失败')
  } finally {
    if (current === calendarRequest) loadingCalendar.value = false
  }
}

async function refreshTask(): Promise<void> {
  if (disposed) return
  clearTimeout(timer)
  const current = ++taskRequest
  try {
    const response = await getTaskState(key)
    if (current !== taskRequest) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得轮动补全状态')
    const previous = task.value
    const next = response.data
    task.value = next
    statusError.value = ''
    if ((pendingStatus.value && !next.running) || (previous?.running &&
        (!next.running || previous.collection_progress?.done !== next.collection_progress?.done))) void loadCalendar()
    pendingStatus.value = false
  } catch (cause: unknown) {
    if (current === taskRequest) statusError.value = sectorRotationError(cause, '轮动补全状态读取失败')
  } finally {
    if (current === taskRequest) {
      checkingTask.value = false
      if (task.value?.running || pendingStatus.value) timer = setTimeout(() => void refreshTask(), 2500)
    }
  }
}

async function startBackfill(range: { month?: string; target_date?: string } = {}): Promise<void> {
  if (range.target_date ? !canRefreshDay.value : !canStart.value) return
  sending.value = true
  commandError.value = ''
  const errorMessage = range.target_date ? '启动所选日刷新失败' : '启动轮动补全失败'
  try {
    const response = await triggerTask(key, { ...range, group: group.value,
      ...(fundFlow.value ? { metric: 'fund_flow' as const } : {}) })
    if (response.code !== 200 || !response.data) throw new Error(response.msg || errorMessage)
    if (!response.data.triggered) {
      if (response.data.reason !== 'running') throw new Error(response.msg || errorMessage)
      await refreshTask()
      commandError.value = '板块轮动任务正在运行，请在结束后重试'
      return
    }
    pendingStatus.value = true
    await refreshTask()
  } catch (cause: unknown) {
    commandError.value = sectorRotationError(cause, errorMessage)
  } finally {
    sending.value = false
  }
}

async function stopBackfill(): Promise<void> {
  sending.value = true
  commandError.value = ''
  try {
    const response = await stopTask(key)
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '停止轮动补全失败')
    await refreshTask()
  } catch (cause: unknown) {
    commandError.value = sectorRotationError(cause, '停止轮动补全失败')
  } finally {
    sending.value = false
  }
}

function refresh(): void {
  checkingTask.value = true
  void loadCalendar()
  void refreshTask()
}

function moveMonth(step: number): void {
  if (!currentMonth.value || !/^\d{4}-(0[1-9]|1[0-2])$/.test(currentMonth.value)) return
  const target = new Date(`${currentMonth.value}-01T00:00:00Z`)
  target.setUTCMonth(target.getUTCMonth() + step)
  void router.push({ query: { ...route.query, month: target.toISOString().slice(0, 7), date: undefined } })
}

function selectDay(day: SectorRotationDay): void {
  void router.push({ query: { ...route.query, month: currentMonth.value, date: day.date } })
}

function changeGroup(event: Event): void {
  commandError.value = ''
  void router.push({ query: { ...route.query, group: (event.target as HTMLSelectElement).value } })
}

function changeMetric(event: Event): void {
  commandError.value = ''
  const metric = (event.target as HTMLSelectElement).value
  void router.push({ query: { ...route.query, metric: metric === 'return' ? undefined : metric } })
}

function rotationLink(day: SectorRotationDay, window?: RotationWindow) {
  return { path: '/sector-rotation', query: {
    date: day.date, group: group.value, version: day.version == null ? undefined : String(day.version),
    mode: intraday.value ? 'intraday' : undefined,
    measure: fundFlow.value ? 'fund_flow' : undefined,
    window: window == null ? undefined : String(window),
  } }
}

function diagnosticLines(diagnostics?: SectorRotationWindowDiagnostics): string[] {
  if (!diagnostics) return []
  if (fundFlow.value) return diagnostics.missing_dates?.length
    ? [`日终主力净额未齐 · ${diagnostics.missing_dates.join('、')}`]
    : []
  const conceptNames = diagnostics.concept_names ?? {}
  const conceptGaps = Object.entries(diagnostics.missing_concept_dates ?? {})
  const unnamedGaps = conceptGaps.filter(([code, dates]) => !conceptNames[code] && dates.length)
  const dateGroups: Array<[string, string[] | undefined]> = [
    ['缺少沪深 300 日线', diagnostics.missing_benchmark_dates],
    ['缺少个股日 K', diagnostics.missing_daily_dates],
    ['市场日 K 覆盖未达标', diagnostics.missing_market_dates],
  ]
  for (const [code, dates] of conceptGaps) {
    if (conceptNames[code]) dateGroups.push([`${conceptNames[code]}缺少日线`, dates])
  }
  if (unnamedGaps.length) {
    const dates = [...new Set(unnamedGaps.flatMap(([, days]) => days))].sort()
    dateGroups.push([`${unnamedGaps.length} 个重点概念缺少日线`, dates])
  }
  const explainedDates = new Set(dateGroups.flatMap(([, dates]) => dates ?? []))
  dateGroups.push(['其他所需收盘数据缺失', diagnostics.missing_dates?.filter(date => !explainedDates.has(date))])

  const lines = dateGroups.flatMap(([label, dates]) => dates?.length ? [`${label} · ${dates.join('、')}`] : [])
  for (const [code, date] of Object.entries(diagnostics.source_history_start ?? {})) {
    if (conceptNames[code]) lines.push(`${conceptNames[code]}当前可查日线始于 ${date}`)
  }
  if (diagnostics.missing_proof_count) lines.push(`${diagnostics.missing_proof_count} 只成分缺少同批前复权凭据`)
  if (diagnostics.confirmed_suspension_count) lines.push(`已核验全天停牌 ${diagnostics.confirmed_suspension_count} 条`)
  if (diagnostics.confirmed_delisted_count) lines.push(`按摘牌日期排除 ${diagnostics.confirmed_delisted_count} 只成分`)
  if (diagnostics.rebuilt_price_count) lines.push(`重建同批前复权 ${diagnostics.rebuilt_price_count} 只成分`)
  if (diagnostics.backup_daily_count) lines.push(`采用已核验备源日 K ${diagnostics.backup_daily_count} 条`)
  if (diagnostics.insufficient_sample_count) lines.push(`${diagnostics.insufficient_sample_count} 个板块有效样本不足`)
  if (diagnostics.low_coverage_count) lines.push(`${diagnostics.low_coverage_count} 个板块有效成分覆盖不足`)
  return lines
}

watch([month, group, archiveMetric], () => void loadCalendar(), { immediate: true })
onMounted(() => void refreshTask())
onBeforeUnmount(() => {
  disposed = true
  ++calendarRequest
  ++taskRequest
  clearTimeout(timer)
})
</script>

<template>
  <DataCenterHeader title="板块轮动" description="按交易日查看日终收益、资金归档和盘中采样覆盖。">
    <div class="coverage-type">
      <label for="rotation-coverage-group">板块类型</label>
      <select id="rotation-coverage-group" :value="group" @change="changeGroup">
        <option value="industry">行业</option>
        <option value="concept">重点概念</option>
      </select>
    </div>
    <div class="coverage-type">
      <label for="rotation-coverage-metric">归档指标</label>
      <select id="rotation-coverage-metric" :value="archiveMetric" @change="changeMetric">
        <option value="return">区间涨跌幅</option>
        <option value="fund_flow">主力净流入</option>
        <option value="intraday">盘中采样覆盖</option>
      </select>
    </div>
    <button type="button" class="dataset-action" :disabled="loadingCalendar || checkingTask" @click="refresh">刷新</button>
  </DataCenterHeader>

  <div class="rotation-coverage">
    <section v-if="!intraday" class="backfill" aria-label="板块轮动补全">
      <div class="backfill-controls">
        <button class="primary" type="button" :disabled="!canStart" @click="startBackfill()">补全近 30 天</button>
        <button type="button" :disabled="!canStart || loadingCalendar || !!calendarError || !pendingDays"
                @click="startBackfill({ month: currentMonth })">补全本月</button>
        <button v-if="task?.running" type="button" :disabled="sending || task.cancel_requested" @click="stopBackfill">
          {{ task.cancel_requested ? '正在停止…' : refreshTarget ? '停止刷新' : '停止补全' }}
        </button>
        <span v-if="days.length && !loadingCalendar && !calendarError && !pendingDays" class="secondary">
          {{ blockedDays || partialDays ? '本月没有可立即补全的日期' : '本月没有待补日期' }}
        </span>
      </div>
      <p v-if="commandError || statusError" role="alert" class="error">{{ commandError || statusError }}</p>
      <p role="status" :class="{ 'backfill-progress': isWorking || showLastResult }">
        <template v-if="isWorking">
          {{ progress?.phase ?? (refreshTarget ? '正在刷新所选日' : '正在核对补全范围') }}<template v-if="progress?.current || refreshTarget"> · {{ progress?.current || refreshTarget }}</template>
        </template>
        <template v-else-if="showLastResult">
          <template v-if="refreshTarget">{{ refreshTarget }} · </template>{{ lastLabel }}<template v-if="lastReason"> · {{ lastReason }}</template>
        </template>
      </p>
      <div v-if="isWorking">
        <CollectionProgressPanel compact :label="refreshTarget ? '板块轮动单日刷新进度' : '板块轮动补全进度'" :progress="progress" />
        <div class="backfill-counts">
          <span v-if="progress?.batch">{{ progress.batch }}</span>
          <span v-for="(metric, name) in progress?.metrics" :key="name">{{ name }} {{ metric[0] }} {{ metric[1] }}</span>
        </div>
      </div>
      <div v-else-if="showLastResult && !refreshTarget">
        <div v-if="lastResult?.total != null" class="backfill-counts">
          <span v-if="lastResult.start_date && lastResult.end_date">{{ lastResult.start_date }} 至 {{ lastResult.end_date }}</span>
          <span v-if="lastResult.done != null">已处理 {{ lastResult.done }} / {{ lastResult.total }} 天</span>
          <span v-if="lastResult.filled">已归档 {{ lastResult.filled }} 天</span>
          <span v-if="lastResult.skipped">已跳过 {{ lastResult.skipped }} 天</span>
          <span v-if="lastResult.partial">部分归档 {{ lastResult.partial }} 天</span>
          <span v-if="lastResult.blocked">待就绪 {{ lastResult.blocked }} 天</span>
          <span v-if="lastResult.failed">失败 {{ lastResult.failed }} 天</span>
        </div>
        <details v-if="lastDays.length">
          <summary>逐日补全结果</summary>
          <ul>
            <li v-for="[day, outcome] in lastDays" :key="day">
              <time :datetime="day">{{ day }}</time> · {{ outcomeLabels[outcome.status] || outcome.status }}
              <template v-if="outcome.reason"> · {{ outcome.reason }}</template>
            </li>
          </ul>
        </details>
      </div>
    </section>

    <div class="month-board">
      <section class="month-calendar" :aria-label="groupLabel + (intraday ? '盘中采样月历' : '日终轮动月历')" :aria-busy="loadingCalendar">
        <div class="month-heading">
          <h2>交易日月历</h2>
          <div v-if="currentMonth && calendar" class="month-controls">
            <button type="button" aria-label="上月" :disabled="loadingCalendar" @click="moveMonth(-1)">上月</button>
            <span>{{ currentMonth.slice(0, 4) }} 年 {{ Number(currentMonth.slice(5)) }} 月</span>
            <button type="button" aria-label="下月" :disabled="loadingCalendar || currentMonth >= calendar.today.slice(0, 7)"
                    @click="moveMonth(1)">下月</button>
          </div>
        </div>
        <p v-if="calendarError" role="alert" class="error">{{ calendarError }}</p>
        <p v-else-if="loadingCalendar && !days.length" role="status">正在读取月历…</p>
        <template v-else-if="days.length">
          <dl class="month-counts" aria-label="本月归档统计">
            <div><dt>已归档</dt><dd>{{ completeDays }} 天</dd></div>
            <div><dt>部分归档</dt><dd>{{ partialDays }} 天</dd></div>
            <div><dt>待补</dt><dd>{{ pendingDays }} 天</dd></div>
            <div><dt>数据未就绪</dt><dd>{{ blockedDays }} 天</dd></div>
          </dl>
          <div class="weekdays" aria-hidden="true"><span v-for="day in weekdays" :key="day">{{ day }}</span></div>
          <div class="day-grid">
            <span v-for="index in firstWeekday" :key="`blank-${index}`" aria-hidden="true"></span>
            <button v-for="day in days" :key="day.date" type="button" class="rotation-day" :data-state="day.status"
                    :aria-label="`${day.date}，${dayLabels[day.status]}`" :aria-pressed="day.date === selected?.date"
                    :aria-current="day.date === calendar?.today ? 'date' : undefined" @click="selectDay(day)">
              <span>{{ Number(day.date.slice(-2)) }}</span>
              <small>{{ dayLabels[day.status] }}</small>
            </button>
          </div>
        </template>
        <p v-else>本月暂无可显示的日期。</p>
      </section>
      <section v-if="selected && !calendarError" class="day-detail" aria-label="所选交易日">
        <div class="day-heading">
          <h2><time :datetime="selected.date">{{ selected.date }}</time></h2>
          <button v-if="!intraday" type="button" :disabled="!canRefreshDay" @click="startBackfill({ target_date: selected.date })">刷新所选日</button>
        </div>
        <dl>
          <div><dt>整体归档</dt><dd>{{ dayLabels[selected.status] }}</dd></div>
          <div v-if="selected.version != null"><dt>归档版本</dt><dd>{{ selected.version }}</dd></div>
          <div v-if="intraday"><dt>有效观察 / 应采时点</dt><dd>{{ selected.observed_slots }} / {{ selected.expected_slots }}</dd></div>
          <div v-if="intraday"><dt>已记录的时点（含故障）</dt><dd>{{ selected.captured_slots }}</dd></div>
          <div v-if="intraday && selected.complete_slots != null"><dt>排名完整的时点</dt><dd>{{ selected.complete_slots }}</dd></div>
        </dl>
        <p v-if="selected.reason || selected.reason_code" class="secondary">{{ selected.reason || selected.reason_code }}</p>
        <template v-if="(selected.status === 'ready' || selected.status === 'partial') && windowDetails.length">
          <h3 id="rotation-window-heading" class="window-heading">{{ fundFlow ? '资金窗口明细' : '收益窗口明细' }}</h3>
          <ul class="window-status-list" role="list" aria-labelledby="rotation-window-heading">
            <li v-for="item in windowDetails" :key="item.window">
              <div class="window-status-row">
                <RouterLink :to="rotationLink(selected, item.window)">{{ item.window }} 日{{ fundFlow ? '资金窗口' : '收益窗口' }}</RouterLink>
                <span :data-status="item.status">{{ windowLabels[item.status] }}</span>
                <span v-if="item.ranked_count != null && item.board_count != null" class="secondary">
                  {{ fundFlow ? '已覆盖' : '参评' }} {{ item.ranked_count }} / {{ item.board_count }}
                </span>
                <span v-if="item.status !== 'ready' && item.diagnostics?.retryable" class="secondary">可尝试补全</span>
              </div>
              <p v-if="item.reason" class="secondary">{{ item.reason }}</p>
              <ul v-if="item.diagnosticLines.length" class="window-diagnostics secondary">
                <li v-for="line in item.diagnosticLines" :key="line">{{ line }}</li>
              </ul>
            </li>
          </ul>
        </template>
        <RouterLink v-if="selected.status !== 'non_trading'" class="day-link" :to="rotationLink(selected)">查看当日轮动</RouterLink>
      </section>
    </div>
  </div>
</template>

<style scoped>
.rotation-coverage { min-block-size: 0; overflow: auto; padding-block-end: var(--space-3); }
.backfill, .month-board { border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface); }
.backfill { padding: var(--space-3) var(--space-4); margin-block-end: var(--space-3); }
.backfill-controls, .backfill-counts, .month-heading, .month-controls, .month-counts, .day-heading { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-2) var(--space-3); }
.coverage-type { display: flex; align-items: center; gap: var(--space-2); }
.coverage-type select { min-block-size: 34px; padding-inline: var(--space-2); border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); color: var(--color-text); font: inherit; }
.backfill button, .month-controls button, .day-heading button { min-block-size: 34px; padding-inline: var(--space-2); border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); color: var(--color-text); }
.backfill button.primary { border-color: var(--color-primary-hover); background: var(--color-primary-hover); color: white; }
button:disabled { opacity: .55; }
.backfill-progress, .backfill .error, details { margin-block-start: var(--space-2); }
.backfill-counts { margin-block-start: var(--space-1); font-size: var(--text-sm); }
.secondary, .backfill-counts, .month-counts dt, .day-detail dt, .weekdays { color: var(--color-text-secondary); }
.error { color: var(--color-danger); }
details ul { max-block-size: 9rem; overflow: auto; padding-inline-start: var(--space-5); }
.month-board { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr); }
.month-calendar, .day-detail { padding: var(--space-4); }
.day-detail { border-inline-start: 1px solid var(--color-border-light); overflow-wrap: anywhere; }
.day-heading { justify-content: space-between; }
.day-heading button { color: var(--color-primary-hover); }
.day-detail dl { display: grid; gap: var(--space-1); margin-block: var(--space-2); }
.day-detail dl div { display: grid; grid-template-columns: 6rem minmax(0, 1fr); }
.day-detail a { color: var(--color-primary-hover); }
.day-link { display: inline-block; margin-block-start: var(--space-2); }
.window-heading { margin-block-start: var(--space-3); font-size: var(--text-base); }
.window-status-list { list-style: none; margin: 0; padding: 0; font-size: var(--text-sm); }
.window-status-list > li { padding-block: var(--space-1); border-block-end: 1px solid var(--color-border-light); }
.window-status-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0 var(--space-2); font-variant-numeric: tabular-nums; }
.window-status-row a { display: inline-flex; align-items: center; min-block-size: 24px; text-decoration: underline; text-underline-offset: .15em; }
.window-status-row [data-status='partial'] { color: var(--color-warning); }
.window-status-row [data-status='unavailable'] { color: var(--color-text-secondary); }
.window-diagnostics { margin-block-start: var(--space-1); padding-inline-start: var(--space-4); }
.month-heading { justify-content: space-between; margin-block-end: var(--space-2); }
.month-heading h2, .day-detail h2 { font-size: var(--text-lg); }
.month-counts { margin-block-end: var(--space-2); font-size: var(--text-sm); }
dd { margin: 0; font-weight: 600; }
.weekdays, .day-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: var(--space-1); text-align: center; }
.weekdays { margin-block-end: var(--space-1); font-size: var(--text-xs); }
.rotation-day { display: grid; align-content: center; justify-items: center; min-block-size: 52px; padding: var(--space-1); border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); font-variant-numeric: tabular-nums; }
.rotation-day small { font-size: var(--text-xs); }
.rotation-day[data-state='ready'] { background: var(--color-primary-bg); color: var(--color-primary-hover); }
.rotation-day[data-state='missing'], .rotation-day[data-state='partial'] { color: var(--color-warning); }
.rotation-day[data-state='non_trading'], .rotation-day[data-state='pending'] { background: var(--color-surface-alt); color: var(--color-text-secondary); }
.rotation-day[aria-pressed='true'] { border-color: var(--color-primary); box-shadow: inset 0 0 0 1px var(--color-primary); }
.rotation-day[aria-current='date'] > span { font-weight: 700; }
@container (width < 720px) {
  .month-board { grid-template-columns: minmax(0, 1fr); }
  .day-detail { border-inline-start: 0; border-block-start: 1px solid var(--color-border-light); }
}
</style>
