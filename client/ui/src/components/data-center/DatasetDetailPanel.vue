<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { isAxiosError } from 'axios'
import { getTaskHistory, listTasks, stopTask, triggerTask } from '@/api/tasks'
import { getCatalystEvents } from '@/api/market'
import { useOperationStore } from '@/stores/operation'
import CollectionProgressPanel from './CollectionProgressPanel.vue'
import TaskStatusBadge from './TaskStatusBadge.vue'
import { collectionScopeLabel, fmtFullTime, histDuration, historyStatusMeta, resultItems, statusMeta } from './taskFormat'
import type { CatalystEvent, CollectionScope, DataInventoryTask, TaskHistoryItem, TaskItem } from '@/types'
import DataCenterHeader from './DataCenterHeader.vue'
import NewsCalendarPanel from './NewsCalendarPanel.vue'
import NewsBackfillForm from './NewsBackfillForm.vue'
import TaskLogList from './TaskLogList.vue'
import { dataDate, rowCount, type Dataset } from './catalog'

const operations = useOperationStore()
const props = defineProps<{
  dataset: Dataset
  row?: DataInventoryTask
  inventoryLoading: boolean
  inventoryFailed: boolean
  revision: number
}>()
const emit = defineEmits<{ (e: 'collection-finished'): void; (e: 'refresh'): void }>()

const showLog = ref(false)
const history = ref<TaskHistoryItem[]>([])
const catalystEvents = ref<CatalystEvent[]>([])
const catalystLoading = ref(false)
const catalystFailed = ref(false)
const task = ref<TaskItem>()
const historyLoading = ref(true)
const historyFailed = ref(false)
const taskFailed = ref(false)
const action = ref<'start' | 'stop' | null>(null)
const actionError = ref('')
const scopeError = ref('')
const scopeValue = ref('')
const scopeStartDate = ref('')
const scopeEndDate = ref('')
const tracking = ref(false)
const newsRevision = ref(0)
const showNewsForm = ref(false)
const newsSelection = ref({ day: '', today: '' })
let request = 0
let mounted = true
let poll: ReturnType<typeof setTimeout> | undefined
const financial = computed(() => props.dataset.key === 'financial')
const macro = computed(() => props.dataset.key === 'macro')
const report = computed(() => props.dataset.key === 'report')
const calendar = computed(() => props.dataset.key === 'calendar')
const catalyst = computed(() => props.dataset.key === 'catalyst')
const news = computed(() => props.dataset.key === 'news')
const lastAttempt = computed(() => history.value.find(run => run.status !== 'running'))
const taskStatus = computed(() => task.value && (task.value.running || !historyFailed.value)
  ? statusMeta(task.value, lastAttempt.value) : null)
const activeScope = computed(() => collectionScopeLabel(props.dataset.key, task.value?.scope, task.value?.scope_options))
const collectionLabel = computed(() => report.value || calendar.value || catalyst.value ? props.dataset.label : `${props.dataset.label}数据`)
const scopeTitles: Partial<Record<Dataset['key'], string>> = {
  financial: '按股票采集', report: '按股票采集',
  macro: '按指标采集', calendar: '按日期采集', catalyst: '按机构采集',
}
const scopeTitle = computed(() => scopeTitles[props.dataset.key])
const stockScope = computed(() => financial.value || report.value)
const reportRunFields: Record<string, [string, string]> = {
  published: ['来源发布', '篇'], done: ['处理标的', '只'], recommend: ['新增评级', '条'],
  forecast: ['预测更新', '只'], failed: ['失败', '只'],
}
const calendarRunFields: Record<string, [string, string]> = {
  checked_days: ['已核对', '天'], empty_days: ['无事件', '天'], failed_days: ['未核对', '天'],
  collected: ['处理事件', '条'], actual_events: ['含公布值', '条'],
}
const catalystRunFields: Record<string, [string, string]> = {
  sources_ok: ['已核对来源', '个'], sources_failed: ['失败来源', '个'],
  saved: ['处理排期', '条'], retired: ['归档排期', '条'],
}
const newsRunFields: Record<string, [string, string]> = {
  done: ['已核对', '只'], total: ['本批目标', '只'], remaining: ['待续跑', '只'],
  saved: ['新增文章', '篇'], failed: ['失败', '只'],
  matched: ['匹配快讯', '条'], pages: ['已扫描', '页'], remaining_windows: ['待补缺口', '段'],
  unverified_windows: ['范围未核实', '段'],
}
const fastNews = computed(() => props.row?.fast_news)
const displayedCatalysts = computed(() => [...catalystEvents.value].sort((a, b) => a.event_date.localeCompare(b.event_date)))
const macroLabels = {
  cpi: 'CPI 同比', ppi: 'PPI 同比', pmi: '制造业 PMI', m2: 'M2 同比',
  social_financing: '社融单月增量', lpr_1y: '1 年期 LPR', lpr_5y: '5 年期以上 LPR',
  bond_cn_10y: '中国 10 年期国债', bond_us_10y: '美国 10 年期国债',
}
const macroRows = computed(() => {
  const latest = new Map((props.row?.macro_latest ?? []).map(item => [item.indicator, item]))
  return Object.entries(macroLabels).map(([key, label]) => ({ key, label, item: latest.get(key) }))
})

const counts = computed(() => [
  { label: props.dataset.dateLabel, value: dataDate(props.row) },
  { label: '库存条数', value: rowCount(props.row) },
  ...(props.row?.entity_count != null
    ? [{ label: news.value ? '有记录的标的' : '覆盖标的', value: `${props.row.entity_count.toLocaleString('zh-CN')} 只` }]
    : []),
])

const historyRows = computed(() => history.value.map(run => ({
  run,
  status: historyStatusMeta(run),
  scope: collectionScopeLabel(props.dataset.key, run.result?.scope, task.value?.scope_options),
  reason: run.error || (typeof run.result?.reason === 'string' ? run.result.reason : ''),
  counts: financial.value
    ? resultItems(run.result).flatMap(item => {
        if (item.key === 'collected') return [{ ...item, label: '已写入或更新', value: `${item.value} 只` }]
        if (item.key === 'skipped' && typeof run.result?.skipped === 'number') {
          return [{ ...item, label: '无可用财报', value: `${item.value} 只` }]
        }
        if (item.key === 'records_written') return [{ ...item, value: `${item.value} 期` }]
        return ['failed', 'latest_report_date', 'report_period_advanced'].includes(item.key) ? [item] : []
      })
    : macro.value
      ? resultItems(run.result).flatMap(item => {
          if (!['cpi', 'ppi', 'pmi', 'm2', 'social_financing', 'lpr', 'bond_yield'].includes(item.key)) return []
          return [{ ...item, value: run.result?.[item.key] === -1 ? '采集失败' : `${item.value} 条` }]
        })
      : resultItems(run.result).flatMap(item => {
          const fields = news.value ? newsRunFields : catalyst.value ? catalystRunFields
            : calendar.value ? calendarRunFields : reportRunFields
          const field = fields[item.key]
          return field && typeof run.result?.[item.key] === 'number'
            ? [{ ...item, label: field[0], value: `${item.value} ${field[1]}` }] : []
        }),
})))

function schedulePoll(): void {
  poll = setTimeout(() => void loadHistory(true), tracking.value ? 2500 : 15000)
}

async function loadCatalystEvents(): Promise<void> {
  if (!catalyst.value) return
  catalystLoading.value = true
  try {
    const response = await getCatalystEvents()
    if (response.code !== 200) throw new Error('排期查询失败')
    catalystEvents.value = response.data ?? []
    catalystFailed.value = false
  } catch {
    catalystFailed.value = true
  } finally {
    catalystLoading.value = false
  }
}

async function loadHistory(background = false): Promise<void> {
  clearTimeout(poll)
  const current = ++request
  if (!background) historyLoading.value = true
  // 先查运行状态，再查历史，避免任务刚结束时读到上一帧的运行记录。
  const [tasks] = await Promise.allSettled([listTasks()])
  if (current !== request) return
  const nextTask = tasks.status === 'fulfilled' && tasks.value.code === 200
    ? tasks.value.data?.tasks.find(item => item.key === props.dataset.key) : undefined
  const hadTask = !!task.value
  task.value = nextTask
  taskFailed.value = tasks.status === 'rejected' || tasks.value.code !== 200 || !tasks.value.data
  if (nextTask?.running) tracking.value = true
  const [runs] = await Promise.allSettled([getTaskHistory(props.dataset.key, 30)])
  if (current !== request) return
  const previousAttemptId = lastAttempt.value?.id
  if (runs.status === 'fulfilled' && runs.value.code === 200 && runs.value.data) {
    history.value = runs.value.data.history ?? []
    historyFailed.value = false
  } else {
    historyFailed.value = true
  }
  historyLoading.value = false
  const newAttempt = background && hadTask && previousAttemptId !== lastAttempt.value?.id
  if ((tracking.value || newAttempt) && nextTask && !nextTask.running && !historyFailed.value) {
    tracking.value = false
    if (news.value) newsRevision.value++
    emit('collection-finished')
    void loadCatalystEvents()
  }
  schedulePoll()
}

async function changeCollection(kind: 'start' | 'stop', scope?: CollectionScope): Promise<void> {
  if (action.value || !task.value || (kind === 'start' && tracking.value)) return
  if (scope && !news.value && !task.value.scope_options) return
  action.value = kind
  actionError.value = ''
  scopeError.value = ''
  const operation = kind === 'start' ? operations.start(`正在触发${props.dataset.label}任务`, 'task') : undefined
  try {
    const response = kind === 'stop' ? await stopTask(props.dataset.key)
      : scope ? await triggerTask(props.dataset.key, { scope }) : await triggerTask(props.dataset.key)
    const data = response.data
    const accepted = data && ('triggered' in data
      ? data.triggered || data.reason === 'running'
      : data.stopped || data.reason === 'not_running')
    if (response.code !== 200 || !accepted) {
      throw new Error(response.msg || (kind === 'start' ? '采集未启动。' : '停止请求未提交。'))
    }
    if (operation) operations.complete(operation, `${props.dataset.label}任务请求已提交`)
    if (!mounted) return
    tracking.value = true
    await loadHistory(true)
  } catch (error) {
    const message = isAxiosError<{ msg?: string }>(error)
      ? error.response?.data?.msg || '操作未完成，请刷新重试。'
      : error instanceof Error ? error.message : '操作未完成，请刷新重试。'
    if (operation) operations.fail(operation, message)
    if (mounted) {
      if (scope || (news.value && kind === 'start')) scopeError.value = message
      else actionError.value = message
    }
  } finally {
    action.value = null
  }
}

function selectNewsDay(day: string, today: string): void {
  newsSelection.value = { day, today }
  scopeError.value = ''
}

function submitScope(): void {
  let scope: CollectionScope
  if (stockScope.value) scope = { stock_code: scopeValue.value }
  else if (calendar.value) scope = { start_date: scopeStartDate.value, end_date: scopeEndDate.value }
  else if (macro.value) scope = { indicator: scopeValue.value }
  else scope = { source: scopeValue.value }
  void changeCollection('start', scope)
}

watch(() => props.revision, () => {
  void loadHistory()
  void loadCatalystEvents()
}, { immediate: true })
onBeforeUnmount(() => {
  mounted = false
  ++request
  clearTimeout(poll)
})
</script>

<template>
  <DataCenterHeader :title="dataset.label" :description="financial
    ? '从 QMT 本地缓存采集沪深北 A 股的可用财报。'
    : macro ? '查看各指标最近一期数据，并在发布后手动采集。'
      : report ? '查看评级变化和盈利预测；采集会核对近 7 天有新研报的股票。'
        : calendar ? '回查过去 7 天的公布值，并更新当天及未来 30 天的事件。'
          : catalyst ? '查看未来 180 天已核实的重点排期及发布机构原文。'
            : news ? '月历统计个股文章。关注快讯按持仓和自选股的证券标签采集。'
              : '查看库存、更新情况和采集记录。'">
    <template #feedback>
      <p v-if="actionError" class="dataset-feedback error" role="alert">{{ actionError }}</p>
      <p v-else-if="tracking" class="dataset-feedback" role="status">
        {{ task?.cancel_requested ? '已请求停止，等待当前采集步骤结束。'
          : task?.running ? `正在采集${collectionLabel}${activeScope ? ` · ${activeScope}` : ''}…` : '正在确认采集结果…' }}
      </p>
    </template>
    <button type="button" class="dataset-action dataset-primary collection-action"
            :disabled="!task || (!news && (task.running || tracking || !!action))"
            :aria-expanded="news ? showNewsForm : undefined" :aria-controls="news ? 'news-backfill-options' : undefined"
            @click="news ? showNewsForm = !showNewsForm : changeCollection('start')">{{ news ? '新闻补采'
              : action === 'start' ? '正在启动…' : `采集${collectionLabel}` }}</button>
    <button v-if="task?.running" type="button" class="dataset-action stop-action"
            :disabled="task.cancel_requested || !!action" @click="changeCollection('stop')">停止采集</button>
    <button type="button" class="dataset-action hub-refresh" :disabled="inventoryLoading" @click="emit('refresh')">刷新</button>
  </DataCenterHeader>
  <CollectionProgressPanel v-if="task?.running" :label="`${dataset.label}采集进度`" :progress="task.collection_progress" />
  <div class="dataset-detail">
    <section class="facts-panel" aria-label="数据库存与更新" :aria-busy="inventoryLoading" tabindex="0">
      <NewsCalendarPanel v-if="news" :revision="revision + newsRevision" @select-day="selectNewsDay" />
      <div class="panel-heading">
        <h2>{{ news ? '个股新闻库存' : '数据库存与更新' }}</h2>
      </div>
      <p v-if="inventoryFailed" class="section-note error" role="alert">无法读取数据库存。可点击刷新重试，采集记录仍可单独查看。</p>
      <p v-else-if="inventoryLoading && !row" class="section-note" role="status">正在读取数据库存…</p>
      <p v-else-if="row?.error" class="section-note error" role="alert">查询失败：{{ row.error }}</p>
      <template v-else-if="row">
        <dl class="counts">
          <div v-for="entry in counts" :key="entry.label">
            <dt>{{ entry.label }}</dt><dd>{{ entry.value }}</dd>
          </div>
        </dl>
        <dl class="facts">
          <div v-if="row.data_min_date && row.data_max_date">
            <dt>{{ dataset.key === 'calendar' || dataset.key === 'catalyst' ? '事件范围'
              : report ? '评级发布日期范围' : '数据日期范围' }}</dt>
            <dd>{{ row.data_min_date }} 至 {{ row.data_max_date }}</dd>
          </div>
          <div><dt>{{ news ? '最近全市场完成' : '最近整轮成功' }}</dt><dd>{{ fmtFullTime(row.last_success_at) }}</dd></div>
          <div v-if="row.last_ingest_at"><dt>最近入库</dt><dd>{{ fmtFullTime(row.last_ingest_at) }}</dd></div>
          <div v-if="row.expected_date"><dt>应采集日</dt><dd>{{ row.expected_date }}</dd></div>
          <template v-if="report && row.report_summary">
            <div><dt>最新预测年度</dt><dd>{{ row.report_summary.forecast_year ?? '暂无数据' }}</dd></div>
            <div><dt>有盈利预测</dt><dd>{{ row.report_summary.forecast_stocks.toLocaleString('zh-CN') }} 只</dd></div>
            <div><dt>有净利润预测</dt><dd>{{ row.report_summary.profit_stocks.toLocaleString('zh-CN') }} 只</dd></div>
          </template>
        </dl>
        <table v-if="macro" class="macro-latest" aria-label="各宏观指标最新数据">
          <thead><tr><th scope="col">指标</th><th scope="col">数据日期</th><th scope="col">最新值</th></tr></thead>
          <tbody>
            <tr v-for="{ key, label, item } in macroRows" :key="key">
              <th scope="row">{{ label }}</th>
              <td>{{ item?.period ?? '暂无数据' }}</td>
              <td>{{ item ? item.value.toLocaleString('zh-CN', { maximumFractionDigits: 4 }) + item.unit : '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-if="row.note" class="section-note">{{ row.note }}</p>
      </template>
      <p v-else-if="!inventoryLoading" class="section-note">暂无该数据的库存信息。</p>
      <template v-if="news">
        <h3 class="section-heading">关注快讯</h3>
        <p class="section-note">东方财富快讯；交易日盘中每 2 分钟检查持仓和自选，收盘后每 5 分钟补扫当日记录的缺口（截至 16:55）。</p>
        <template v-if="fastNews && !('error' in fastNews)">
          <dl class="facts source-facts">
            <div><dt>库存条数</dt><dd>{{ fastNews.row_count.toLocaleString('zh-CN') }} 条</dd></div>
            <div><dt>最新发布</dt><dd>{{ fmtFullTime(fastNews.latest_published_at) }}</dd></div>
            <div v-if="fastNews.scan_date"><dt>最近扫描日</dt><dd>{{ fastNews.scan_date }}</dd></div>
            <div v-if="fastNews.last_cutoff_at"><dt>扫描截止</dt><dd>{{ fmtFullTime(fastNews.last_cutoff_at) }}</dd></div>
            <div v-if="fastNews.watched_codes != null"><dt>关注标的</dt><dd>{{ fastNews.watched_codes }} 只</dd></div>
            <div v-if="fastNews.pending_windows != null"><dt>待补扫区间</dt><dd>{{ fastNews.pending_windows }} 段</dd></div>
          </dl>
          <p class="section-note">{{ fastNews.scan_date
            ? '待补扫区间只统计最近扫描日已记录的缺口。'
            : '暂无扫描记录，无法判断历史覆盖。' }}</p>
        </template>
        <p v-else-if="fastNews && 'error' in fastNews" class="section-note error" role="alert">{{ fastNews.error }}</p>
      </template>
      <template v-if="catalyst">
        <h3 class="section-heading">未来已核实排期</h3>
        <p v-if="catalystLoading" class="section-note" role="status">正在读取排期…</p>
        <p v-else-if="catalystFailed" class="section-note error" role="alert">无法读取排期，可点击刷新重试。</p>
        <p v-else-if="!displayedCatalysts.length" class="section-note">暂无已核实排期。</p>
        <table v-else class="macro-latest catalyst-events" aria-label="未来已核实排期">
          <thead><tr><th scope="col">日期</th><th scope="col">事件</th></tr></thead>
          <tbody>
            <tr v-for="item in displayedCatalysts" :key="item.event_date + item.title">
              <td>{{ item.event_date }}</td>
              <td><a :href="item.source_url" target="_blank" rel="noopener noreferrer">{{ item.title }}</a></td>
            </tr>
          </tbody>
        </table>
      </template>
    </section>

    <section class="runs-panel" :class="{ 'form-open': news && showNewsForm }" aria-label="采集任务与记录" :aria-busy="historyLoading">
      <div class="panel-heading">
        <h2>采集任务与记录</h2>
        <TaskStatusBadge v-if="taskStatus" :meta="taskStatus" />
      </div>
      <dl v-if="task" class="facts source-facts">
        <div><dt>数据源</dt><dd>{{ task.source }}</dd></div>
        <div><dt>{{ news ? '文章补采' : '运行计划' }}</dt><dd>{{ task.schedule }}</dd></div>
        <div v-if="news"><dt>关注快讯</dt><dd>交易日 09:00–16:00 每 2 分钟采集，15:05–16:55 每 5 分钟补缺。</dd></div>
        <div v-if="news"><dt>市场财经动态</dt><dd><RouterLink to="/impact-factors">市场观察 · 财联社快讯</RouterLink></dd></div>
      </dl>
      <p v-else-if="taskFailed" class="section-note error">无法读取采集任务。可刷新重试。</p>
      <p v-else-if="!historyLoading" class="section-note">暂无采集任务信息。</p>
      <div v-if="news" id="news-backfill-options">
        <NewsBackfillForm v-if="task && showNewsForm" :selection="newsSelection"
                          :disabled="task.running || tracking || !!action" :revision="revision + newsRevision"
                          @start="scope => changeCollection('start', scope)" @input="scopeError = ''" />
        <p v-if="showNewsForm && scopeError" class="section-note error" role="alert">{{ scopeError }}</p>
      </div>
      <details v-else-if="task?.scope_options && scopeTitle" class="collection-scope">
        <summary>{{ scopeTitle }}</summary>
        <form :aria-label="scopeTitle" method="post" @submit.prevent="submitScope" @input="scopeError = ''">
          <div v-if="stockScope" class="scope-field">
            <label for="scope-stock-code">A 股代码</label>
            <input id="scope-stock-code" v-model.trim="scopeValue" name="stock_code" type="text"
                   placeholder="例如 000001.SZ" maxlength="9" autocapitalize="characters" spellcheck="false" required>
          </div>
          <div v-else-if="calendar" class="scope-dates">
            <div class="scope-field">
              <label for="scope-start-date">开始日期</label>
              <input id="scope-start-date" v-model="scopeStartDate" name="start_date" type="date"
                     aria-describedby="scope-date-limit" required>
            </div>
            <div class="scope-field">
              <label for="scope-end-date">结束日期</label>
              <input id="scope-end-date" v-model="scopeEndDate" name="end_date" type="date"
                     :min="scopeStartDate || undefined" aria-describedby="scope-date-limit" required>
            </div>
            <p id="scope-date-limit" class="section-note">含起止当天，单次最多 38 个自然日。</p>
          </div>
          <div v-else class="scope-field">
            <label for="scope-choice">{{ macro ? '指标' : '发布机构' }}</label>
            <select id="scope-choice" v-model="scopeValue" :name="macro ? 'indicator' : 'source'" required>
              <option value="" disabled>{{ macro ? '选择指标' : '选择发布机构' }}</option>
              <option v-for="option in task.scope_options" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
          </div>
          <button class="scope-submit" type="submit" :disabled="task.running || tracking || !!action">
            采集所选范围
          </button>
          <p v-if="scopeError" class="section-note error" role="alert">{{ scopeError }}</p>
        </form>
      </details>
      <div class="run-switch" role="group" aria-label="记录类型">
        <button type="button" :aria-pressed="!showLog" @click="showLog = false">执行记录</button>
        <button type="button" :aria-pressed="showLog" @click="showLog = true">执行日志</button>
      </div>
      <TaskLogList v-if="showLog" class="record-scroll" :lines="task?.log ?? []" />
      <p v-else-if="historyLoading" class="section-note" role="status">正在读取采集记录…</p>
      <p v-else-if="historyFailed" class="section-note error" role="alert">无法读取采集记录。可刷新重试。</p>
      <p v-else-if="!historyRows.length" class="section-note">暂无采集记录。</p>
      <ol v-else class="run-list record-scroll" aria-label="最近采集记录" tabindex="0">
        <li v-for="entry in historyRows" :key="entry.run.id">
          <div class="run-heading">
            <time v-if="entry.run.started_at" :datetime="entry.run.started_at.replace(' ', 'T')">{{ fmtFullTime(entry.run.started_at) }}</time>
            <span v-else>时间未记录</span>
            <TaskStatusBadge :meta="entry.status" />
          </div>
          <p v-if="entry.run.finished_at" class="run-counts">耗时 {{ histDuration(entry.run) }}</p>
          <p v-if="entry.scope" class="run-counts">{{ entry.scope }}</p>
          <p v-if="entry.reason" class="run-reason">{{ entry.reason }}</p>
          <p v-else-if="catalyst && entry.run.result?.generated != null" class="run-counts">旧版模型采集，排期未核验。</p>
          <p v-if="(report || calendar || catalyst) && !entry.run.result?.scope?.start_date
            && entry.run.result?.window_start && entry.run.result?.window_end" class="run-counts">
            核对 {{ entry.run.result.window_start }} 至 {{ entry.run.result.window_end }}
          </p>
          <p v-if="news && entry.run.result?.collection_date" class="run-counts">补采批次 {{ entry.run.result.collection_date }}</p>
          <p v-if="entry.counts.length" class="run-counts">
            <span v-for="item in entry.counts" :key="item.key">{{ item.label }} {{ item.value }}</span>
          </p>
        </li>
      </ol>
    </section>
  </div>
</template>

<style scoped>
.dataset-detail {
  display: grid;
  flex: 1;
  min-height: 0;
  container-type: size;
  grid-template-columns: minmax(0, 1fr) minmax(300px, 1fr);
  grid-template-rows: minmax(0, 1fr);
  align-items: stretch;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface);
}
.facts-panel, .runs-panel { min-width: 0; padding: var(--space-5); }
.facts-panel { overflow: auto; }
.runs-panel {
  display: flex;
  flex-direction: column;
  min-height: 0;
  border-inline-start: 1px solid var(--color-border);
}
.runs-panel > :not(.record-scroll) { flex: none; }
.runs-panel.form-open { overflow-y: auto; }
.runs-panel.form-open .record-scroll { min-height: 9rem; }
.record-scroll { min-height: 0; overflow: auto; overscroll-behavior: contain; }
.collection-scope {
  margin-block: var(--space-3) var(--space-1);
  padding-block: var(--space-2);
  border-block: 1px solid var(--color-border-light);
}
.collection-scope summary {
  width: fit-content;
  cursor: pointer;
  color: var(--color-primary-hover);
  font-weight: 600;
}
.collection-scope form {
  display: grid;
  justify-items: start;
  gap: var(--space-2);
  margin-block-start: var(--space-2);
}
.scope-field {
  display: grid;
  gap: var(--space-1);
  min-width: 0;
  font-size: var(--text-sm);
  color: var(--color-text-secondary);
}
.scope-field input, .scope-field select {
  min-width: 0;
  width: 100%;
  min-height: 40px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--color-text-muted);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font: inherit;
  font-size: max(1rem, 1em);
}
.scope-dates {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr));
  gap: var(--space-2);
  width: min(100%, 320px);
}
.scope-dates p { grid-column: 1 / -1; margin: 0; }
.scope-submit {
  min-height: 34px;
  padding-inline: var(--space-3);
  border: 1px solid var(--color-primary-hover);
  border-radius: var(--radius-md);
  background: var(--color-primary-bg);
  color: var(--color-primary-hover);
  font: inherit;
  cursor: pointer;
}
.scope-submit:hover:not(:disabled) { background: var(--color-surface-hover); }
.scope-submit:disabled { opacity: .55; cursor: default; }
@media (pointer: coarse) {
  .scope-field input, .scope-field select, .scope-submit { min-height: 48px; }
}
.run-switch {
  display: flex;
  gap: var(--space-2);
  margin-block: var(--space-3) var(--space-2);
}
.run-switch button {
  padding: var(--space-1) var(--space-2);
  color: var(--color-text-secondary);
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  font: inherit;
  cursor: pointer;
}
.run-switch button[aria-pressed='true'], .run-switch button:hover {
  color: var(--color-primary-hover);
  background: var(--color-primary-bg);
}
.panel-heading, .run-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
}
.panel-heading h2 { font-size: var(--text-lg); line-height: 1.45; }
.section-note.error { color: var(--color-danger); }
.counts {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3) var(--space-5);
  margin-block: var(--space-5);
  padding-bottom: var(--space-4);
  border-bottom: 1px solid var(--color-border-light);
}
.counts dt, .facts dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
.counts dd { margin-top: var(--space-1); font-size: var(--text-lg); font-weight: 650; }
.counts dd, .facts dd, .run-heading time { font-variant-numeric: tabular-nums; }
.facts { display: grid; gap: var(--space-2); }
.facts div { display: grid; grid-template-columns: 82px minmax(0, 1fr); gap: var(--space-2); align-items: baseline; }
.source-facts { margin-top: var(--space-4); }
.macro-latest { width: 100%; border-collapse: collapse; margin-top: var(--space-5); font-size: var(--text-sm); }
.macro-latest th, .macro-latest td {
  padding: var(--space-2) var(--space-1);
  text-align: start;
  border-bottom: 1px solid var(--color-border-light);
}
.macro-latest thead { color: var(--color-text-secondary); }
.macro-latest tbody th { font-weight: 550; }
.macro-latest td { font-variant-numeric: tabular-nums; }
.macro-latest th:last-child, .macro-latest td:last-child { text-align: end; }
.section-heading { margin-top: var(--space-5); font-size: var(--text-sm); }
.catalyst-events { margin-top: var(--space-2); }
.catalyst-events th:last-child, .catalyst-events td:last-child { text-align: start; }
.catalyst-events td:first-child { white-space: nowrap; }
.catalyst-events a { color: var(--color-primary); text-underline-offset: 0.15em; text-decoration: underline; }
.section-note {
  margin-top: var(--space-4);
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}
.run-list {
  list-style: none;
  margin-top: 0;
  padding: 0 var(--space-3) 0 0;
}
.run-list li { padding-block: var(--space-3); border-top: 1px solid var(--color-border-light); }
.run-list li:last-child { padding-bottom: 0; }
.run-reason { margin-top: var(--space-1); overflow-wrap: anywhere; }
.run-counts {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-3);
  margin-top: var(--space-1);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
@container (max-width: 760px) {
  .dataset-detail { display: block; overflow: auto; overscroll-behavior: contain; }
  .facts-panel, .runs-panel { overflow: visible; padding: var(--space-3); }
  .runs-panel { border-inline-start: 0; border-top: 1px solid var(--color-border); }
  .record-scroll { max-height: min(75cqh, 22rem); overscroll-behavior: auto; }
}
@media (max-height: 620px) {
  .dataset-detail { display: block; overflow: auto; overscroll-behavior: contain; }
  .facts-panel, .runs-panel { overflow: visible; padding: var(--space-3); }
  .runs-panel { border-inline-start: 0; border-top: 1px solid var(--color-border); }
  .record-scroll { max-height: min(75cqh, 22rem); overscroll-behavior: auto; }
}
@container (max-width: 400px) {
  .counts { gap: var(--space-3); }
}
</style>
