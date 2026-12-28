<script setup lang="ts">
defineOptions({ name: 'LimitUpDownSection' })
/**
 * 涨跌停全景 — 涨停/跌停/炸板/板块 4 tab + 分时 sparkline + 分页 + 日期切换
 * 附：板块详情弹窗（板块 tab 行点击）由本卡片触发。
 * 数据自持：拉取 /market/limit-up-down + /market/intraday/batch + /market/sectors/*，
 * 向父页面暴露 load(refresh)（涨跌停 + 分时图）与 loadSectors(refresh)（板块）由页面统一编排加载。
 */
import { ref, computed, watch, onActivated, onDeactivated, onBeforeUnmount } from 'vue'
import { useRouter } from 'vue-router'
import {
  getLimitUpDown, getLimitUpDownByDate, getLimitUpDownDates,
  getBatchIntraday,
  getSectorRankings, getSectorPerformance, getMarketAnomalies,
} from '@/api/market'
import { marketExclusions } from '@/utils/marketSource'
import { sectionData } from './useMarketSection'
import { useOperationStore } from '@/stores/operation'
import Card from '@/components/common/Card.vue'
import Modal from '@/components/common/Modal.vue'
import SectionState from '@/components/common/SectionState.vue'
import StaleBadge from '@/components/common/StaleBadge.vue'
import MiniSparkline from '@/components/chart/MiniSparkline.vue'
import type { LimitUpDownStats, MarketAnomalies } from '@/types'

const router = useRouter()
const opStore = useOperationStore()
const refreshOpId = ref<string | null>(null)

// ── 涨跌停统计 ──
const limitUpDown = ref<LimitUpDownStats | null>(null)
const ludLoading = ref(false)
const ludError = ref('')

// ── 日期切换（历史回溯） ──
const selectedDate = ref('')  // 空 = 当天/最新
const availableDates = ref<string[]>([])
const datesError = ref('')
let listVersion = 0

// 一个榜单版本只读取可见页，不能用快照保存日补齐行情日。
const intradayPrices = ref<Record<string, number[]>>({})
const intradayLoading = ref(new Set<string>())
const intradayNotes = ref<Record<string, string>>({})
const intradayError = ref('')
let intradayRequestId = 0
let intradayTimer: ReturnType<typeof setTimeout> | null = null
let isActive = true

function cancelIntradayWork() {
  ++intradayRequestId
  if (intradayTimer) clearTimeout(intradayTimer)
  intradayTimer = null
  intradayLoading.value.clear()
  intradayError.value = ''
}

async function loadIntradayPrices(refresh = false) {
  const day = limitUpDown.value?.trade_date
  if (!isActive || !day || intradayLoading.value.size) return
  const codes = pagedStocks.value.map(s => s.code).filter(code => refresh || !intradayPrices.value[code])
  if (!codes.length) return
  const requestId = ++intradayRequestId
  intradayLoading.value = new Set(codes)
  intradayError.value = ''
  try {
    const r = await getBatchIntraday(codes, selectedDate.value || limitUpDown.value?.stale ? day : undefined)
    if (requestId !== intradayRequestId) return
    if (r.code !== 200) throw new Error(r.msg || r.message || '分时读取失败')
    if (r.msg) intradayError.value = r.msg
    for (const code of codes) {
      const prices = r.data?.[code]
      const actual = r.trade_dates?.[code]
      if (prices?.length && actual === day) {
        intradayPrices.value[code] = prices
        delete intradayNotes.value[code]
      } else {
        delete intradayPrices.value[code]
        intradayNotes.value[code] = !prices?.length ? '暂无分时' : actual ? '日期不符' : '日期不明'
      }
    }
  } catch (e: any) {
    if (requestId !== intradayRequestId) return
    intradayError.value = e.message
    for (const code of codes) {
      delete intradayPrices.value[code]
      intradayNotes.value[code] = '读取失败'
    }
  } finally {
    if (requestId === intradayRequestId) intradayLoading.value.clear()
  }
}

const activeLimitTab = ref<'up' | 'down' | 'blown' | 'sector' | 'distribution' | 'anomaly'>('up')

const activeTabStocks = computed(() => {
  if (!limitUpDown.value) return []
  if (activeLimitTab.value === 'up') return limitUpDown.value.limit_up.stocks
  if (activeLimitTab.value === 'down') return limitUpDown.value.limit_down.stocks
  if (activeLimitTab.value === 'sector' || activeLimitTab.value === 'distribution'
      || activeLimitTab.value === 'anomaly') return []
  return (limitUpDown.value as LimitUpDownStats).blown_up?.stocks || []
})

// ── 分页 ──
const currentPage = ref(1)
const pageSize = 10

const totalPages = computed(() => Math.max(1, Math.ceil(activeTabStocks.value.length / pageSize)))

const pagedStocks = computed(() => {
  const start = (currentPage.value - 1) * pageSize
  return activeTabStocks.value.slice(start, start + pageSize)
})

function goPage(page: number) {
  if (page >= 1 && page <= totalPages.value) {
    currentPage.value = page
  }
}

// 切换 Tab 或翻页时重置分时图加载
function scheduleIntradayLoad() {
  cancelIntradayWork()
  if (!isActive || !limitUpDown.value?.trade_date || !pagedStocks.value.length) return
  intradayTimer = setTimeout(() => {
    intradayTimer = null
    void loadIntradayPrices()
  }, 100)
}

const anomalies = ref<MarketAnomalies | null>(null)
const anomalyLoading = ref(false)
const anomalyDate = ref('')
const anomalyError = ref('')
let anomalyRequest = 0
let anomalyTimer: ReturnType<typeof setInterval> | null = null

async function loadAnomalies(): Promise<void> {
  if (!isActive || anomalyLoading.value) return
  const request = ++anomalyRequest
  anomalyLoading.value = true
  anomalyError.value = ''
  try {
    const r = await getMarketAnomalies(anomalyDate.value || undefined)
    if (request !== anomalyRequest) return
    if (r.code === 200 && r.data) anomalies.value = r.data
    else anomalyError.value = '异动读取失败'
  } catch {
    if (request === anomalyRequest) anomalyError.value = '异动读取失败'
  } finally {
    if (request === anomalyRequest) anomalyLoading.value = false
  }
}

function stopAnomalyRefresh(): void {
  if (anomalyTimer) clearInterval(anomalyTimer)
  anomalyTimer = null
}

function startAnomalyRefresh(): void {
  stopAnomalyRefresh()
  if (anomalyDate.value || selectedDate.value || limitUpDown.value?.stale || !limitUpDown.value?.is_trading_time) return
  anomalyTimer = setInterval(loadAnomalies, 15000)
}

watch(anomalyDate, () => {
  ++anomalyRequest
  anomalyLoading.value = false
  anomalies.value = null
  void loadAnomalies()
  startAnomalyRefresh()
})

watch(activeLimitTab, (tab) => {
  currentPage.value = 1
  scheduleIntradayLoad()
  stopAnomalyRefresh()
  if (tab === 'anomaly') {
    void loadAnomalies()
    startAnomalyRefresh()
  }
})

watch(currentPage, scheduleIntradayLoad)

// ── sparkline 定时刷新（交易时段 30 秒，非交易时段不刷新） ──
let sparklineTimer: ReturnType<typeof setInterval> | null = null

function startSparklineRefresh() {
  stopSparklineRefresh()
  if (selectedDate.value || limitUpDown.value?.stale || !limitUpDown.value?.is_trading_time) return
  sparklineTimer = setInterval(() => {
    if (document.visibilityState !== 'hidden') void loadIntradayPrices(true)
  }, 30000)
}

function stopSparklineRefresh() {
  if (sparklineTimer) {
    clearInterval(sparklineTimer)
    sparklineTimer = null
  }
}

async function load(refresh = false) {
  const version = ++listVersion
  const date = selectedDate.value
  cancelIntradayWork()
  stopSparklineRefresh()
  ludLoading.value = true
  ludError.value = ''
  try {
    if (!availableDates.value.length || refresh) {
      try {
        const dr = await getLimitUpDownDates()
        if (version !== listVersion) return
        availableDates.value = sectionData(dr) ?? []
        datesError.value = ''
      } catch (e: any) {
        if (version !== listVersion) return
        datesError.value = '快照日期读取失败，' + e.message
      }
    }
    const r = date ? await getLimitUpDownByDate(date) : await getLimitUpDown(refresh)
    if (version !== listVersion) return
    const data = sectionData(r)
    if (!data) throw new Error(r.message || '获取涨跌停统计失败')
    limitUpDown.value = data
    intradayPrices.value = {}
    intradayNotes.value = {}
    currentPage.value = Math.min(currentPage.value, totalPages.value)
    scheduleIntradayLoad()
    startSparklineRefresh()
    if (activeLimitTab.value === 'anomaly') {
      void loadAnomalies()
      startAnomalyRefresh()
    }
    return datesError.value
  } catch (e: any) {
    if (version !== listVersion) return
    limitUpDown.value = null
    ludError.value = e.message || '请求失败'
    return ludError.value
  } finally {
    if (version === listVersion) ludLoading.value = false
  }
}

function onDateChange() {
  currentPage.value = 1
  limitUpDown.value = null
  intradayPrices.value = {}
  intradayNotes.value = {}
  void load()
}

// ── 板块涨跌幅排名 ──
interface SectorRankItem {
  name: string
  type: string
  change_pct: number
  amount?: number
  lead_stock?: string
  lead_stock_pct?: number
}

interface SectorDetail extends SectorRankItem {
  code: string
  member_count: number
  up_count: number
  down_count: number
  top_gainers: Array<{ code: string; change_pct: number; last_price: number }>
  top_losers: Array<{ code: string; change_pct: number; last_price: number }>
}

const sectorRankings = ref<SectorRankItem[]>([])
const sectorDate = ref('')
const sectorDetailDate = ref('')
let detailVersion = 0
const sectorsLoading = ref(false)
const sectorsError = ref('')
const showSectorModal = ref(false)
const sectorDetail = ref<SectorDetail | null>(null)
const sectorDetailError = ref('')

// 板块分页+排序
const sectorPage = ref(1)
const sectorPageSize = 10
const sectorSortKey = ref<'change_pct' | 'name' | 'amount'>('change_pct')
const sectorSortOrder = ref<'asc' | 'desc'>('desc')

const sortedSectors = computed(() => {
  const data = [...sectorRankings.value]
  const key = sectorSortKey.value
  const order = sectorSortOrder.value
  data.sort((a, b) => {
    const va = a[key] ?? (key === 'name' ? '' : 0)
    const vb = b[key] ?? (key === 'name' ? '' : 0)
    if (key === 'name') return order === 'asc' ? String(va).localeCompare(String(vb)) : String(vb).localeCompare(String(va))
    return order === 'asc' ? Number(va) - Number(vb) : Number(vb) - Number(va)
  })
  return data
})

const pagedSectors = computed(() => {
  const start = (sectorPage.value - 1) * sectorPageSize
  return sortedSectors.value.slice(start, start + sectorPageSize)
})

const totalSectorPages = computed(() => Math.max(1, Math.ceil(sortedSectors.value.length / sectorPageSize)))

function toggleSectorSort(key: 'change_pct' | 'name' | 'amount') {
  if (sectorSortKey.value === key) {
    sectorSortOrder.value = sectorSortOrder.value === 'desc' ? 'asc' : 'desc'
  } else {
    sectorSortKey.value = key
    sectorSortOrder.value = 'desc'
  }
  sectorPage.value = 1
}

function goSectorPage(page: number) {
  if (page >= 1 && page <= totalSectorPages.value) {
    sectorPage.value = page
  }
}

function sortArrow(key: string): string {
  if (sectorSortKey.value !== key) return ''
  return sectorSortOrder.value === 'desc' ? ' ↓' : ' ↑'
}

async function loadSectors(refresh = false) {
  if (sectorsLoading.value) return
  sectorsLoading.value = true
  sectorsError.value = ''
  try {
    const r = await getSectorRankings(50, refresh)
    if (r.code === 200 && r.data) {
      sectorRankings.value = r.data
      sectorDate.value = r.as_of || ''
      sectorPage.value = Math.min(sectorPage.value, totalSectorPages.value)
      return
    }
    sectorsError.value = r.msg || '板块排名暂不可用'
  } catch {
    sectorsError.value = '板块排名请求失败，请稍后重试'
  } finally {
    if (sectorsError.value) {
      sectorRankings.value = []
      sectorDate.value = ''
      sectorPage.value = 1
    }
    sectorsLoading.value = false
  }
  return sectorsError.value
}

function stopBackgroundWork() {
  stopSparklineRefresh()
  ++listVersion
  ++anomalyRequest
  ++detailVersion
  showSectorModal.value = false
  anomalyLoading.value = false
  ludLoading.value = false
  cancelIntradayWork()
}

onActivated(() => {
  isActive = true
})

onDeactivated(() => {
  isActive = false
  stopAnomalyRefresh()
  stopBackgroundWork()
})

onBeforeUnmount(() => {
  isActive = false
  stopAnomalyRefresh()
  stopBackgroundWork()
})

async function refresh() {
  if (refreshOpId.value) return
  refreshOpId.value = opStore.start('刷新涨跌停全景', 'ui', 'market', '涨跌停全景')
  try {
    const error = await load(true)
    if (error) opStore.fail(refreshOpId.value, error)
    else opStore.complete(refreshOpId.value)
  } catch (e: any) {
    opStore.fail(refreshOpId.value, e.message || '刷新失败')
  } finally {
    refreshOpId.value = null
  }
}

defineExpose({ load, loadSectors, refresh })

async function showSectorDetail(s: SectorRankItem) {
  const version = ++detailVersion
  showSectorModal.value = true
  sectorDetailDate.value = ''
  sectorDetail.value = null
  sectorDetailError.value = ''
  try {
    const r = await getSectorPerformance(s.name)
    if (version !== detailVersion) return
    sectorDetailDate.value = r.as_of || ''
    if (r.code === 200 && r.data) {
      sectorDetail.value = r.data
      return
    }
    sectorDetailError.value = r.msg || '板块详情暂不可用'
  } catch {
    if (version === detailVersion) sectorDetailError.value = '板块详情请求失败，请稍后重试'
  }
}

function goToStock(code: string) {
  router.push(`/stock/${code}`)
}

function formatVolume(v: number | undefined) {
  if (v == null) return '--'
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿'
  if (v >= 1e4) return (v / 1e4).toFixed(0) + '万'
  return v.toString()
}
</script>

<template>
  <!-- ── 涨跌停全景 ── -->
  <Card title="涨跌停全景" class="limit-card">
    <template #extra>
      <StaleBadge :stale="limitUpDown?.stale" :as-of="limitUpDown?.as_of" :date-basis="limitUpDown?.date_basis" />
      <span v-if="limitUpDown?.trade_date" class="data-date-tag">行情日 {{ limitUpDown.trade_date }} {{ limitUpDown.timestamp }}</span>
      <select v-if="availableDates.length && activeLimitTab !== 'anomaly'" v-model="selectedDate"
        class="date-select" aria-label="涨跌停快照保存日期" @change="onDateChange">
        <option value="">最新快照</option>
        <option v-for="d in availableDates" :key="d" :value="d">{{ d }}</option>
      </select>
      <button class="card-refresh-btn" @click="refresh" :disabled="refreshOpId !== null || ludLoading">
        <span v-if="refreshOpId" class="refresh-spinner"></span>
        <span v-else>刷新</span>
      </button>
    </template>

    <!-- 三态统一（P2-5）：数据为 null 时展示空态文案而非空白 -->
    <SectionState
      :loading="ludLoading"
      :error="ludError"
      :empty="!limitUpDown"
      empty-text="暂无涨跌停数据"
      loading-text="扫描全市场..."
    />

    <div v-if="datesError" role="alert" class="trading-notice">{{ datesError }}</div>
    <div v-if="limitUpDown && (!limitUpDown.trade_date || limitUpDown.trade_date_warning)" class="trading-notice">
      {{ limitUpDown.trade_date_warning || '行情日未核实，不显示分时图' }}
    </div>
    <div v-if="limitUpDown" class="scope-note">
      <span v-if="limitUpDown.sample_count">{{ limitUpDown.universe }} {{ limitUpDown.sample_count }} 只</span>
      <span v-if="limitUpDown.excluded_count">{{ marketExclusions(limitUpDown) }}</span>
      <span v-if="!selectedDate && !limitUpDown.is_trading_time && !limitUpDown.stale">非交易时段，显示最近快照</span>
    </div>

    <div class="limit-grid">
      <!-- 核心指标行 -->
      <div v-if="limitUpDown" class="limit-metrics">
        <div class="metric up">
          <span class="metric-label">涨停</span>
          <span class="metric-value">{{ limitUpDown.limit_up.count }}</span>
        </div>
        <div class="metric down">
          <span class="metric-label">跌停</span>
          <span class="metric-value">{{ limitUpDown.limit_down.count }}</span>
        </div>
        <div class="metric">
          <span class="metric-label">涨跌停比</span>
          <span v-if="limitUpDown.ratio == null" title="没有跌停样本，无法计算比值" class="metric-value">--</span>
          <span v-else class="metric-value" :class="limitUpDown.ratio >= 2 ? 'up' : limitUpDown.ratio < 0.5 ? 'down' : ''">
            {{ limitUpDown.ratio.toFixed(1) }}
          </span>
        </div>
        <div class="metric">
          <span class="metric-label">炸板</span>
          <span class="metric-value warn">{{ limitUpDown.blown_up_count }}</span>
        </div>
        <div class="metric">
          <span class="metric-label">炸板率</span>
          <span class="metric-value warn">{{ (limitUpDown.blown_up_rate * 100).toFixed(1) }}%</span>
        </div>
      </div>

      <!-- Tab 切换栏 -->
      <div class="limit-tabs">
        <button
          class="tab-btn"
          :class="{ active: activeLimitTab === 'up' }"
          @click="activeLimitTab = 'up'"
        >
          涨停榜 <span class="tab-count">{{ limitUpDown?.limit_up.count }}</span>
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeLimitTab === 'down' }"
          @click="activeLimitTab = 'down'"
        >
          跌停榜 <span class="tab-count">{{ limitUpDown?.limit_down.count }}</span>
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeLimitTab === 'blown' }"
          @click="activeLimitTab = 'blown'"
        >
          炸板榜 <span class="tab-count">{{ limitUpDown?.blown_up_count }}</span>
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeLimitTab === 'sector' }"
          @click="activeLimitTab = 'sector'"
        >
          板块 <span v-if="!sectorsError" class="tab-count">{{ sectorRankings.length }}</span>
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeLimitTab === 'distribution' }"
          @click="activeLimitTab = 'distribution'"
        >
          行业分布 <span class="tab-count">{{ limitUpDown?.sector_distribution?.length || 0 }}</span>
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeLimitTab === 'anomaly' }"
          @click="activeLimitTab = 'anomaly'"
        >
          异动 <span class="tab-count">{{ anomalies?.events?.length || 0 }}</span>
        </button>
      </div>

      <!-- 个股列表表格（非板块 tab） -->
      <div v-if="limitUpDown && !['sector', 'distribution', 'anomaly'].includes(activeLimitTab)" class="limit-table-wrap">
        <div v-if="intradayError" class="trading-notice" role="alert">{{ intradayError }}</div>
        <table v-if="pagedStocks.length > 0" class="limit-table">
          <thead>
            <tr>
              <th class="col-rank-l">#</th>
              <th class="col-stock">股票</th>
              <th class="col-industry">行业</th>
              <th class="col-chart">分时</th>
              <th class="col-pct">涨跌幅</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="(s, i) in pagedStocks"
              :key="s.code"
              class="limit-row"
              tabindex="0"
              @keydown.enter="goToStock(s.code)"
              @click="goToStock(s.code)"
            >
              <td class="col-rank-l">{{ (currentPage - 1) * pageSize + i + 1 }}</td>
              <td class="cell-stock">
                <div class="stock-main">{{ s.name || s.code }}</div>
                <div class="stock-sub">{{ s.code }}</div>
              </td>
              <td class="cell-industry">{{ s.sector || '--' }}</td>
              <td class="cell-chart">
                <MiniSparkline v-if="intradayPrices[s.code]?.length" :prices="intradayPrices[s.code]!" :width="60" :height="22" />
                <div v-else-if="intradayLoading.has(s.code)" class="sparkline-loading">
                  <div class="spinner-mini"></div>
                </div>
                <span v-else class="chart-na">{{ intradayNotes[s.code] || '--' }}</span>
              </td>
              <td class="cell-pct" :class="s.change_pct >= 0 ? 'up' : 'down'">
                {{ s.change_pct >= 0 ? '+' : '' }}{{ s.change_pct.toFixed(2) }}%
              </td>
            </tr>
          </tbody>
        </table>
        <SectionState v-else empty />

        <!-- 分页 -->
        <div v-if="totalPages > 1" class="pagination">
          <button class="page-btn" :disabled="currentPage <= 1" @click="goPage(currentPage - 1)">上一页</button>
          <span class="page-info">{{ currentPage }} / {{ totalPages }}</span>
          <button class="page-btn" :disabled="currentPage >= totalPages" @click="goPage(currentPage + 1)">下一页</button>
        </div>
      </div>

      <!-- 行业涨跌停分布（全市场聚合） -->
      <div v-if="activeLimitTab === 'distribution'" class="sector-pane">
        <SectionState v-if="!limitUpDown?.sector_distribution?.length" empty
                      empty-text="暂无行业涨跌停分布数据" />
        <div v-else class="sector-table-wrap">
          <table class="sector-table">
            <thead>
              <tr>
                <th>行业</th><th>涨停</th><th>跌停</th><th>炸板</th>
                <th>占涨停比</th><th>领涨股</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in limitUpDown?.sector_distribution" :key="row.sector">
                <td>{{ row.sector }}</td>
                <td class="up">{{ row.limit_up_count }}</td>
                <td class="down">{{ row.limit_down_count }}</td>
                <td>{{ row.blown_up_count }}</td>
                <td>{{ (row.limit_up_ratio * 100).toFixed(1) }}%</td>
                <td>
                  <span v-if="row.leader_code">{{ row.leader_name || row.leader_code }}
                    <b class="up">+{{ row.leader_change_pct?.toFixed(2) }}%</b>
                  </span>
                  <span v-else>--</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div v-if="activeLimitTab === 'anomaly'" class="sector-pane">
        <div class="sector-toolbar">
          <label>交易日 <input v-model="anomalyDate" type="date" aria-label="异动交易日" /></label>
          <span class="anomaly-meta" role="status">
            <span v-if="anomalies?.trade_date">{{ anomalies.trade_date }} · 国金 QMT</span>
            <span v-if="anomalies?.timestamp"> · 检查 {{ anomalies.timestamp }} · 有效 {{ anomalies.scanned }} 只</span>
            <span v-if="anomalies?.missing_limits"> · {{ anomalies.missing_limits }} 只涨跌停价待核验</span>
          </span>
          <button class="btn-text" @click="loadAnomalies" :disabled="anomalyLoading">刷新异动</button>
        </div>
        <SectionState v-if="anomalyLoading && !anomalies" loading loading-text="正在读取异动" />
        <SectionState v-else-if="anomalyError" :error="anomalyError" />
        <div v-else-if="anomalies?.events?.length" class="sector-table-wrap">
          <table class="sector-table">
            <thead><tr><th>类型</th><th>股票</th><th>现价</th><th>涨跌幅</th><th>说明</th><th>观测</th><th>源时间</th></tr></thead>
            <tbody>
              <tr v-for="e in anomalies.events" :key="e.stock_code + e.type + (e.source_at || e.detected_at)"
                  class="limit-row" @click="goToStock(e.stock_code)">
                <td><span class="anomaly-badge" :data-type="e.type">{{ e.label }}</span></td>
                <td>{{ e.stock_name || e.stock_code }} <small>{{ e.stock_code }}</small></td>
                <td>{{ e.last_price.toFixed(2) }}</td>
                <td :class="e.change_pct >= 0 ? 'up' : 'down'">
                  {{ e.change_pct >= 0 ? '+' : '' }}{{ e.change_pct.toFixed(2) }}%
                </td>
                <td>
                  <span v-if="e.delta_pct != null">区间变化 {{ e.delta_pct >= 0 ? '+' : '' }}{{ e.delta_pct.toFixed(2) }}%</span>
                  <span v-else-if="e.volume_ratio != null">量能 {{ e.volume_ratio.toFixed(1) }}×</span>
                  <span v-else>状态变化</span>
                </td>
                <td>{{ e.detected_at }}</td>
                <td>{{ e.source_at?.slice(11, 23) || '时间缺失' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <SectionState v-else empty :empty-text="
          anomalies?.status === 'source_unavailable' ? '最近一次 QMT 快照不可用'
            : anomalies?.status === 'available' ? '已采集，暂无异动' : '该交易日暂无异动采集记录'
        " />
      </div>

      <!-- 板块涨跌幅排名（板块 tab） -->
      <div v-if="activeLimitTab === 'sector'" class="sector-pane">
        <div class="sector-toolbar">
          <span>板块行情日 {{ sectorDate || '未核实' }}，不随榜单日期切换</span>
          <button class="btn-text" @click="loadSectors(true)" :disabled="sectorsLoading">
            {{ sectorsLoading ? '加载中...' : '刷新' }}
          </button>
        </div>
        <SectionState v-if="sectorsLoading || sectorsError" :loading="sectorsLoading"
                      :error="sectorsError" loading-text="加载板块数据..." />
        <div v-else-if="sectorRankings.length > 0" class="sector-table-wrap">
          <table class="sector-table">
            <thead>
              <tr>
                <th class="col-rank">#</th>
                <th class="col-sector sortable" @click="toggleSectorSort('name')">板块{{ sortArrow('name') }}</th>
                <th class="col-type">类型</th>
                <th class="col-pct-r sortable" @click="toggleSectorSort('change_pct')">涨跌幅{{ sortArrow('change_pct') }}</th>
                <th class="col-amount sortable" @click="toggleSectorSort('amount')">成交额{{ sortArrow('amount') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(s, i) in pagedSectors" :key="s.name" class="sector-row" @click="showSectorDetail(s)">
                <td class="col-rank">{{ (sectorPage - 1) * sectorPageSize + i + 1 }}</td>
                <td class="col-sector">
                  <span class="sector-name">{{ s.name }}</span>
                </td>
                <td class="col-type">
                  <span class="type-tag" :class="s.type">{{ s.type === 'industry' ? '行业' : s.type === 'concept' ? '概念' : '地域' }}</span>
                </td>
                <td class="col-pct-r" :class="s.change_pct > 0 ? 'up' : s.change_pct < 0 ? 'down' : ''">
                  {{ s.change_pct == null ? '--' : (s.change_pct > 0 ? '+' : '') + s.change_pct.toFixed(2) + '%' }}
                </td>
                <td class="col-amount">{{ formatVolume(s.amount) }}</td>
              </tr>
            </tbody>
          </table>
          <!-- 分页 -->
          <div v-if="totalSectorPages > 1" class="pagination">
            <button class="page-btn" :disabled="sectorPage <= 1" @click="goSectorPage(sectorPage - 1)">上一页</button>
            <span class="page-info">{{ sectorPage }} / {{ totalSectorPages }}</span>
            <button class="page-btn" :disabled="sectorPage >= totalSectorPages" @click="goSectorPage(sectorPage + 1)">下一页</button>
          </div>
        </div>
        <SectionState v-else empty />
      </div>
    </div>
  </Card>

  <!-- ── 板块详情弹窗 ── -->
  <Modal v-model:show="showSectorModal" :title="sectorDetail?.name || '板块详情'">
    <div v-if="sectorDetail">
      <span v-if="sectorDetailDate" class="scope-note">板块行情日 {{ sectorDetailDate }}</span>
      <div class="sd-metrics">
        <div class="sd-cell">
          <span class="sd-label">涨跌幅</span>
          <span class="sd-value" :class="(sectorDetail.change_pct || 0) >= 0 ? 'up' : 'down'">
            {{ (sectorDetail.change_pct || 0) >= 0 ? '+' : '' }}{{ (sectorDetail.change_pct || 0).toFixed(2) }}%
          </span>
        </div>
        <div class="sd-cell">
          <span class="sd-label">上涨/下跌</span>
          <span class="sd-value"><span class="up">{{ sectorDetail.up_count }}</span>/<span class="down">{{ sectorDetail.down_count }}</span></span>
        </div>
        <div class="sd-cell">
          <span class="sd-label">成交额</span>
          <span class="sd-value">{{ formatVolume(sectorDetail.amount) }}</span>
        </div>
      </div>

      <h4 v-if="sectorDetail.top_gainers?.length" style="margin:12px 0 6px;font-size:13px">领涨股</h4>
      <div v-if="sectorDetail.top_gainers?.length" class="sd-stocks">
        <div v-for="st in sectorDetail.top_gainers" :key="st.code" class="sd-stock" @click="goToStock(st.code)">
          <span class="sd-stock-code">{{ st.code }}</span>
          <span class="sd-stock-pct" :class="(st.change_pct || 0) >= 0 ? 'up' : 'down'">
            {{ (st.change_pct || 0) >= 0 ? '+' : '' }}{{ (st.change_pct || 0).toFixed(2) }}%
          </span>
        </div>
      </div>

      <h4 v-if="sectorDetail.top_losers?.length" style="margin:12px 0 6px;font-size:13px">领跌股</h4>
      <div v-if="sectorDetail.top_losers?.length" class="sd-stocks">
        <div v-for="st in sectorDetail.top_losers" :key="st.code" class="sd-stock" @click="goToStock(st.code)">
          <span class="sd-stock-code">{{ st.code }}</span>
          <span class="sd-stock-pct" :class="(st.change_pct || 0) >= 0 ? 'up' : 'down'">
            {{ (st.change_pct || 0) >= 0 ? '+' : '' }}{{ (st.change_pct || 0).toFixed(2) }}%
          </span>
        </div>
      </div>
    </div>
    <SectionState v-else :error="sectorDetailError" :loading="!sectorDetailError" loading-text="加载中..." />
  </Modal>
</template>

<style scoped>
/* ── 涨跌停卡片 ── */
.limit-card {
  font-size: 13px;
}

.limit-grid {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.limit-metrics {
  display: flex;
  gap: 8px;
}

.metric {
  display: flex;
  flex-direction: column;
  align-items: center;
  flex: 1;
  padding: 8px 4px;
  background: var(--color-bg);
  border-radius: var(--radius-md);
  min-width: 0;
}

.metric-label {
  font-size: 11px;
  color: var(--color-text-secondary);
  margin-bottom: 4px;
}

.metric-value {
  font-size: 20px;
  font-weight: 700;
}

.metric-value.warn { color: var(--color-warning); }

/* ── Tab 切换栏 ── */
.limit-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  border-bottom: 1px solid var(--color-border);
  padding-bottom: 0;
}

.tab-btn {
  padding: 6px 14px;
  border: none;
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  transition: all 0.15s;
  white-space: nowrap;
}

.tab-btn:hover {
  color: var(--color-text);
}

.tab-btn.active {
  color: var(--color-primary);
  border-bottom-color: var(--color-primary);
  font-weight: 600;
}

.tab-count {
  font-weight: 400;
  font-size: 11px;
  opacity: 0.7;
  margin-left: 2px;
}

/* ── 表格 ── */
.limit-table-wrap {
  min-width: 0;
  overflow-x: auto;
  min-height: 60px;
}

.limit-table {
  min-width: 390px;
  width: 100%;
  table-layout: fixed;
  border-collapse: collapse;
  font-size: 13px;
}

.limit-table th {
  padding: 8px 6px;
  text-align: center;
  font-weight: 600;
  color: var(--color-text-secondary);
  border-bottom: 1px solid var(--color-border);
  white-space: nowrap;
}

.limit-table td {
  padding: 6px;
  border-bottom: 1px solid var(--color-border);
  text-align: center;
}

.limit-row {
  cursor: pointer;
  transition: background 0.1s;
}

.limit-row:hover {
  background: var(--color-hover);
}

.col-rank-l { width: 5%; color: var(--color-text-secondary); font-size: 12px; }
.col-stock { width: 33%; }
.col-industry { width: 18%; }
.col-pct { width: 20%; text-align: center; font-weight: 600; font-family: monospace; font-size: 14px; }

.col-chart {
  text-align: center;
  width: 76px;
}

/* ── 股票列：名称在上，代码在下 ── */
.cell-stock {
  text-align: center;
  line-height: 1.4;
}

.stock-main {
  font-weight: 500;
  font-size: 13px;
  color: var(--color-text);
}

.stock-sub {
  font-size: 11px;
  color: var(--color-text-secondary);
  font-family: monospace;
}

/* ── 行业列 ── */
.cell-industry {
  color: var(--color-text-secondary);
  font-size: 12px;
}

/* ── 分时图列 ── */
.cell-chart {
  padding: 4px 8px;
}

.chart-na {
  color: var(--color-text-secondary);
  font-size: 11px;
}

/* ── 分时图加载动画 ── */
.anomaly-meta { color: var(--color-text-muted); font-size: var(--text-xs); }
.anomaly-badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: var(--text-xs); background: var(--color-surface-alt); color: var(--color-text-secondary); white-space: nowrap; }
.anomaly-badge[data-type="quick_rise"], .anomaly-badge[data-type="limit_up"] { background: #fef2f2; color: #b42318; }
.anomaly-badge[data-type="quick_fall"], .anomaly-badge[data-type="limit_down"] { background: #ecfdf3; color: #157347; }
.anomaly-badge[data-type="open_board"], .anomaly-badge[data-type="open_down"] { background: #fff7ed; color: #b45309; }
.anomaly-badge[data-type="volume_surge"] { background: #eff6ff; color: #1a73e8; }
.sparkline-loading {
  display: flex;
  align-items: center;
  justify-content: center;
}

.spinner-mini {
  width: 12px;
  height: 12px;
  border: 2px solid #e0e0e0;
  border-top-color: #1a73e8;
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}

@keyframes spin {
  to { transform: rotate(360deg); }
}

/* ── 涨跌幅列 ── */
.cell-pct {
  text-align: center;
  font-weight: 600;
  font-family: monospace;
  font-size: 14px;
}

/* ── 分页 ── */
.pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 12px 0 4px;
}

.page-btn {
  padding: 4px 12px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: transparent;
  color: var(--color-text);
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  transition: all 0.15s;
}

.page-btn:hover:not(:disabled) {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.page-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.page-info {
  font-size: 12px;
  color: var(--color-text-secondary);
}

.scope-note { display: flex; flex-wrap: wrap; gap: 4px 12px; color: var(--color-text-secondary); font-size: 12px; margin-bottom: 8px; }
.trading-notice {
  padding: 10px 14px;
  background: rgba(243, 156, 18, 0.08);
  border-radius: var(--radius-md);
  color: var(--color-warning);
  font-size: 12px;
  margin-bottom: 0;
}

/* ── 日期选择器 ── */
.data-date-tag {
  display: inline-block;
  padding: 2px 8px;
  background: rgba(52, 152, 219, 0.1);
  color: var(--color-primary-active);
  border-radius: var(--radius-md);
  font-size: 11px;
  margin-right: 6px;
  font-family: monospace;
}

.date-select {
  padding: 3px 8px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: transparent;
  color: var(--color-text-secondary);
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  margin-right: 6px;
}

.date-select:focus {
  outline: none;
  border-color: var(--color-primary);
}

/* ── 按钮变体 ── */
.btn-text {
  padding: 4px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  transition: all 0.15s;
}

.btn-text:hover {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.btn-text:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* ── 涨跌共用 ── */
.up { color: #e74c3c; }
.down { color: #27ae60; }

/* ── 按钮 ── */
.btn-primary {
  padding: 8px 18px;
  border: none;
  border-radius: var(--radius-md);
  background: var(--color-primary);
  color: #fff;
  cursor: pointer;
  font-size: 13px;
  font-family: inherit;
  white-space: nowrap;
  transition: opacity 0.15s;
}

.btn-primary:hover { opacity: 0.85; }
.btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }

/* ── 板块涨跌幅排名（tab 内） ── */
.sector-pane { display: flex; flex-direction: column; gap: 8px; }
.sector-toolbar { display: flex; justify-content: flex-end; }
.sector-table-wrap { overflow-x: auto; }

.sector-table { min-width: 540px; width: 100%; table-layout: fixed; border-collapse: collapse; font-size: 13px; }
.sector-table th {
  padding: 8px 6px;
  text-align: center;
  font-weight: 600;
  color: var(--color-text-secondary);
  border-bottom: 1px solid var(--color-border);
  white-space: nowrap;
  user-select: none;
}
.sector-table th.sortable {
  cursor: pointer;
  transition: color 0.1s;
}
.sector-table th.sortable:hover { color: var(--color-primary); }
.sector-table td { padding: 6px; border-bottom: 1px solid var(--color-border); text-align: center; }
.sector-row { cursor: pointer; transition: background 0.1s; }
.sector-row:hover { background: var(--color-hover); }
.col-rank { width: 5%; color: var(--color-text-secondary); font-size: 12px; }
.col-sector { text-align: left; width: 42%; }
.col-type { width: 12%; }
.col-pct-r { text-align: center; font-weight: 600; font-family: monospace; font-size: 13px; width: 18%; }
.col-amount { text-align: right; font-family: monospace; font-size: 12px; width: 23%; }
.sector-name { font-weight: 500; font-size: 13px; }
.type-tag {
  display: inline-block;
  padding: 1px 5px;
  border-radius: 3px;
  font-size: 10px;
  line-height: 1.4;
}
.type-tag.industry { background: rgba(52,152,219,0.12); color: #2980b9; }
.type-tag.concept { background: rgba(155,89,182,0.12); color: #8e44ad; }
.type-tag.region { background: rgba(46,204,113,0.12); color: #27ae60; }

/* ── 板块详情弹窗 ── */
.sd-metrics { display: flex; gap: 16px; padding: 8px 0; }
.sd-cell { display: flex; flex-direction: column; align-items: center; flex: 1; }
.sd-label { font-size: 11px; color: var(--color-text-secondary); margin-bottom: 4px; }
.sd-value { font-size: 18px; font-weight: 700; }
.sd-stocks { display: flex; flex-direction: column; gap: 4px; }
.sd-stock {
  display: flex; justify-content: space-between; align-items: center;
  padding: 6px 8px; border-radius: var(--radius-sm);
  cursor: pointer; transition: background 0.1s;
}
.sd-stock:hover { background: var(--color-hover); }
.sd-stock-code { font-family: monospace; font-size: 12px; color: var(--color-text-secondary); }
.sd-stock-pct { font-family: monospace; font-size: 13px; font-weight: 600; }

.card-refresh-btn {
  background: none;
  border: 1px solid var(--color-border);
  color: var(--color-text-secondary);
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 4px;
  cursor: pointer;
  transition: all 0.2s;
}
.card-refresh-btn:hover:not(:disabled) {
  background: var(--color-hover);
  color: var(--color-text);
  border-color: var(--color-text-secondary);
}
.card-refresh-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.refresh-spinner {
  display: inline-block;
  width: 12px;
  height: 12px;
  border: 2px solid var(--color-border);
  border-top-color: var(--color-primary);
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}
@container (max-width: 620px) {
  .limit-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .metric-value { font-size: 16px; }
  .tab-btn { padding: 8px 6px; }
  .sector-toolbar { flex-wrap: wrap; }
}
@container (max-width: 430px) {
  .limit-table { min-width: 0; font-size: 12px; }
  .limit-table td, .limit-table th { padding: 6px 2px; }
  .col-industry, .cell-industry, .col-rank-l { display: none; }
  .col-stock { width: 40%; }
  .col-pct { width: 28%; font-size: 12px; }
  .cell-pct { white-space: nowrap; }
}
</style>
