<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { isAxiosError } from 'axios'
import { getKlineCalendar, getKlineImports, getKlineMinuteCoverage } from '@/api/dataCenter'
import type { KlineMinuteCoverage } from '@/api/dataCenter'
import { getTaskHistory, listTasks, stopTask, triggerTask } from '@/api/tasks'
import TraceDrawer from '@/components/metrics/TraceDrawer.vue'
import ActionTooltip from './ActionTooltip.vue'
import DataCenterHeader from './DataCenterHeader.vue'
import KlineOperationProgress from './KlineOperationProgress.vue'
import MinuteWorkflowDialog from './MinuteWorkflowDialog.vue'
import TaskLogList from './TaskLogList.vue'
import TaskStatusBadge from './TaskStatusBadge.vue'
import { fmtFullTime, historyStatusMeta } from './taskFormat'
import type {
  KlineCalendar, KlineCalendarDay, KlineCoverageStatus, KlineFileCheck, KlineImportEntry, KlineImportPhase,
  TaskHistoryItem, TaskItem,
} from '@/types'

const weekdays = ['一', '二', '三', '四', '五', '六', '日']
const states: Record<KlineCoverageStatus, { label: string; short: string }> = {
  ready: { label: '覆盖达标', short: '达标' },
  partial: { label: '部分缺数', short: '缺数' },
  missing: { label: '无有效数据', short: '无数据' },
  pending: { label: '待导入', short: '待导入' },
  closed: { label: '休市', short: '休市' },
  future: { label: '未来', short: '未来' },
  unknown: { label: '无法判断', short: '未判定' },
}
const legend: KlineCoverageStatus[] = ['ready', 'partial', 'missing', 'pending', 'closed', 'unknown', 'future']
const importLabels: Record<string, string> = {
  running: '导入中', completed: '已完成', failed: '失败',
  cancelled: '已中断', skipped: '已跳过', postponed: '未就绪',
}
const importPhases: Record<KlineImportPhase, string> = {
  checking_mysql: '正在检查 MySQL 日 K 缺口…',
  checking_files: '正在检测通达信日线文件…',
  downloading: '正在下载通达信日线…',
  verifying_files: '通达信下载完成，正在核验文件…',
  importing_mysql: '正在处理日线并分批写入 MySQL…',
  saving_mysql: '正在写入日线及校验记录…',
  verifying_mysql: '正在核对 MySQL 日线覆盖…',
}
const fileStatuses: Record<KlineFileCheck['status'], string> = {
  ready: '通达信文件已就绪', partial: '通达信文件覆盖不足',
  missing: '通达信文件缺少所选日的有效日线', writing: '通达信文件仍在写盘',
}
const integer = new Intl.NumberFormat('zh-CN')
const percent = new Intl.NumberFormat('zh-CN', {
  style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2,
})
const thresholdPercent = new Intl.NumberFormat('zh-CN', { style: 'percent' })

const month = ref('')
const currentMonth = ref('')
const calendar = ref<KlineCalendar | null>(null)
const selected = ref<KlineCalendarDay | null>(null)
const detailPanel = ref<HTMLElement | null>(null)
const workspace = ref<HTMLElement | null>(null)
const imports = ref<KlineImportEntry[]>([])
const loading = ref(true)
const importsLoading = ref(false)
const calendarError = ref('')
const importsError = ref('')
const importTask = ref<TaskItem>()
const minuteTask = ref<TaskItem>()
const minuteCoverage = ref<KlineMinuteCoverage>()
const minuteCoverageLoading = ref(false)
const minuteCoverageError = ref('')
const taskHistory = ref<TaskHistoryItem[]>([])
const activityView = ref<'day' | 'all' | 'checks' | 'log' | 'minute'>('day')
const evidenceRunId = ref<number>()
const historyError = ref('')
const historyLoading = ref(false)
const importRunning = ref(false)
const stopping = ref(false)
const submitting = ref(false)
const minuteSubmitting = ref(false)
const importDate = ref<string | null>(null)
const importMonth = ref('')
const importFeedback = ref('')
const taskError = ref('')
const minuteError = ref('')
const fileCheckTask = ref<TaskItem>()
const checkSubmittingDate = ref('')
const checkStopping = ref(false)
const fileCheckError = ref('')
let monthRequest = 0
let importRequest = 0
let taskRequest = 0
let historyRequest = 0
let minuteCoverageRequest = 0
let taskTimer: ReturnType<typeof setTimeout> | undefined
let mounted = true

const monthLabel = computed(() => {
  if (!month.value) return '日 K 月历'
  const [year, number] = month.value.split('-')
  return `${year} 年 ${Number(number)} 月`
})
const firstWeekday = computed(() =>
  month.value ? (new Date(`${month.value}-01T00:00:00Z`).getUTCDay() + 6) % 7 : 0,
)
const monthSummary = computed(() => {
  const counts = { ready: 0, partial: 0, missing: 0, unknown: 0 }
  for (const { status } of calendar.value?.days ?? []) {
    if (status === 'ready' || status === 'partial' || status === 'missing' || status === 'unknown') counts[status]++
  }
  return counts
})
const latestDay = computed(() => calendar.value?.days?.find(day => day.date === calendar.value?.latest_trade_date))
const checkRunning = computed(() => !!checkSubmittingDate.value || fileCheckTask.value?.running === true)
const checkingDay = computed(() => checkSubmittingDate.value || fileCheckTask.value?.target_date || '')
const checkingProgress = computed(() => checkSubmittingDate.value ? undefined : fileCheckTask.value?.file_progress)
const fileCheck = computed(() => {
  const task = fileCheckTask.value
  if (checkSubmittingDate.value || !task || task.running || task.cancelled || task.last_error || !task.last_result) return undefined
  return task.last_result as KlineFileCheck
})
const selectedFileCheck = computed(() => fileCheck.value?.date === selected.value?.date ? fileCheck.value : undefined)
const fileCheckStage = computed(() => {
  if (checkSubmittingDate.value) return `${checkingDay.value} 正在启动日线检测…`
  if (fileCheckTask.value?.cancel_requested) return `${checkingDay.value} 已请求停止检测，等待当前步骤结束。`
  return `${checkingDay.value} ${checkingProgress.value ? '正在核验本机日线文件…' : '正在检测本机日线和写盘状态…'}`
})
const fileCheckOutcome = computed(() => {
  const task = fileCheckTask.value
  if (checkRunning.value || !task?.target_date) return ''
  if (task.cancelled) return `${task.target_date} 检测已停止。`
  if (task.last_error) return `${task.target_date} 检测失败：${task.last_error}`
  const result = fileCheck.value
  if (!result) return ''
  const status = result.status === 'ready' && !result.reference_count ? '通达信已找到有效日线' : fileStatuses[result.status]
  const count = result.status === 'writing' ? '' : ` · ${integer.format(result.valid_count)} 只有效 A 股`
  return `${result.date} 检测完成：${status}${count}。`
})
const importInProgress = computed(() => submitting.value || importRunning.value)
const importInDetails = computed(() => !importMonth.value && !!importDate.value && importDate.value === selected.value?.date)
const importProgress = computed(() => importRunning.value && !importTask.value?.cancel_requested
  ? importTask.value?.file_progress : undefined)
const importWriteProgress = computed(() => importRunning.value && !importTask.value?.cancel_requested
  ? importTask.value?.write_progress : undefined)
const importStage = computed(() => {
  const scope = importDate.value || importMonth.value
  const datePrefix = scope ? `${scope} ` : ''
  if (!importRunning.value) return `${datePrefix}正在启动通达信日线导入…`
  if (importTask.value?.cancel_requested) return `${datePrefix}已请求停止，等待当前步骤结束。`
  const phase = importTask.value?.phase
  return datePrefix + (phase ? importPhases[phase] : '正在准备导入通达信日线…')
})

function dayLabel(day: KlineCalendarDay): string {
  const ratio = day.coverage_ratio === null ? '' : `，覆盖率 ${percent.format(day.coverage_ratio)}`
  const today = day.date === calendar.value?.today ? '，今天' : ''
  const latest = day.date === calendar.value?.latest_trade_date ? '，最近交易日' : ''
  return `${day.date}${today}${latest}，${states[day.status].label}${ratio}`
}

async function inspectFiles(day: KlineCalendarDay): Promise<void> {
  if (!day.can_import || checkRunning.value || importRunning.value || submitting.value) return
  checkSubmittingDate.value = day.date
  fileCheckError.value = ''
  try {
    const response = await triggerTask('tdx_file_check', { target_date: day.date })
    if (!mounted) return
    if (response.code !== 200 || (!response.data?.triggered && response.data?.reason !== 'running')) {
      throw new Error(response.msg || '通达信日线检测未启动。')
    }
    fileCheckTask.value = undefined
    await loadImportTask()
    if (mounted && !fileCheckTask.value) taskError.value = `${day.date} 检测已提交，暂时无法读取进度，请刷新查询。`
  } catch (error) {
    if (mounted) fileCheckError.value = (isAxiosError<{ msg?: string }>(error) ? error.response?.data?.msg : undefined)
      || (error instanceof Error ? error.message : '无法启动日线检测，请重试。')
  } finally {
    checkSubmittingDate.value = ''
  }
}

async function stopFileCheck(): Promise<void> {
  if (checkStopping.value || !fileCheckTask.value?.running || fileCheckTask.value.cancel_requested) return
  checkStopping.value = true
  fileCheckError.value = ''
  try {
    const response = await stopTask('tdx_file_check')
    if (!mounted) return
    if (response.code !== 200 || (!response.data?.stopped && response.data?.reason !== 'not_running')) {
      throw new Error(response.msg || '停止检测请求未提交。')
    }
    await loadImportTask()
  } catch (error) {
    if (mounted) fileCheckError.value = (isAxiosError<{ msg?: string }>(error) ? error.response?.data?.msg : undefined)
      || (error instanceof Error ? error.message : '无法停止日线检测，请重试。')
  } finally {
    checkStopping.value = false
  }
}

async function loadImports(day: KlineCalendarDay): Promise<void> {
  const request = ++importRequest
  imports.value = []
  importsError.value = ''
  importsLoading.value = false
  if (day.status === 'closed' || day.status === 'future') return
  importsLoading.value = true
  try {
    const response = await getKlineImports(day.date)
    if (request !== importRequest) return
    if (response.code !== 200 || !response.data) throw new Error('导入结果未返回')
    imports.value = response.data.imports ?? []
  } catch {
    if (request === importRequest) importsError.value = '无法读取导入记录，请重试。'
  } finally {
    if (request === importRequest) importsLoading.value = false
  }
}

function selectDay(day: KlineCalendarDay, reveal = false): void {
  selected.value = day
  minuteError.value = ''
  void loadImports(day)
  if (reveal) {
    void nextTick(() => {
      const pane = detailPanel.value
      const body = workspace.value
      if (pane && body && pane.offsetWidth > 0 && getComputedStyle(body).display === 'block') {
        body.scrollTop += pane.getBoundingClientRect().top - body.getBoundingClientRect().top
      }
    })
  }
}

async function loadMonth(target?: string, focusDate?: string): Promise<void> {
  const request = ++monthRequest
  const keepDate = focusDate ?? (target === month.value ? selected.value?.date : undefined)
  ++importRequest
  loading.value = true
  calendarError.value = ''
  calendar.value = null
  selected.value = null
  if (target) month.value = target
  try {
    const response = await getKlineCalendar(target)
    if (request !== monthRequest) return
    if (response.code !== 200 || !response.data) throw new Error('日 K 覆盖未返回')
    const data = response.data
    calendar.value = data
    month.value = data.month
    currentMonth.value = data.today.slice(0, 7)
    const days = data.days ?? []
    const chosen = days.find(day => day.date === keepDate)
      ?? days.find(day => day.date === data.latest_trade_date)
      ?? [...days].reverse().find(day => day.date <= data.today && day.status !== 'closed')
    if (chosen) selectDay(chosen)
  } catch {
    if (request === monthRequest) calendarError.value = '无法读取日 K 覆盖，请刷新重试。'
  } finally {
    if (request === monthRequest) loading.value = false
  }
}

function inspectDay(day: KlineCalendarDay, reveal: boolean): void {
  if (activityView.value !== 'minute') activityView.value = 'day'
  selectDay(day, reveal)
}

function shiftMonth(offset: number): void {
  const [year, number] = month.value.split('-').map(Number)
  const next = new Date(Date.UTC(year, number - 1 + offset, 1)).toISOString().slice(0, 7)
  void loadMonth(next)
}

function goToLatest(): void {
  const day = calendar.value?.latest_trade_date
  if (!day) return
  if (latestDay.value) inspectDay(latestDay.value, true)
  else {
    if (activityView.value !== 'minute') activityView.value = 'day'
    void loadMonth(day.slice(0, 7), day)
  }
}

function importOutcome(task: TaskItem): string {
  const result = task.last_result
  if (task.cancelled) return '导入已中断，已写入的数据仍会计入覆盖。'
  if (task.last_error) return task.last_error
  if (result?.skipped === true || result?.postponed === true) return result.reason || '本次未导入。'
  const inserted = Number(result?.rows_inserted || 0)
  if (typeof result?.gap_month === 'string') {
    if (!result.gap_days) return `${result.gap_month} 已收盘交易日暂无待补缺口。`
    return `${result.gap_month} 已补齐 ${integer.format(result.completed_days)} 天，本次写入 ${integer.format(inserted)} 条。`
  }
  return inserted > 0 ? `导入完成，本次写入 ${integer.format(inserted)} 条。` : '导入结束，没有新的日线写入。'
}

async function loadTaskHistory(): Promise<void> {
  const request = ++historyRequest
  const key = activityView.value === 'minute' ? 'tdx_minute'
    : activityView.value === 'checks' ? 'tdx_file_check' : 'tdx_import'
  historyLoading.value = true
  historyError.value = ''
  try {
    const response = await getTaskHistory(key, 30)
    if (request !== historyRequest) return
    if (response.code !== 200 || !response.data) throw new Error('执行记录未返回')
    taskHistory.value = response.data.history ?? []
  } catch {
    if (request === historyRequest) historyError.value = '无法读取执行记录，请刷新重试。'
  } finally {
    if (request === historyRequest) historyLoading.value = false
  }
}

async function loadMinuteCoverage(): Promise<void> {
  const request = ++minuteCoverageRequest
  minuteCoverageLoading.value = true
  minuteCoverageError.value = ''
  try {
    const response = await getKlineMinuteCoverage()
    if (!mounted || request !== minuteCoverageRequest) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '无法读取盘后分钟覆盖。')
    minuteCoverage.value = response.data
  } catch (error) {
    if (!mounted || request !== minuteCoverageRequest) return
    minuteCoverage.value = undefined
    minuteCoverageError.value = (isAxiosError<{ msg?: string }>(error) ? error.response?.data?.msg : undefined)
      || (error instanceof Error ? error.message : '无法读取盘后分钟覆盖，请刷新重试。')
  } finally {
    if (mounted && request === minuteCoverageRequest) minuteCoverageLoading.value = false
  }
}

function refreshActivity(): void {
  if (activityView.value === 'day' || activityView.value === 'log') return
  void loadTaskHistory()
  if (activityView.value === 'minute') void loadMinuteCoverage()
}

function changeActivity(view: typeof activityView.value): void {
  ++historyRequest
  taskHistory.value = []
  activityView.value = view
  refreshActivity()
}

async function loadImportTask(): Promise<void> {
  clearTimeout(taskTimer)
  const request = ++taskRequest
  try {
    const response = await listTasks()
    if (request !== taskRequest) return
    if (response.code !== 200 || !response.data) throw new Error('任务状态未返回')
    const checkWasRunning = fileCheckTask.value?.running
    fileCheckTask.value = response.data.tasks.find(item => item.key === 'tdx_file_check')
    if (checkWasRunning && !fileCheckTask.value?.running && activityView.value === 'checks') void loadTaskHistory()
    const task = response.data.tasks.find(item => item.key === 'tdx_import')
    const minuteWasRunning = minuteTask.value?.running
    minuteTask.value = response.data.tasks.find(item => item.key === 'tdx_minute')
    if (minuteWasRunning && !minuteTask.value?.running && activityView.value === 'minute') refreshActivity()
    const wasRunning = importRunning.value
    importTask.value = task
    importRunning.value = task?.running === true
    taskError.value = ''
    if (task?.running) {
      importMonth.value = task.gap_month ?? ''
      importDate.value = task.target_date ?? null
      importFeedback.value = ''
    } else if (task && wasRunning) {
      importMonth.value = task.gap_month ?? task.last_result?.gap_month ?? ''
      if (importMonth.value) {
        importDate.value = null
      } else if (!task.last_error && typeof task.last_result?.target_date === 'string') {
        importDate.value = task.last_result.target_date
      }
      importFeedback.value = importOutcome(task)
      void loadMonth(month.value || undefined)
      if (activityView.value === 'all') void loadTaskHistory()
    }
  } catch {
    if (request !== taskRequest) return
    taskError.value = importRunning.value || checkRunning.value ? '暂时无法查询任务状态，稍后会再检查。' : '无法查询任务状态，请刷新重试。'
  }
  taskTimer = setTimeout(() => void loadImportTask(), importRunning.value || checkRunning.value || minuteTask.value?.running ? 2500 : 15000)
}

async function startImport(day?: KlineCalendarDay): Promise<void> {
  if (submitting.value || importRunning.value || checkRunning.value) return
  if (day && !day.can_import) return
  if (!day && (loading.value || !month.value)) return
  submitting.value = true
  importDate.value = day?.date ?? null
  importMonth.value = day ? '' : month.value
  taskError.value = ''
  importFeedback.value = ''
  try {
    const response = await triggerTask('tdx_import',
      day ? { target_date: day.date } : { mode: 'daily', gap_month: importMonth.value })
    if (!mounted) return
    if (response.code !== 200 || (!response.data?.triggered && response.data?.reason !== 'running')) {
      throw new Error(response.msg || '通达信日线导入未启动。')
    }
    importRunning.value = true
    if (day && selected.value?.date === day.date) {
      changeActivity('day')
      void loadImports(day)
    }
    await loadImportTask()
  } catch (error) {
    if (mounted) {
      taskError.value = (isAxiosError<{ msg?: string }>(error) ? error.response?.data?.msg : undefined)
        || (error instanceof Error ? error.message : '导入未启动，请刷新后重试。')
    }
  } finally {
    submitting.value = false
  }
}

async function startMinuteBackfill(date: string | undefined): Promise<void> {
  if (!date || minuteSubmitting.value || minuteTask.value?.running) return
  minuteSubmitting.value = true
  minuteError.value = ''
  try {
    const response = await triggerTask('tdx_minute', { start_date: date })
    if (!mounted) return
    if (response.code !== 200 || (!response.data?.triggered && response.data?.reason !== 'running')) {
      throw new Error(response.msg || '盘后分钟补齐未启动。')
    }
    await loadImportTask()
    if (mounted && activityView.value === 'minute' && !minuteTask.value?.running) refreshActivity()
  } catch (error) {
    if (!mounted) return
    minuteError.value = (isAxiosError<{ msg?: string }>(error) ? error.response?.data?.msg : undefined)
      || (error instanceof Error ? error.message : '分钟补齐未启动，请刷新后重试。')
  } finally {
    minuteSubmitting.value = false
  }
}

async function stopImport(key: 'tdx_import' | 'tdx_minute' = 'tdx_import'): Promise<void> {
  const task = key === 'tdx_minute' ? minuteTask.value : importTask.value
  const errorMessage = key === 'tdx_minute' ? minuteError : taskError
  if (stopping.value || !task?.running || task.cancel_requested) return
  stopping.value = true
  errorMessage.value = ''
  try {
    const response = await stopTask(key)
    if (!mounted) return
    if (response.code !== 200 || (!response.data?.stopped && response.data?.reason !== 'not_running')) {
      throw new Error(response.msg || '停止请求未提交。')
    }
    await loadImportTask()
  } catch (error) {
    if (mounted) errorMessage.value = error instanceof Error ? error.message : '停止未完成，请刷新后重试。'
  } finally {
    stopping.value = false
  }
}

function refresh(): void {
  refreshActivity()
  void loadMonth(month.value || undefined)
  if (!submitting.value) void loadImportTask()
}

function importStatus(entry: KlineImportEntry): string {
  if (entry.status === 'failed' && (entry.rows_inserted ?? 0) > 0) return '部分写入'
  return importLabels[entry.status] ?? '未知结果'
}

function importLabel(entry: KlineImportEntry): string {
  if (entry.trigger === 'scheduled') return entry.status === 'skipped' ? '定时检查' : '定时导入'
  return entry.trigger === 'manual' ? '手动导入' : '通达信导入'
}

onMounted(refresh)
onBeforeUnmount(() => {
  mounted = false
  ++monthRequest
  ++importRequest
  ++taskRequest
  ++historyRequest
  clearTimeout(taskTimer)
})
</script>

<template>
  <section class="data-center" aria-label="日 K 完整度">
    <DataCenterHeader title="日 K 完整度" description="按月补齐全市场日 K 缺口，也可按交易日导入。">
      <template #feedback>
        <p v-if="taskError" class="dataset-feedback error" role="alert">{{ taskError }}</p>
        <div v-if="checkRunning || fileCheckOutcome || fileCheckError" class="file-check-task">
          <div v-if="checkRunning" class="file-check-controls">
            <KlineOperationProgress :label="`${checkingDay} 通达信日线检测进度`"
                                    :message="fileCheckStage" :file-progress="checkingProgress" />
            <button type="button" class="control" data-action="stop-file-check"
                    :disabled="!!checkSubmittingDate || checkStopping || fileCheckTask?.cancel_requested"
                    @click="stopFileCheck">{{ checkStopping || fileCheckTask?.cancel_requested ? '正在停止…' : '停止检测' }}</button>
          </div>
          <p v-else-if="fileCheckOutcome" class="dataset-feedback" :class="{ error: fileCheckTask?.last_error }"
             :role="fileCheckTask?.last_error ? 'alert' : 'status'">{{ fileCheckOutcome }}</p>
          <p v-if="!checkRunning && checkingProgress" class="dataset-feedback">
            已处理 {{ integer.format(checkingProgress.processed) }} / {{ integer.format(checkingProgress.total) }} 个文件
          </p>
          <p v-if="fileCheckError" class="dataset-feedback error" role="alert">{{ fileCheckError }}</p>
        </div>
        <KlineOperationProgress v-if="importInProgress && !importInDetails" label="通达信日线导入进度"
                                :message="importStage" :file-progress="importProgress" :write-progress="importWriteProgress" />
        <p v-else-if="!importInDetails && importFeedback" class="dataset-feedback" role="status">{{ importFeedback }}</p>
      </template>
        <ActionTooltip v-slot="{ descriptionId }"
                       text="检查当前月历的 MySQL 日 K 缺口。本机通达信文件缺失或覆盖不足时，自动下载并核验后入库。">
          <button type="button" class="dataset-action dataset-primary" data-action="import-daily"
                  :aria-describedby="descriptionId" :disabled="loading || !month || submitting || importRunning || checkRunning" @click="startImport()">
            {{ importInProgress && (importMonth || !importDate) ? (importRunning ? '导入中…' : '正在启动…') : '导入通达信日线' }}
          </button>
        </ActionTooltip>
        <button v-if="importRunning" type="button" class="dataset-action" :disabled="stopping || importTask?.cancel_requested"
                @click="stopImport()">停止导入</button>
        <button type="button" class="dataset-action" aria-label="刷新覆盖" :disabled="loading" @click="refresh">刷新</button>
    </DataCenterHeader>

    <div ref="workspace" class="workspace">
      <section class="calendar" aria-labelledby="month-title" :aria-busy="loading" tabindex="0">
        <div class="month-heading">
          <h2 id="month-title">{{ monthLabel }}</h2>
          <div class="month-controls">
            <button type="button" class="control" :disabled="!currentMonth || month === currentMonth" @click="loadMonth(currentMonth)">本月</button>
            <div class="month-arrows">
              <button type="button" class="control icon-control" aria-label="上个月" :disabled="!month" @click="shiftMonth(-1)">
                <svg viewBox="0 0 20 20" aria-hidden="true"><path d="m12 5-5 5 5 5" /></svg>
              </button>
              <button type="button" class="control icon-control" aria-label="下个月" :disabled="!month || month >= currentMonth" @click="shiftMonth(1)">
                <svg viewBox="0 0 20 20" aria-hidden="true"><path d="m8 5 5 5-5 5" /></svg>
              </button>
            </div>
          </div>
        </div>

        <button v-if="calendar?.latest_trade_date" type="button" class="latest-link"
                aria-label="定位最近交易日" @click="goToLatest">
          <strong>最近交易日 {{ calendar.latest_trade_date.slice(5) }}</strong>
          <span v-if="latestDay" class="latest-status" :class="latestDay.status">
            {{ states[latestDay.status].label }}<template v-if="latestDay.coverage_ratio !== null"> · {{ percent.format(latestDay.coverage_ratio) }}</template>
          </span>
        </button>
        <div v-if="calendar && calendar.days?.length" class="month-summary" aria-label="本月覆盖统计">
          <span class="ready"><b>{{ monthSummary.ready }}</b> 天达标</span>
          <span class="partial"><b>{{ monthSummary.partial }}</b> 天部分缺数</span>
          <span class="missing"><b>{{ monthSummary.missing }}</b> 天无数据</span>
          <span v-if="monthSummary.unknown" class="unknown"><b>{{ monthSummary.unknown }}</b> 天无法判断</span>
        </div>

        <div v-if="calendarError" class="calendar-empty error" role="alert">{{ calendarError }}</div>
        <div v-else-if="loading" class="calendar-empty" role="status">正在读取日 K 覆盖…</div>
        <div v-else-if="!calendar?.days?.length" class="calendar-empty">该月暂无覆盖信息</div>
        <template v-else>
          <div class="weekdays" aria-hidden="true">
            <span v-for="weekday in weekdays" :key="weekday">{{ weekday }}</span>
          </div>
          <div class="month-grid">
            <span v-for="blank in firstWeekday" :key="blank" aria-hidden="true" />
            <button
              v-for="day in calendar.days" :key="day.date" type="button"
              class="day" :class="day.status" :data-date="day.date"
              :aria-label="dayLabel(day)" :aria-pressed="selected?.date === day.date"
              :aria-current="day.date === calendar.today ? 'date' : undefined"
              @click="inspectDay(day, $event.detail > 0)"
            >
              <span class="day-number">{{ Number(day.date.slice(-2)) }}</span>
              <span v-if="day.date === calendar.today || day.date === calendar.latest_trade_date" class="day-markers" aria-hidden="true">
                <span v-if="day.date === calendar.today" class="today-mark">今天</span>
                <span v-if="day.date === calendar.latest_trade_date" class="latest-mark">
                  <span>最近</span><span class="latest-long">交易日</span>
                </span>
              </span>
              <span v-if="day.coverage_ratio !== null && (day.status === 'ready' || day.status === 'partial')" class="day-ratio">
                {{ percent.format(day.coverage_ratio) }}
              </span>
              <span class="day-state">
                {{ states[day.status].short }}
              </span>
            </button>
          </div>
          <div class="calendar-footer">
            <span v-for="status in legend" :key="status" class="legend-item" :class="status">
              <i aria-hidden="true" />{{ states[status].label }}
            </span>
          </div>
        </template>
      </section>

      <section ref="detailPanel" class="day-details" :class="{ 'day-details--minute': activityView === 'minute' }"
               :tabindex="activityView === 'minute' ? 0 : undefined" aria-label="所选日期明细">
        <template v-if="selected">
          <div class="detail-heading">
            <h2>{{ selected.date }}</h2>
            <span class="coverage-label" :class="selected.status">{{ states[selected.status].label }}</span>
          </div>

          <dl class="coverage-values">
            <div>
              <dt>已入库有效标的</dt>
              <dd>{{ selected.valid_count === null ? '—' : integer.format(selected.valid_count) }}<span v-if="selected.valid_count !== null"> 只</span></dd>
            </div>
            <div>
              <dt>覆盖率</dt>
              <dd>{{ selected.coverage_ratio === null ? '—' : percent.format(selected.coverage_ratio) }}</dd>
            </div>
          </dl>
          <p v-if="selected.baseline_count !== null && calendar" class="detail-note">
            基准 {{ integer.format(selected.baseline_count) }} 只，取此前五个交易日峰值。达标线 {{ thresholdPercent.format(calendar.coverage_threshold) }}。
            <template v-if="(selected.coverage_ratio ?? 0) > 1">超过 100% 表示有效标的数高于基准。</template>
          </p>
          <p v-if="selected.reason === 'calendar_unverified'" class="detail-note">交易日历未核验，无法判断当日覆盖。</p>
          <p v-else-if="selected.reason === 'missing_baseline'" class="detail-note">此前五个交易日缺少可用基准，暂不计算覆盖率。</p>
          <p v-else-if="selected.status === 'pending'" class="detail-note">尚未到北京时间 {{ calendar?.scheduled_at }} 的定时导入时间。</p>
          <div class="day-actions">
            <ActionTooltip v-slot="{ descriptionId }"
                           text="后台检查所选交易日的本机日线文件、覆盖和写盘状态。不下载，也不入库。切换日期后继续，可在页头停止检测。">
              <button type="button" class="control" data-action="check-daily-files"
                      :aria-describedby="descriptionId"
                      :disabled="!selected.can_import || checkRunning || submitting || importRunning"
                      @click="inspectFiles(selected)">
                {{ checkRunning && checkingDay === selected.date ? '检测中…' : '检测通达信日线' }}
              </button>
            </ActionTooltip>
            <ActionTooltip v-slot="{ descriptionId }"
                           text="只导入所选交易日的全市场日 K。本机文件缺失或覆盖不足时，先由通达信下载，核验后再入库。">
              <button type="button" class="control control-primary" data-action="import-selected-day"
                      :aria-label="`导入所选日 K（${selected.date}，全市场）`" :aria-describedby="descriptionId"
                      :disabled="!selected.can_import || submitting || importRunning || checkRunning" @click="startImport(selected)">
                导入所选日 K
              </button>
            </ActionTooltip>
          </div>
          <KlineOperationProgress v-if="importInProgress && importInDetails" label="所选日 K 导入进度"
                                  :message="importStage" :file-progress="importProgress" :write-progress="importWriteProgress" />
          <p v-else-if="importInDetails && importFeedback" class="file-check detail-note" role="status">{{ importFeedback }}</p>
          <div class="file-check" role="status">
            <template v-if="selectedFileCheck">
              <p class="detail-note">
                <strong>{{ selectedFileCheck.status === 'ready' && !selectedFileCheck.reference_count
                  ? '通达信已找到有效日线' : fileStatuses[selectedFileCheck.status] }}</strong>
                <template v-if="selectedFileCheck.status !== 'writing'">
                  · {{ integer.format(selectedFileCheck.valid_count) }} 只有效 A 股
                  <template v-if="selectedFileCheck.reference_count">
                    · 前一交易日 {{ integer.format(selectedFileCheck.reference_count) }} 只
                  </template>
                </template>
              </p>
              <p class="detail-note">
                <template v-if="selectedFileCheck.latest_date">文件中最新日期 {{ selectedFileCheck.latest_date }} · </template>
                检测于 {{ fmtFullTime(selectedFileCheck.checked_at) }}
              </p>
            </template>
          </div>
        </template>
        <div v-else class="detail-placeholder">
          <h2>单日明细</h2>
          <p class="detail-note">选择月历上的日期，查看覆盖与导入记录。</p>
        </div>

        <div class="import-history">
          <p v-if="importTask" class="import-source" :title="importTask.source">{{ importTask.schedule }} · {{ importTask.source }}</p>
          <div class="activity-switch" role="group" aria-label="通达信记录类型">
            <button type="button" :aria-pressed="activityView === 'day'" @click="changeActivity('day')">当天导入</button>
            <button type="button" :aria-pressed="activityView === 'all'" @click="changeActivity('all')">执行记录</button>
            <button v-if="fileCheckTask" type="button" :aria-pressed="activityView === 'checks'"
              @click="changeActivity('checks')">检测记录</button>
            <button type="button" :aria-pressed="activityView === 'log'" @click="changeActivity('log')">执行日志</button>
            <button v-if="minuteTask" type="button" data-action="view-minute"
                    :aria-pressed="activityView === 'minute'" @click="changeActivity('minute')">盘后分钟</button>
          </div>
          <TaskLogList v-if="activityView === 'log'" class="import-scroll" :lines="importTask?.log ?? []" />
          <template v-else-if="activityView === 'all' || activityView === 'minute' || activityView === 'checks'">
            <template v-if="activityView === 'minute'">
              <div class="minute-actions">
                <button type="button" class="control control-primary" data-action="backfill-minute"
                        :disabled="minuteSubmitting || minuteTask?.running || selected?.status !== 'ready'"
                        @click="startMinuteBackfill(selected?.date)">{{ minuteSubmitting ? '正在启动…' : '补齐所选日' }}</button>
                <MinuteWorkflowDialog />
                <button v-if="minuteTask?.running" type="button" class="control"
                        :disabled="stopping || minuteTask.cancel_requested" @click="stopImport('tdx_minute')">停止分钟任务</button>
              </div>
              <p v-if="minuteError" class="detail-note error" role="alert">{{ minuteError }}</p>
              <p v-else-if="minuteTask?.running" class="detail-note" role="status">
                {{ minuteTask.cancel_requested ? '已请求停止，等待当前步骤结束。' : minuteTask.log?.slice(-1)[0]?.msg || '正在核验分钟数据。' }}
              </p>
              <p v-else class="detail-note">
                {{ selected?.status === 'ready' ? '补齐前三只 A 股自选的 1 分钟和 5 分钟数据。' : '请选择日线覆盖达标的交易日。' }}
              </p>
              <p v-if="minuteCoverageError" class="detail-note error" role="alert">{{ minuteCoverageError }}</p>
              <p v-else-if="minuteCoverageLoading && !minuteCoverage" class="detail-note" role="status">正在核对分钟覆盖…</p>
              <template v-else-if="minuteCoverage?.codes.length">
                <p class="detail-note">盘后分钟核对范围 {{ minuteCoverage.codes.join('、') }}</p>
                <table class="minute-coverage-table" :aria-busy="minuteCoverageLoading">
                  <caption>最近 5 个交易日分钟覆盖</caption>
                  <thead>
                    <tr><th scope="col">交易日</th><th scope="col">库内缺口</th><th scope="col">补录</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="day in minuteCoverage.days" :key="day.date" :data-minute-date="day.date">
                      <th scope="row"><time :datetime="day.date">{{ day.date }}</time></th>
                      <td>
                        <span v-if="day.missing_1m" class="minute-gap">1 分钟缺 {{ integer.format(day.missing_1m) }} 根</span>
                        <span v-if="day.missing_5m" class="minute-gap">5 分钟缺 {{ integer.format(day.missing_5m) }} 根</span>
                        <span v-if="!day.missing_1m && !day.missing_5m" class="minute-ready">已齐全</span>
                        <span v-if="day.conflict_codes.length" class="minute-gap">来源冲突 {{ day.conflict_codes.join('、') }}</span>
                      </td>
                      <td>
                        <button v-if="day.can_backfill" type="button" class="control"
                                :disabled="minuteSubmitting || minuteTask?.running || minuteCoverageLoading"
                                :aria-label="`补齐 ${day.date} 分钟数据`" @click="startMinuteBackfill(day.date)">补齐</button>
                        <span v-else-if="day.blocked_reason">{{ day.blocked_reason }}</span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </template>
              <p v-else-if="minuteCoverage" class="detail-note">自选中没有可补录的 A 股标的。</p>
            </template>
            <p v-if="historyLoading" class="detail-note" role="status">正在读取执行记录…</p>
            <p v-else-if="historyError" class="detail-note error" role="alert">{{ historyError }}</p>
            <p v-else-if="!taskHistory.length" class="detail-note">暂无执行记录。</p>
            <ol v-else class="import-list import-scroll" aria-label="通达信执行记录" tabindex="0">
              <li v-for="run in taskHistory" :key="run.id">
                <div class="import-title"><time>{{ activityView === 'minute' && run.result?.target_date ? run.result.target_date : fmtFullTime(run.started_at) }}</time><TaskStatusBadge :meta="historyStatusMeta(run)" /></div>
                <p v-if="run.error || run.result?.reason" class="import-reason">{{ run.error || run.result?.reason }}</p>
                <p v-if="activityView === 'checks' && run.result?.target_date" class="import-range">
                  核验日期 {{ run.result.target_date }}
                  <template v-if="run.result.valid_count != null"> · {{ integer.format(run.result.valid_count) }} 只有效 A 股</template>
                </p>
                <p v-if="run.result?.rows_inserted != null" class="import-range">批次写入 {{ integer.format(run.result.rows_inserted) }} 条</p>
                <template v-if="activityView === 'minute'">
                  <p v-if="run.result?.trigger === 'minute_backfill'" class="import-time">
                    手动补齐 · {{ fmtFullTime(run.started_at) }}
                  </p>
                  <p v-if="run.result?.rows_1m != null" class="import-range">
                    入库核验：1 分钟 {{ integer.format(run.result.rows_1m) }} 条 · 5 分钟 {{ integer.format(run.result.rows_5m) }} 条
                  </p>
                  <p v-if="run.result?.already_complete?.length" class="import-reason">
                    库内已齐全：{{ run.result.already_complete.join('、') }}
                  </p>
                  <p v-if="run.result?.no_trades?.length" class="import-reason">同日零成交：{{ run.result.no_trades.join('、') }}</p>
                  <p v-for="(reason, code) in run.result?.pending" :key="code" class="import-reason">{{ code }} {{ reason }}</p>
                  <p v-for="(reason, code) in run.result?.blocked" :key="`blocked-${code}`" class="import-reason">{{ code }} {{ reason }}</p>
                </template>
                <button type="button" class="control trace-detail" @click="evidenceRunId = run.id">查看执行证据</button>
              </li>
            </ol>
          </template>
          <template v-else>
            <p v-if="!selected" class="detail-note">请选择日期。</p>
            <p v-else-if="selected.status === 'closed'" class="detail-note">休市，无日线导入安排。</p>
            <p v-else-if="selected.status === 'future'" class="detail-note">该日期尚未到来。</p>
            <p v-else-if="importsLoading" class="detail-note" role="status">正在读取导入记录…</p>
            <div v-else-if="importsError" class="imports-error">
              <p class="detail-note error" role="alert">{{ importsError }}</p>
              <button type="button" class="control" @click="loadImports(selected)">重试</button>
            </div>
            <p v-else-if="!imports.length" class="detail-note">暂无可关联的导入记录。</p>
            <ol v-else class="import-list import-scroll" aria-label="通达信导入记录" tabindex="0">
              <li v-for="entry in imports" :key="entry.id">
                <div class="import-title">
                  <strong>{{ importLabel(entry) }}</strong>
                  <span class="import-status" :class="entry.status">{{ importStatus(entry) }}</span>
                </div>
                <p class="import-time">{{ entry.status === 'skipped' && entry.trigger === 'scheduled' ? '检查于' : '开始于' }} {{ entry.started_at.slice(0, 16) }}</p>
                <p v-if="entry.reason" class="import-reason">{{ entry.reason }}</p>
                <p v-if="entry.min_date && entry.max_date" class="import-range">
                  批次范围：{{ entry.min_date }}<template v-if="entry.min_date !== entry.max_date"> 至 {{ entry.max_date }}</template>
                </p>
                <p v-if="entry.rows_inserted !== null || entry.failed_codes" class="import-range">
                  <span v-if="entry.rows_inserted !== null">批次写入 {{ integer.format(entry.rows_inserted) }} 条</span>
                  <span v-if="entry.failed_codes">处理失败 {{ integer.format(entry.failed_codes) }} 只</span>
                </p>
                <button type="button" class="control trace-detail" @click="evidenceRunId = entry.id">查看执行证据</button>
              </li>
            </ol>
          </template>
        </div>
      </section>
    </div>
    <p v-if="calendar" class="as-of">北京时间 · 查询于 {{ calendar.checked_at.replace('T', ' ').slice(0, 16) }}</p>
    <TraceDrawer v-if="evidenceRunId != null" :open="true" :trace="null" :task-run-id="evidenceRunId"
      @close="evidenceRunId = undefined" />
  </section>
</template>

<style scoped>
.data-center {
  container-type: inline-size;
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  width: 100%;
  max-width: 1320px;
  margin-inline: auto;
  --coverage-ready: var(--color-down);
  --coverage-partial: var(--color-warning);
  --coverage-missing: var(--color-danger);
  --coverage-pending: var(--color-primary-hover);
  --coverage-muted: var(--color-text-muted);
}

.month-heading, .month-controls, .detail-heading, .import-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
}

h2 { font-size: var(--text-lg); line-height: 1.4; }

.file-check-task {
  margin-block-start: var(--space-2);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  line-height: 1.5;
}
.file-check-controls { display: flex; flex-wrap: wrap; align-items: end; gap: var(--space-2) var(--space-3); }
.file-check-controls .kline-operation-progress { margin-block-start: 0; }
.file-check-task .dataset-feedback { margin-block-start: var(--space-1); }
.file-check-task .error { color: var(--color-danger); }

.workspace {
  display: grid;
  flex: 1;
  min-height: 0;
  container-type: size;
  grid-template-columns: minmax(0, 1fr) minmax(285px, 31%);
  grid-template-rows: minmax(0, 1fr);
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
}
.calendar, .day-details { min-width: 0; padding: var(--space-5); }
.calendar { overflow: auto; overscroll-behavior: contain; }
.day-details {
  min-height: 0;
  overflow: clip;
  display: flex;
  flex-direction: column;
  border-inline-start: 1px solid var(--color-border);
}
.day-details > :not(.import-history) { flex: none; }
.day-details--minute { overflow-y: auto; overscroll-behavior: contain; }
.day-details--minute .import-history { flex: none; }
.day-details--minute .import-scroll { overflow: visible; max-height: none; }
.month-controls { gap: var(--space-2); }
.month-arrows { display: flex; gap: var(--space-1); }

.control {
  min-height: 34px;
  padding: 0 var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font: inherit;
  cursor: pointer;
  white-space: nowrap;
}
.control:hover:not(:disabled) { background: var(--color-surface-hover); }
.control:disabled { opacity: 0.55; cursor: default; }
.control-primary { border-color: var(--color-primary-hover); background: var(--color-primary-hover); color: white; }
.control-primary:hover:not(:disabled) { background: var(--color-primary-active); }
.day-actions, .minute-actions { display: flex; flex-wrap: wrap; gap: var(--space-2); }
.minute-coverage-table { width: 100%; border-collapse: collapse; text-align: left; font-size: var(--text-sm); }
.minute-coverage-table caption { margin-bottom: var(--space-2); text-align: left; font-weight: 600; }
.minute-coverage-table th, .minute-coverage-table td {
  padding: var(--space-1) var(--space-2);
  border-bottom: 1px solid var(--color-border);
  vertical-align: top;
}
.minute-coverage-table time { white-space: nowrap; }
.minute-gap { display: block; }
.minute-ready { color: var(--coverage-ready); }
.latest-link {
  display: inline-flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-2);
  margin-top: var(--space-3);
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  color: var(--color-text);
  background: var(--color-surface);
  font: inherit;
  font-size: var(--text-sm);
  text-align: left;
  cursor: pointer;
}
.latest-link:hover { background: var(--color-surface-hover); }
.latest-status { color: var(--status-color); font-variant-numeric: tabular-nums; }
.icon-control { display: grid; place-items: center; width: 34px; padding: 0; }
.icon-control svg {
  width: 17px;
  height: 17px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.month-summary {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2) var(--space-5);
  margin: var(--space-3) 0 var(--space-4);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.month-summary b { color: var(--status-color); font-variant-numeric: tabular-nums; }
.weekdays, .month-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: var(--space-1); }
.weekdays { margin-bottom: var(--space-2); color: var(--color-text-secondary); font-size: var(--text-sm); text-align: center; }
.ready { --status-color: var(--coverage-ready); --status-fill: var(--color-down-bg); }
.partial { --status-color: var(--coverage-partial); --status-fill: color-mix(in srgb, var(--color-warning) 10%, transparent); }
.missing { --status-color: var(--coverage-missing); --status-fill: var(--color-up-bg); }
.pending { --status-color: var(--coverage-pending); --status-fill: var(--color-primary-bg); }
.closed { --status-color: var(--coverage-muted); --status-fill: var(--color-surface-hover); }
.future { --status-color: var(--coverage-muted); --status-fill: transparent; }
.unknown { --status-color: var(--coverage-muted); --status-fill: var(--color-surface-hover); }

.day {
  min-width: 0;
  min-height: 62px;
  padding: var(--space-2);
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-1);
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  background: var(--status-fill);
  color: var(--status-color);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.day.future { border-color: var(--color-border-light); }
.day.unknown { border-color: var(--color-border); border-style: dashed; }
.day:hover { border-color: var(--status-color); }
.day[aria-pressed='true'] { border-color: var(--color-primary); box-shadow: inset 0 0 0 1px var(--color-primary); }
.day-number { font-weight: 650; font-size: var(--text-md); font-variant-numeric: tabular-nums; }
.day-markers { display: flex; flex-wrap: wrap; align-items: center; gap: 2px; font-size: var(--text-xs); font-weight: 650; }
.today-mark { color: var(--color-primary-hover); padding: 0 3px; }
.latest-mark { color: var(--color-text); background: var(--color-surface); border-radius: var(--radius-sm); padding: 0 3px; }
.day-state, .day-ratio { font-size: var(--text-xs); white-space: nowrap; }
.day-ratio { font-weight: 650; font-variant-numeric: tabular-nums; }

.calendar-footer { display: flex; flex-wrap: wrap; gap: var(--space-2) var(--space-3); margin-top: var(--space-4); }
.legend-item { display: inline-flex; gap: 5px; align-items: center; color: var(--color-text-secondary); font-size: var(--text-xs); }
.legend-item i { width: 9px; height: 9px; border-radius: 2px; background: var(--status-color); }
.legend-item.unknown i, .legend-item.future i { background: transparent; border: 1px dashed var(--status-color); }
.legend-item.future i { border-style: solid; }
.calendar-empty {
  display: grid;
  min-height: 220px;
  place-items: center;
  padding: var(--space-4);
  color: var(--color-text-secondary);
  text-align: center;
}

.detail-heading { flex-wrap: wrap; }
.detail-heading h2 { font-variant-numeric: tabular-nums; }
.day-actions { margin-top: var(--space-3); }
.file-check:not(:empty) { margin-top: var(--space-2); }
.coverage-label {
  padding: 3px 7px;
  border-radius: var(--radius-sm);
  color: var(--status-color);
  background: var(--status-fill);
  font-size: var(--text-xs);
  white-space: nowrap;
}
.coverage-values {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-3);
  margin-top: var(--space-5);
}
.coverage-values dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
.coverage-values dd {
  margin-top: var(--space-1);
  font-size: var(--text-2xl);
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}
.coverage-values dd span { font-size: var(--text-sm); font-weight: 400; color: var(--color-text-secondary); }
.detail-note, .import-range, .import-time, .import-reason {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.coverage-values ~ .detail-note, .detail-placeholder .detail-note { margin-top: var(--space-2); }
.import-history {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  margin-top: var(--space-5);
  padding-top: var(--space-4);
  border-top: 1px solid var(--color-border);
}
.import-scroll { min-height: 0; overflow: auto; overscroll-behavior: contain; }
.import-list { list-style: none; padding-inline-end: var(--space-2); }
.import-source { flex: none; color: var(--color-text-secondary); font-size: var(--text-xs); margin-bottom: var(--space-2); }
.activity-switch { display: flex; flex: none; flex-wrap: wrap; gap: var(--space-1); margin-bottom: var(--space-2); }
.activity-switch button {
  padding: var(--space-1);
  color: var(--color-text-secondary);
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  font: inherit;
  cursor: pointer;
}
.activity-switch button[aria-pressed='true'], .activity-switch button:hover {
  color: var(--color-primary-hover);
  background: var(--color-primary-bg);
}
.import-list li + li { border-top: 1px solid var(--color-border-light); margin-top: var(--space-3); padding-top: var(--space-3); }
.trace-detail { margin-block-start: var(--space-2); }
.import-time { margin-top: var(--space-1); font-variant-numeric: tabular-nums; }
.import-reason { margin-top: var(--space-1); color: var(--color-text); }
.import-range span + span::before { content: ' · '; }
.import-status { color: var(--color-text-secondary); font-size: var(--text-sm); white-space: nowrap; }
.import-status.completed { color: var(--coverage-ready); }
.import-status.running { color: var(--coverage-pending); }
.import-status.skipped, .import-status.postponed { color: var(--coverage-partial); }
.import-status.failed { color: var(--coverage-missing); }
.imports-error { display: flex; align-items: center; gap: var(--space-2); flex-wrap: wrap; }
.error { color: var(--color-danger); }
.as-of { flex: none; color: var(--color-text-muted); font-size: var(--text-xs); margin-top: var(--space-3); text-align: right; }

@container (max-width: 760px) {
  .workspace { display: block; overflow: auto; overscroll-behavior: contain; }
  .calendar, .day-details { overflow: visible; }
  .day-details { border-inline-start: 0; border-top: 1px solid var(--color-border); }
  .import-scroll { max-height: min(75cqh, 22rem); overscroll-behavior: auto; }
}
@media (max-height: 620px) {
  .workspace { display: block; overflow: auto; overscroll-behavior: contain; }
  .calendar, .day-details { overflow: visible; padding: var(--space-3); }
  .day-details { border-inline-start: 0; border-top: 1px solid var(--color-border); }
  .import-scroll { max-height: min(75cqh, 22rem); overscroll-behavior: auto; }
}
@container (max-width: 510px) {
  .calendar, .day-details { padding: var(--space-3); }
  .day { min-height: 48px; align-items: center; padding: var(--space-1) 0; text-align: center; }
  .day-ratio { display: none; }
  .day-markers { justify-content: center; }
}
@container (max-width: 1020px) {
  .latest-long { display: none; }
}
@container (max-width: 325px) {
  .month-grid, .weekdays { gap: 2px; }
  .month-heading { gap: var(--space-2); }
  .month-heading h2 { font-size: var(--text-md); }
}
</style>
