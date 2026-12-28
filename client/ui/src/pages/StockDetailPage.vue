<script setup lang="ts">
import { marketReadReason, marketSourceName, marketStateName, marketTime } from '@/utils/marketSource'
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRoute } from 'vue-router'
import { isAxiosError } from 'axios'
import { useMarketStore, type Indicator, PERIOD_MAP, PERIOD_COUNT } from '@/stores/market'
import { useHoldingsStore } from '@/stores/holdings'
import { useOperationStore } from '@/stores/operation'
import { useChatStore } from '@/stores/chat'
import Card from '@/components/common/Card.vue'
import Modal from '@/components/common/Modal.vue'
import Spinner from '@/components/common/Spinner.vue'
import IntradayChart from '@/components/chart/IntradayChart.vue'
import OpeningAuctionChart from '@/components/chart/OpeningAuctionChart.vue'
import FiveDayChart from '@/components/chart/FiveDayChart.vue'
import KlineChart from '@/components/chart/KlineChart.vue'
import NewsList from '@/components/common/NewsList.vue'
import DisclosureList from '@/components/common/DisclosureList.vue'
import FundFlowPanel from '@/components/market/FundFlowPanel.vue'
import ReportList from '@/components/common/ReportList.vue'
import FinancialChart from '@/components/chart/FinancialChart.vue'
import { getFinancialData, postFinancialCollect, getIntradayMlSignals, type IntradayMlSignals } from '@/api/market'
import type { FinancialData } from '@/types'
import { fmtYi, fmtPct, fmtPlain, reportLabel, priceDigits } from '@/utils/financial'
import { normalizeStockCode } from '@/utils/stockCode'
import { aShareCode } from '@/api/closeFactors'
import StockFactorDiagnosis from './impact/StockFactorDiagnosis.vue'

const route = useRoute()
const diagnosticCode = computed(() => aShareCode(String(route.params.code || '')))
function factorQuery(key: string): string | undefined {
  const value = route.query?.[key]
  return typeof value === 'string' ? value : undefined
}
const store = useMarketStore()
const opStore = useOperationStore()

/** 当前显示的图表类型 */
type ChartMode = 'intraday' | '5day' | 'kline' | 'week' | 'month' | 'quarter' | 'year'
const chartMode = ref<ChartMode>('intraday')
const isIndex = computed(() => store.quote?.instrument_kind === 'index' || store.intraday?.instrument_kind === 'index')
const intradayDate = computed(() => store.intraday?.trade_date?.replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3'))
const macdOn = ref(false)  // 分时图 MACDFS 开关
const nineOn = ref(true)   // 分时图简化版九转开关（默认开启，Setup 7/8/9）
const nineFullOn = ref(false)  // 分时图完整版九转开关（Setup 7/8/9 + Countdown 13）

// 九转 / 九转13 互斥：最多选一个
function toggleNine() { nineOn.value = !nineOn.value; if (nineOn.value) nineFullOn.value = false }
function toggleNineFull() { nineFullOn.value = !nineFullOn.value; if (nineFullOn.value) nineOn.value = false }

// 跟随图表实际交易日和末根分钟，每个新分钟查询一次 ML 拐点。
const mlOn = ref(true)
const mlLoading = ref(false)
const mlError = ref('')
const mlResult = ref<IntradayMlSignals | null>(null)
const mlMarkers = computed(() => (mlOn.value ? mlResult.value?.markers ?? [] : []).map(marker => ({
  time: marker.time, signal: marker.signal, reason: `LightGBM 拐点模型分数 ${(marker.score * 100).toFixed(1)}%`,
})))
const mlMessage = computed(() => {
  const result = mlResult.value
  if (!result) return mlLoading.value ? '正在计算 ML 拐点' : mlError.value
  const points = result.probability?.points
  const latest = points?.[points.length - 1]
  const scores = latest ? ` · 买入概率 ${(latest.buy_prob * 100).toFixed(1)}% · 卖出概率 ${(latest.sell_prob * 100).toFixed(1)}%` : ''
  const details = result.markers.map(marker =>
    `${marker.time} ${marker.signal === 'buy' ? '买入候选' : '卖出候选'} ${(marker.score * 100).toFixed(1)}%`,
  )
  return `${result.in_training_pool === false ? '训练池外推理 · ' : ''}ML 拐点截至 ${result.through}${scores} · ${details.length ? details.join(' · ') : '暂无达到阈值的信号'}${mlError.value ? ` · ${mlError.value}` : ''}`
})

const lastChartMinute = computed(() => {
  const times = store.intraday?.times
  return times?.[times.length - 1]
})
watch([chartMode, mlOn, () => normalizeStockCode(store.code), () => store.intraday?.code,
  intradayDate, lastChartMinute, isIndex], async ([mode, enabled, code, chartCode, day, until, index], _, onCleanup) => {
  mlLoading.value = false
  mlError.value = ''
  if (index || !enabled || mode !== 'intraday' || !code || code !== chartCode || !day || !until) {
    mlResult.value = null
    return
  }
  if (mlResult.value?.code !== code || mlResult.value?.trade_date !== day) mlResult.value = null
  if (until === '0930') {
    mlError.value = '等待首根完整分钟线'
    return
  }

  let active = true
  onCleanup(() => { active = false })
  mlLoading.value = true
  try {
    const response = await getIntradayMlSignals(code, day, until)
    if (!active) return
    if (response.code !== 200 || response.data?.code !== code || response.data.trade_date !== day) {
      throw new Error('ML 拐点结果与当前图表不匹配')
    }
    mlResult.value = response.data
  } catch (error: unknown) {
    if (!active) return
    // 同股同日保留已取得的序列，状态仍标明实际截止分钟和本次失败。
    mlError.value = isAxiosError<{ msg?: string }>(error)
      ? error.response?.data?.msg || 'ML 拐点查询失败'
      : error instanceof Error ? error.message : 'ML 拐点查询失败'
  } finally {
    if (active) mlLoading.value = false
  }
}, { immediate: true })

// ── 分时走势分析快捷入口（07-02-SPEC）：按钮只是预置提问，分析结果走 AI 对话 ──
const chatStore = useChatStore()

function askIntradayAnalysis() {
  const code = store.code || (route.params.code as string)
  if (!code) return
  const name = store.quote?.name || ''
  chatStore.openPanel()
  chatStore.sendMessage(`分析一下 ${name}(${code}) 今天的分时走势`)
}

const showMoreModal = ref(false)
const holdingsStore = useHoldingsStore()

// ── 自选股（复用共享 composable） ──
import { useWatchlist } from '@/composables/useWatchlist'
const wl = useWatchlist()
const inWatchlist = computed(() => wl.isWatched(store.code))
const watchlistError = ref('')

async function toggleWatchlist(): Promise<void> {
  watchlistError.value = ''
  try {
    await wl.toggle(store.code)
  } catch (e: unknown) {
    watchlistError.value = e instanceof Error ? e.message : '自选操作失败'
  }
}

const isKlineMode = computed(() => ['kline', 'week', 'month', 'quarter', 'year'].includes(chartMode.value))
const costPriceVal = computed(() => {
  const pos = holdingsStore.positions.find(p => p.stock_code === store.code)
  return pos?.avg_price
})

type DetailTab = 'news' | 'disclosures' | 'report' | 'finance' | 'funds'
const newsTab = ref<DetailTab>('news')

function switchNewsTab(tab: DetailTab) {
  newsTab.value = tab
  if (tab === 'news' && store.code && store.newsItems.length === 0) {
    store.fetchNews(store.code)
  }
  if (tab === 'report' && store.code) {
    store.fetchReport(store.code)
  }
}

// ── 财务数据（§6.5） ──
const financialData = ref<FinancialData[]>([])
const financialLoading = ref(false)
const financialCollecting = ref(false)
const financialError = ref('')
let detailRequest = 0
let financialRequest = 0

const sleep = (ms: number) => new Promise(res => setTimeout(res, ms))

async function loadFinancialData(code: string) {
  const request = ++financialRequest
  const current = () => request === financialRequest && store.code === code
  financialLoading.value = true
  financialCollecting.value = false
  financialError.value = ''
  try {
    const r = await getFinancialData(code)
    if (!current()) return
    if (r.code !== 200 || !Array.isArray(r.data)) throw new Error(r.msg || '财务数据读取失败')
    financialData.value = r.data
    if (r.data.length) return

    financialLoading.value = false
    financialCollecting.value = true
    const collect = await postFinancialCollect(code)
    if (!current()) return
    if (collect.code !== 200) throw new Error(collect.msg || '财务采集启动失败')
    for (let i = 0; i < 30; i++) {
      await sleep(2000)
      if (!current()) return
      const result = await getFinancialData(code)
      if (!current()) return
      if (result.code !== 200 || !Array.isArray(result.data)) throw new Error(result.msg || '财务补读失败')
      if (result.data.length) {
        financialData.value = result.data
        return
      }
    }
    financialError.value = '暂未读到财务数据，采集可能尚未完成，请稍后重试'
  } catch (e: any) {
    if (current()) financialError.value = e.response?.data?.msg || e.message || '财务数据读取失败'
  } finally {
    if (current()) {
      financialLoading.value = false
      financialCollecting.value = false
    }
  }
}

const latestFinancial = computed(() => financialData.value[0] || null)

/** 最新一期报告期标题（如 "2026 一季报"） */
const latestReportLabel = computed(() =>
  reportLabel(latestFinancial.value || { report_date: '', report_type: '' })
)

/** 核心指标 12 格（最新一期） */
const coreMetrics = computed(() => {
  const f = latestFinancial.value
  return [
    { label: '营业收入', value: fmtYi(f?.revenue) },
    { label: '净利润', value: fmtYi(f?.net_profit) },
    { label: 'EPS', value: fmtPlain(f?.eps) },
    { label: 'ROE', value: fmtPct(f?.roe) },
    { label: 'ROA', value: fmtPct(f?.roa) },
    { label: '毛利率', value: fmtPct(f?.gross_margin) },
    { label: '净利率', value: fmtPct(f?.net_margin) },
    { label: '负债率', value: fmtPct(f?.debt_ratio) },
    { label: '流动比率', value: fmtPlain(f?.current_ratio) },
    { label: '经营现金流', value: fmtYi(f?.operating_cashflow) },
    { label: '总资产', value: fmtYi(f?.total_assets) },
    { label: '净资产', value: fmtYi(f?.total_equity) },
  ]
})

/** 明细表行（倒序，最新在前，取 10 期） */
const detailRows = computed(() => financialData.value.slice(0, 10))

/** 净利润/经营现金流 正红负绿 */
function profitColor(v: number | null | undefined): string {
  if (v == null) return ''
  return v >= 0 ? 'up' : 'down'
}

function currentCode(): string {
  return normalizeStockCode(String(route.params.code ?? ''))
}

async function loadDetail(stockCode: string) {
  if (!stockCode) return
  const request = ++detailRequest
  ++financialRequest
  financialData.value = []
  financialError.value = ''
  financialLoading.value = financialCollecting.value = false
  const opId = opStore.start(`正在加载 ${stockCode} 详情`, 'ui')
  try {
    await store.loadStockDetail(stockCode)
    if (request !== detailRequest || currentCode() !== stockCode || store.code !== stockCode) {
      opStore.complete(opId, '已结束此页面的读取')
      return
    }
    store.initRealtime(stockCode)
    void wl.sync()
    void store.fetchNews(stockCode)
    void store.fetchReport(stockCode)
    void loadFinancialData(stockCode)
    if (store.error) opStore.fail(opId, `${stockCode} 报价读取失败`)
    else opStore.complete(opId, `${stockCode} 详情读取完成`)
  } catch {
    opStore.fail(opId, `${stockCode} 详情读取失败`)
  }
}

onMounted(() => { void loadDetail(currentCode()) })
onBeforeUnmount(() => {
  ++detailRequest
  ++financialRequest
  store.clear()
})

watch(currentCode, (stockCode) => {
  chartMode.value = 'intraday'
  macdOn.value = false
  void loadDetail(stockCode)
})

const chosenKline = computed(() => isKlineMode.value && store.kline?.period === PERIOD_MAP[chartMode.value] &&
  store.kline.code === store.code ? store.kline : null)
const chartIssue = computed(() => chartMode.value === '5day' ? store.fiveDayIssue :
  isKlineMode.value ? store.klineIssue : store.intradayIssue)
const chartLoading = computed(() => store.loading ||
  (chartMode.value === '5day' && store.fiveDayLoading) || (isKlineMode.value && store.klineLoading))

function fetchChart(mode: ChartMode, refresh = false) {
  const stockCode = store.code
  if (!stockCode) return
  if (mode === 'intraday') {
    if (!store.intraday || refresh) void store.fetchIntraday(stockCode, undefined, refresh)
  } else if (mode === '5day') {
    if (!store.fiveDay || refresh) void store.fetchFiveDay(stockCode)
  } else if (!chosenKline.value || refresh) {
    void store.fetchKline(stockCode, PERIOD_COUNT[mode] || 240, PERIOD_MAP[mode] || '1d')
  }
}

function switchChartTab(mode: ChartMode) {
  if (chartMode.value === mode) return
  chartMode.value = mode
  if (mode !== 'intraday') macdOn.value = false
  fetchChart(mode)
}

function switchIndicator(ind: Indicator) {
  store.setIndicator(ind)
}

// 格式化数字
function quoteDirection(value?: number | null): string {
  return value == null ? '' : value >= 0 ? 'up' : 'down'
}

const quotePrecision = computed(() => {
  const quote = store.quote
  return priceDigits([quote?.last_price, quote?.last_close, quote?.change,
    ...(quote?.ask_prices ?? []), ...(quote?.bid_prices ?? [])])
})

function signedQuote(value?: number | null, suffix = ''): string {
  return value == null ? '--' : `${value >= 0 ? '+' : ''}${value.toFixed(suffix ? 2 : quotePrecision.value)}${suffix}`
}

function fmt(v: number | undefined | null, decimals = 2): string {
  return v != null ? v.toFixed(decimals) : '--'
}

// 格式化成交量 (手 → 万手/亿手)
function formatVolume(v: number | undefined | null): string {
  if (v == null) return '--'
  if (v >= 100000000) return (v / 100000000).toFixed(2) + '亿'
  if (v >= 10000) return (v / 10000).toFixed(2) + '万'
  return v.toString()
}

// 格式化成交额 (元 → 万/亿)
function formatAmount(v: number | undefined | null): string {
  if (v == null) return '--'
  if (v >= 100000000) return (v / 100000000).toFixed(2) + '亿'
  if (v >= 10000) return (v / 10000).toFixed(0) + '万'
  return v.toFixed(2)
}

// 格式化市值 (API 返回亿，直接加单位)
function formatMarketCap(v: number | undefined | null): string {
  if (v == null) return '--'
  return v.toFixed(2) + '亿'
}

// 交易所标签
function exchangeLabel(exchange: string): string {
  if (exchange === 'SH' || exchange.indexOf('SH') > -1) return '沪A'
  if (exchange === 'SZ' || exchange.indexOf('SZ') > -1) return '深A'
  return exchange || '--'
}

// ── 加载失败重试（六轮审查：store.error 此前从不渲染，失败被误显示为「暂无图表数据」） ──
const retrying = ref(false)
async function retryLoad() {
  const code = store.code || (route.params.code as string)
  if (!code || retrying.value) return
  retrying.value = true
  try {
    await loadDetail(code)
    if (chartMode.value !== 'intraday') fetchChart(chartMode.value)
  } finally {
    retrying.value = false
  }
}
</script>

<template>
  <div class="stock-detail">
    <!-- 个股详情内容 -->

    <Spinner v-if="store.loading && !store.quote" text="加载个股详情..." />

    <!-- 加载失败（区分「请求失败」与「暂无数据」；重试按钮重新拉取当前股票） -->
    <div v-else-if="store.error" class="sd-error">
      <span class="sd-error-icon" aria-hidden="true">!</span>
      <span class="sd-error-text">加载失败：{{ store.error }}</span>
      <button class="sd-retry-btn" :disabled="retrying" @click="retryLoad">
        {{ retrying ? '重试中...' : '重试' }}
      </button>
    </div>

    <p v-if="store.quoteIssue" role="status" class="sd-data-time">{{ store.quoteIssue }}</p>

    <!-- 股票头部 -->
    <Card v-if="store.quote">
      <div class="sd-header">
        <span class="sd-name">{{ store.quote.name }}</span>
        <span class="sd-code">{{ store.code }}</span>
        <span class="sd-badge">{{ isIndex ? '指数' : exchangeLabel(store.quote.exchange || '') }}</span>
        <button type="button" class="wl-btn" :class="{ active: inWatchlist }" :aria-label="inWatchlist ? '取消自选' : '加入自选'" @click="toggleWatchlist">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><polygon points="12,2 15.09,8.26 22,9.27 17,14.14 18.18,21.02 12,17.77 5.82,21.02 7,14.14 2,9.27 8.91,8.26"/></svg>
          {{ inWatchlist ? '已自选' : '自选' }}
        </button>
        <span v-if="watchlistError" class="wl-error" role="alert">{{ watchlistError }}</span>
      </div>
      <div class="sd-price-row">
        <span class="sd-price" :class="quoteDirection(store.quote.change)">{{ store.quote.last_price.toFixed(quotePrecision) }}</span>
        <span class="sd-change" :class="quoteDirection(store.quote.change)">{{ signedQuote(store.quote.change) }}</span>
        <span class="sd-change" :class="quoteDirection(store.quote.change_pct)">{{ signedQuote(store.quote.change_pct, '%') }}</span>
      </div>
      <p v-if="store.quote.source || store.quote.as_of" class="sd-data-time sd-quote-source">
        {{ marketSourceName(store.quote.source) }} · {{ marketStateName(store.quote.status) }}
        <template v-if="store.quote.status === 'verified_close' && store.quote.trade_date">
          · 交易日 <time :datetime="store.quote.trade_date">{{ store.quote.trade_date }}</time>
        </template>
        <time v-else-if="store.quote.as_of" :datetime="store.quote.as_of"> · 行情截至 {{ marketTime(store.quote.as_of) }}（北京时间）</time>
        <span v-if="store.quote.cached"> · 已取得快照</span>
        <span v-if="store.quote.fallback_reason || store.quote.source_reason">
          · {{ marketReadReason(store.quote.fallback_reason || store.quote.source_reason) }}
        </span>
      </p>
      <p v-if="store.quote.source_updated_at" class="sd-data-time sd-quote-web-update">
        网页更新 <time :datetime="store.quote.source_updated_at">{{ marketTime(store.quote.source_updated_at) }}</time>（北京时间）
      </p>
      <div class="sd-detail-grid">
        <div class="sd-detail-cell"><div class="label">开盘</div><div class="value">{{ fmt(store.quote.open) }}</div></div>
        <div class="sd-detail-cell"><div class="label">最高</div><div class="value">{{ fmt(store.quote.high) }}</div></div>
        <div class="sd-detail-cell"><div class="label">最低</div><div class="value">{{ fmt(store.quote.low) }}</div></div>
        <div class="sd-detail-cell"><div class="label">昨收</div><div class="value">{{ fmt(store.quote.last_close) }}</div></div>
        <div class="sd-detail-cell"><div class="label">成交量</div><div class="value">{{ formatVolume(store.quote.volume) }}</div></div>
        <div class="sd-detail-cell"><div class="label">成交额</div><div class="value">{{ formatAmount(store.quote.amount) }}</div></div>
        <template v-if="!isIndex">
          <div class="sd-detail-cell"><div class="label">换手率</div><div class="value">{{ store.quote.turnover_rate ? store.quote.turnover_rate.toFixed(2) + '%' : '--' }}</div></div>
          <div class="sd-detail-cell"><div class="label">总市值</div><div class="value">{{ formatMarketCap(store.quote.market_cap) }}</div></div>
          <div class="sd-detail-cell"><div class="label">流通市值</div><div class="value">{{ formatMarketCap(store.quote.float_cap) }}</div></div>
        </template>
      </div>
      <div class="sd-more-wrap">
        <button class="sd-more-btn" @click="showMoreModal = true">更多数据</button>
      </div>
    </Card>

    <StockFactorDiagnosis v-if="diagnosticCode" :code="diagnosticCode"
      :date="factorQuery('factor_date')" :version="factorQuery('factor_version')" :factor="factorQuery('factor')"
      :anchored="route.hash === '#stock-factors'" />

    <!-- 走势图 -->
    <Card>
      <template #header>
        <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;width:100%">
          <span>走势分析</span>
          <div v-if="isKlineMode" class="sd-ind-btns" style="flex:1;justify-content:center">
            <span v-for="ind in (['ma','boll','macd','rsi','bias','roc'] as Indicator[])" :key="ind"
              class="sd-ind-btn" :class="{ active: store.indicator === ind }"
              @click="switchIndicator(ind)">{{ ind.toUpperCase() }}
            </span>
          </div>
          <div v-else-if="chartMode === 'intraday'" class="sd-ind-btns" style="flex:1;justify-content:center">
            <span class="sd-ind-btn" :class="{ active: macdOn }" @click="macdOn = !macdOn">
              MACDFS
            </span>
            <span class="sd-ind-btn" :class="{ active: nineOn }" @click="toggleNine">
              九转
            </span>
            <span class="sd-ind-btn" :class="{ active: nineFullOn }" @click="toggleNineFull">
              九转13
            </span>
            <button v-if="!isIndex" type="button" class="sd-ind-btn sd-ml-toggle" :class="{ active: mlOn }"
              :aria-pressed="mlOn" @click="mlOn = !mlOn">ML 拐点</button>
          </div>
          <div style="margin-left:auto" class="sd-chart-tabs">
            <span v-for="mode in (['intraday','5day','kline','week','month','quarter','year'] as ChartMode[])" :key="mode"
              class="sd-tab" :class="{ active: chartMode === mode }"
              @click="switchChartTab(mode)">{{ ({intraday:'分时','5day':'5日',kline:'日K',week:'周K',month:'月K',quarter:'季K',year:'年K'})[mode] }}
            </span>
          </div>
        </div>
      </template>
      <!-- 分时分析快捷入口（07-02-SPEC）：图表右上方，点击即向 AI 对话提问 -->
      <div v-if="chartMode === 'intraday'" class="sd-analysis-entry">
        <time v-if="intradayDate" class="sd-data-time sd-intraday-date" :datetime="intradayDate">
          分时日期 {{ intradayDate }}<template v-if="store.intraday?.source"> · {{ marketSourceName(store.intraday.source) }}</template>
          <template v-if="store.intraday?.qmt_latest_available_date">
            · QMT 最近可用 {{ store.intraday.qmt_latest_available_date }}
          </template>
        </time>
        <button class="sd-analysis-btn" @click="askIntradayAnalysis">分时分析</button>
      </div>
      <p v-if="chartMode === 'intraday' && store.intraday && store.intradayIssue"
        class="sd-ml-status" role="status">
        分时更新受阻，保留 {{ intradayDate }} {{ store.intraday.times[store.intraday.times.length - 1]?.replace(/^(\d\d)(\d\d)$/, '$1:$2') }} 的记录。{{ store.intradayIssue }}
        <button type="button" class="sd-retry-btn" @click="fetchChart('intraday', true)">重试</button>
      </p>
      <p v-if="chartMode === 'intraday' && mlOn && mlMessage" id="sd-ml-status" class="sd-ml-status" role="status">
        {{ mlMessage }}
      </p>
      <div style="padding:8px 0 0 0;position:relative">
        <OpeningAuctionChart v-if="chartMode === 'intraday'" :code="String(route.params.code || '')" />
        <!-- 分时图 -->
        <IntradayChart v-if="chartMode === 'intraday' && store.intraday" :data="store.intraday"
          role="group" aria-label="分时图" :aria-describedby="mlOn && mlMessage ? 'sd-ml-status' : undefined"
          :macd-on="macdOn" :nine-on="nineOn" :nine-full-on="nineFullOn" :trade-marks="mlMarkers"
          :ml-probability="mlOn ? mlResult?.probability : undefined" />
        <!-- 5 日分时拼接 -->
        <FiveDayChart v-else-if="chartMode === '5day' && store.fiveDay" :data="store.fiveDay" />
        <!-- K线图 -->
        <KlineChart v-else-if="chosenKline" :data="chosenKline" :indicator="store.indicator" :cost-price="costPriceVal" :float-volume="store.quote?.float_volume || 0" />
        <Spinner v-else-if="chartLoading" text="加载图表数据..." />
        <div v-else-if="chartIssue" class="sd-placeholder sd-chart-error" role="status">
          {{ chartIssue }}
          <button type="button" class="sd-retry-btn" @click="fetchChart(chartMode, true)">重试</button>
        </div>
        <div v-else class="sd-placeholder" role="status">暂无图表数据</div>
      </div>

    </Card>

    <!-- 新闻 + 研报 + 财务 -->
    <Card>
      <template #header>
        <div class="sd-news-tabs">
          <span class="sd-tab" :class="{ active: newsTab === 'news' }" @click="switchNewsTab('news')">
            新闻 <span class="sd-tab-badge">{{ store.newsTotal || 0 }}</span>
          </span>
          <span class="sd-tab" :class="{ active: newsTab === 'report' }" @click="switchNewsTab('report')">
            研报 <span class="sd-tab-badge">{{ store.reportTotal || 0 }}</span>
          </span>
          <button type="button" class="sd-tab" :class="{ active: newsTab === 'disclosures' }"
                  @click="switchNewsTab('disclosures')">公告</button>
          <span class="sd-tab" :class="{ active: newsTab === 'finance' }" @click="switchNewsTab('finance')">
            财务
          </span>
          <button type="button" class="sd-tab" :class="{ active: newsTab === 'funds' }"
                  @click="switchNewsTab('funds')">资金流</button>
        </div>
      </template>
      <NewsList v-if="newsTab === 'news' && store.code" />
      <DisclosureList v-else-if="newsTab === 'disclosures' && store.code" :code="store.code" />
      <FundFlowPanel v-else-if="newsTab === 'funds' && store.code" :code="store.code" />
      <ReportList v-else-if="newsTab === 'report' && store.code" />
      <div v-else-if="newsTab === 'finance'">
        <div v-if="financialLoading" class="sd-placeholder">加载财务数据...</div>
        <div v-else-if="financialCollecting" class="sd-placeholder">正在采集财务数据，请稍候...</div>
        <div v-else-if="financialError" class="sd-placeholder" role="alert">
          {{ financialError }}
          <button type="button" class="sd-retry-btn" @click="loadFinancialData(store.code)">重试</button>
        </div>
        <div v-else-if="!latestFinancial" class="sd-placeholder">暂无财务数据</div>
        <div v-else class="fin">
          <!-- 区域一：核心指标 12 格（最新一期） -->
          <div class="fin-section">
            <div class="fin-section-title">核心指标（{{ latestReportLabel }}）</div>
            <div class="fin-metrics">
              <div v-for="m in coreMetrics" :key="m.label" class="fin-metric">
                <span class="fin-metric-label">{{ m.label }}</span>
                <span class="fin-metric-value">{{ m.value }}</span>
              </div>
            </div>
          </div>

          <!-- 区域二：营收/净利润趋势图 -->
          <div class="fin-section">
            <FinancialChart :data="financialData" />
          </div>

          <!-- 区域三：财务明细表 -->
          <div class="fin-section">
            <div class="fin-section-title">财务明细</div>
            <div class="fin-table-wrap">
              <table class="fin-table">
                <thead>
                  <tr>
                    <th>报告期</th>
                    <th>营收(亿)</th>
                    <th>净利润(亿)</th>
                    <th>EPS</th>
                    <th>ROE(%)</th>
                    <th>ROA(%)</th>
                    <th>毛利率(%)</th>
                    <th>净利率(%)</th>
                    <th>负债率(%)</th>
                    <th>流动比率</th>
                    <th>经营现金流(亿)</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="d in detailRows" :key="d.report_date">
                    <td class="fin-report">{{ reportLabel(d) }}</td>
                    <td>{{ fmtYi(d.revenue) }}</td>
                    <td :class="profitColor(d.net_profit)">{{ fmtYi(d.net_profit) }}</td>
                    <td>{{ fmtPlain(d.eps) }}</td>
                    <td>{{ fmtPct(d.roe) }}</td>
                    <td>{{ fmtPct(d.roa) }}</td>
                    <td>{{ fmtPct(d.gross_margin) }}</td>
                    <td>{{ fmtPct(d.net_margin) }}</td>
                    <td>{{ fmtPct(d.debt_ratio) }}</td>
                    <td>{{ fmtPlain(d.current_ratio) }}</td>
                    <td :class="profitColor(d.operating_cashflow)">{{ fmtYi(d.operating_cashflow) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </Card>

    <!-- 更多数据弹窗 -->
    <Modal v-model:show="showMoreModal" title="行情详情">
      <div v-if="store.quote" style="font-size:13px;line-height:2">
        <div><strong>名称：</strong>{{ store.quote.name }}</div>
        <div><strong>代码：</strong>{{ store.code }}</div>
        <div><strong>最新价：</strong><span :class="quoteDirection(store.quote.change)">{{ store.quote.last_price.toFixed(quotePrecision) }}</span></div>
        <div><strong>涨跌幅：</strong><span :class="quoteDirection(store.quote.change_pct)">{{ signedQuote(store.quote.change_pct, '%') }}</span></div>
        <div><strong>振幅：</strong>{{ store.quote.amplitude == null ? '--' : fmt(store.quote.amplitude) + '%' }}</div>
        <div><strong>涨停价：</strong>{{ fmt(store.quote.up_stop) }}</div>
        <div><strong>跌停价：</strong>{{ fmt(store.quote.down_stop) }}</div>
        <hr style="border:none;border-top:1px solid #eee;margin:8px 0">
        <div style="font-weight:600;margin-bottom:4px">买卖盘口（5 档）</div>
        <div v-for="i in 5" :key="i" style="display:flex;justify-content:space-between;gap:20px;font-family:monospace">
          <span style="color:#27ae60">卖{{ i }} {{ store.quote.ask_prices?.[i-1]?.toFixed(quotePrecision) ?? '--' }} {{ store.quote.ask_vols?.[i-1] ?? '--' }}</span>
          <span style="color:#e74c3c">买{{ i }} {{ store.quote.bid_prices?.[i-1]?.toFixed(quotePrecision) ?? '--' }} {{ store.quote.bid_vols?.[i-1] ?? '--' }}</span>
        </div>
      </div>
    </Modal>
  </div>
</template>

<style scoped>
.back-bar {
  margin-bottom: 12px;
}
.back-link {
  font-size: 13px;
  color: #1a73e8;
  cursor: pointer;
}
.back-link:hover { text-decoration: underline; }

/* 股票头部 */
.sd-header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.sd-name { font-size: 20px; font-weight: 700; }
.sd-code { font-size: 13px; color: #999; font-family: monospace; }
.sd-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 8px;
  background: #e8f5e9;
  color: #2e7d32;
}
.wl-btn {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 4px 10px;
  border: 1px solid #ddd;
  border-radius: 12px;
  background: #fff;
  color: #666;
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s;
  font-family: inherit;
  white-space: nowrap;
}
.wl-btn:hover {
  border-color: #f39c12;
  color: #f39c12;
}
.wl-btn.active {
  background: #fff8e1;
  border-color: #f39c12;
  color: #e67e22;
}
.wl-error {
  color: #b42318;
  font-size: var(--text-xs);
}

.wl-btn svg {
  flex-shrink: 0;
}
.sd-price-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 12px;
}
.sd-price { font-size: 28px; font-weight: 700; }
.sd-change { font-size: 16px; }
.sd-data-time { font-size: 12px; color: var(--color-text-secondary); }
.sd-intraday-date { margin-right: auto; align-self: center; }

/* 9 格详情 */
.sd-detail-grid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px;
}
.sd-detail-cell {
  padding: 6px 0;
  border-bottom: 1px solid #f5f5f5;
}
.sd-detail-cell .label { font-size: 12px; color: #999; }
.sd-detail-cell .value { font-size: 14px; font-weight: 600; font-family: monospace; }
.sd-more-wrap { margin-top: 8px; }
.sd-more-btn {
  font-size: 12px;
  color: #1a73e8;
  background: none;
  border: none;
  cursor: pointer;
  padding: 4px 0;
}
.sd-more-btn:hover { text-decoration: underline; }

/* 指标按钮 */
.sd-ind-btns {
  display: flex;
  gap: 4px;
}
.sd-ind-btn {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 4px;
  background: #f5f5f5;
  cursor: pointer;
  color: #666;
}
.sd-ind-btn.active {
  background: #1a73e8;
  color: #fff;
}
.sd-ml-toggle { border: 0; font-family: inherit; }
.sd-ml-status { margin: 4px 12px 0; color: var(--color-text-secondary); font-size: 12px; }

/* 分时分析快捷入口（07-02-SPEC）：图表右上方，点击向 AI 对话提问 */
.sd-analysis-entry {
  display: flex;
  justify-content: flex-end;
  padding: 6px 12px 0;
}
.sd-analysis-btn {
  font-size: 12px;
  padding: 5px 14px;
  border: 1px solid #1a73e8;
  border-radius: 4px;
  background: #fff;
  color: #1a73e8;
  cursor: pointer;
}
.sd-analysis-btn:hover {
  background: #1a73e8;
  color: #fff;
}

/* Tab 切换 */
.sd-chart-tabs {
  display: flex;
  gap: 2px;
}
.sd-tab {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 4px;
  cursor: pointer;
  color: #666;
}
.sd-tab.active {
  background: #e8f0fe;
  color: #1a73e8;
  font-weight: 600;
}
.sd-tab-badge {
  font-size: 11px;
  color: #999;
  margin-left: 2px;
}

/* 新闻/研报/财务 标签页：横向均分宽度、字号稍大 */
.sd-news-tabs {
  display: flex;
  width: 100%;
  gap: 4px;
}
.sd-news-tabs .sd-tab {
  flex: 1;
  text-align: center;
  font-size: 14px;
  padding: 6px 10px;
}

/* 占位 */
.sd-placeholder {
  text-align: center;
  padding: 60px 20px;
  color: #ccc;
  font-size: 13px;
}

/* 加载失败（区分「请求失败」与「暂无数据」） */
.sd-error {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 8px 0;
  padding: 12px 16px;
  background: var(--color-up-bg, rgba(231, 76, 60, 0.08));
  border: 1px solid var(--color-danger, #e74c3c);
  border-radius: var(--radius-md, 6px);
  font-size: 13px;
  color: var(--color-text, #333);
}
.sd-error-icon {
  color: var(--color-danger, #e74c3c);
  font-size: 15px;
}
.sd-error-text {
  flex: 1;
  word-break: break-all;
}
.sd-retry-btn {
  flex-shrink: 0;
  padding: 5px 14px;
  border: 1px solid var(--color-danger, #e74c3c);
  border-radius: var(--radius-md, 6px);
  background: transparent;
  color: var(--color-danger, #e74c3c);
  font-size: 12px;
  cursor: pointer;
}
.sd-retry-btn:hover:not(:disabled) {
  background: var(--color-danger, #e74c3c);
  color: #fff;
}
.sd-retry-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.sd-chart-error {
  color: var(--color-text-secondary, #666);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}

/* 财务数据（核心指标 + 趋势图 + 明细表） */
.fin { display: flex; flex-direction: column; gap: 20px; }

.fin-section-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--color-text-secondary, #666);
  margin-bottom: 10px;
}

/* 核心指标 12 格 */
.fin-metrics {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
}

.fin-metric {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  background: var(--color-bg, #f8f9fa);
  border-radius: var(--radius-md, 8px);
  border: 1px solid var(--color-border, #eee);
}

.fin-metric-label {
  font-size: 11px;
  color: var(--color-text-secondary, #666);
}

.fin-metric-value {
  font-size: 16px;
  font-weight: 700;
  font-family: "SFMono-Regular", Consolas, monospace;
}

/* 财务明细表 */
.fin-table-wrap {
  overflow-x: auto;
}

.fin-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.fin-table thead th {
  background: var(--color-bg, #f8f9fa);
  color: var(--color-text-secondary, #666);
  font-weight: 600;
  padding: 8px 10px;
  text-align: right;
  white-space: nowrap;
  border-bottom: 1px solid var(--color-border, #eee);
}

.fin-table thead th:first-child {
  text-align: left;
}

.fin-table tbody td {
  padding: 7px 10px;
  text-align: right;
  border-bottom: 1px solid var(--color-border, #f0f0f0);
  white-space: nowrap;
  font-family: "SFMono-Regular", Consolas, monospace;
}

.fin-table tbody td:first-child {
  text-align: left;
  font-family: inherit;
  color: var(--color-text-secondary, #666);
}

.fin-table tbody tr:hover {
  background: var(--color-bg, #f8f9fa);
}

</style>
