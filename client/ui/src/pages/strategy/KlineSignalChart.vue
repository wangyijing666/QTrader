<template>
  <Card v-if="quote" class="bt-chart-card">
    <template #header>
      <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;width:100%">
        <span>走势分析</span>
        <div class="sd-ind-btns" style="flex:1;justify-content:center">
          <template v-if="isBtKlineMode">
            <span v-for="ind in btIndicatorTabs" :key="ind"
              class="sd-ind-btn" :class="{ active: indicator === ind }"
              @click="emit('update:indicator', ind)">{{ ind.toUpperCase() }}
            </span>
          </template>
          <span v-if="strategyKey === 'intraday-t' && chartMode === 'intraday'"
            class="sd-ind-btn" :class="{ active: macdOn }"
            @click="emit('update:macdOn', !macdOn)">MACDFS</span>
          <span v-if="strategyKey === 'nine-turn' && (chartMode === 'intraday' || chartMode === '5day')"
            class="sd-ind-btn" :class="{ active: btNineOn }"
            @click="toggleNine(false)">九转</span>
          <span v-if="strategyKey === 'nine-turn' && (chartMode === 'intraday' || chartMode === '5day')"
            class="sd-ind-btn" :class="{ active: btNineFullOn }"
            @click="toggleNine(true)">九转-13</span>
        </div>
        <div class="sd-chart-tabs" style="margin-left:auto">
          <span v-for="mode in btChartTabs" :key="mode"
            class="sd-tab" :class="{ active: chartMode === mode }"
            @click="switchChartMode(mode)">{{ ({intraday:'分时','5day':'5日',kline:'日K',week:'周K',month:'月K',quarter:'季K',year:'年K'})[mode] }}
          </span>
        </div>
      </div>
    </template>
    <div style="padding:8px 0 0 0;position:relative">
      <IntradayChart v-if="chartMode === 'intraday' && btIntraday" :data="btIntraday" :macdOn="macdOn" :tradeMarks="intradayTradeMarks" :nineOn="btNineOn" :nineFullOn="btNineFullOn" />
      <FiveDayChart v-else-if="chartMode === '5day' && btFiveDay" :data="btFiveDay" :macd-on="strategyKey === 'intraday-t' ? macdOn : false" :nine-on="btNineOn" :nine-full-on="btNineFullOn" :trade-marks="intradayTradeMarks" />
      <BacktestChart v-else-if="isBtKlineMode && btKline" :data="btKline" :indicator="indicator" :float-volume="quote?.float_volume || 0" :nav-data="nav" :trade-marks="klineChartMarks" :pin-bars="BOX_STRATEGIES.has(strategyKey) ? (result?.pin_bars || []) : []" :pin-signals="BOX_STRATEGIES.has(strategyKey) ? (result?.pin_signals || []) : []" :box-expiry="BOX_STRATEGIES.has(strategyKey) ? ((result?.params as any)?.box_expiry ?? 12) : 12" :ma-data="strategyKey === 'ma-crossover' ? (result?.ma_data || null) : null" :boll-data="strategyKey === 'boll-band' ? (result?.boll_data || null) : null" :bias-data="strategyKey === 'bias' ? (result?.bias_data || null) : null" :roc-data="strategyKey === 'momentum' ? (result?.roc_data || null) : null" :pattern-marks="result?.pattern_marks || []" />
      <Spinner v-else-if="btChartLoading" text="加载图表数据..." />
      <!-- 空态占位归属图表链：当前模式无数据且不在加载中才显示。
           此前该 v-else 被下方「形态识别明细」隔开、误绑到 pattern_marks 条件，
           导致任何无形态标注的策略（如 macd-box）有图也显示"暂无图表数据"（2026-10-07 修复） -->
      <div v-else class="sd-placeholder">暂无图表数据</div>
      <!-- 形态识别明细：独立叠加渲染（有则显示，不参与图表空态判断） -->
      <div v-if="result?.pattern_marks?.length" class="pattern-notes">
        <div class="pattern-notes-title">形态识别明细（对照图上色块核对）</div>
        <div v-for="m in result.pattern_marks" :key="m.buy_date" class="pattern-note">
          <div class="pn-head">买点 {{ m.buy_date }}<template v-if="m.buy_kind">（{{ m.buy_kind === 'down' ? '下引震仓' : '上引回踩' }}）</template></div>
          <div class="pn-detail">{{ m.detail }}</div>
          <div class="pn-seg">
            <template v-if="m.limit_up_date">涨停 {{ m.limit_up_date }} ｜ </template>
            <template v-if="m.pullback_start">拉升 {{ m.pullback_start }} → {{ m.pullback_peak }} ｜ </template>
            <template v-if="m.platform_start">平台 {{ m.platform_start }} → {{ m.platform_end }} ｜ </template>
            <template v-if="m.shadow_date">形态日 {{ m.shadow_date }}</template>
          </div>
        </div>
      </div>
    </div>
  </Card>
</template>

<script setup lang="ts">
defineOptions({ name: 'KlineSignalChart' })
const props = defineProps<{
  /** 当前选中策略 key（决定指标 tab / 特殊叠加 / 买卖点来源） */
  strategyKey: string
  /** 已确认股票代码（空串 = 未确认） */
  stockCode: string
  /** 当前图表模式（分时/5日/日K/周K/...，由父级持有统一状态） */
  chartMode: BtChartMode
  /** K 线下方指标面板 */
  indicator: Indicator
  /** 分时 MACDFS 叠加开关 */
  macdOn: boolean
  /** 神奇九转版本（simplified=九转789 / full=九转-13） */
  btMode: 'simplified' | 'full'
  /** 回测结果（买卖点/箱体/叠加数据的来源） */
  result: BacktestResult | null
  /** 回测净值序列（BacktestChart 下方净值图） */
  nav: any[]
  /** 实时行情（有值才显示图表卡片；float_volume 供整手换算） */
  quote: Quote | null
}>()
const emit = defineEmits<{
  (e: 'update:chartMode', mode: BtChartMode): void
  (e: 'update:indicator', ind: Indicator): void
  (e: 'update:macdOn', v: boolean): void
  (e: 'update:mode', v: 'simplified' | 'full'): void
  (e: 'update:kline', k: KlineData | null): void
}>()

import { ref, computed, watch } from 'vue'
import { getKline, getIntraday, get5DayIntraday } from '@/api/market'
import type { BacktestResult } from '@/api/strategies'
import type { Quote, IntradayData, FiveDayData, KlineData } from '@/types'
import type { Indicator } from '@/stores/market'
import Card from '@/components/common/Card.vue'
import Spinner from '@/components/common/Spinner.vue'
import IntradayChart from '@/components/chart/IntradayChart.vue'
import FiveDayChart from '@/components/chart/FiveDayChart.vue'
import BacktestChart from '@/components/chart/BacktestChart.vue'
import { BOX_STRATEGIES } from './constants'
import { buildTradeMarks, MAIN_CHART_MARK_STRATEGIES, PERIOD_MAP, PERIOD_COUNT } from './constants'
import type { BtChartMode } from './constants'

// ── 图表数据（按已确认股票 + 图表模式拉取，股票切换时清空重建）──
const btIntraday = ref<IntradayData | null>(null)
const btFiveDay = ref<FiveDayData | null>(null)
const btKline = ref<KlineData | null>(null)
const btKlinePeriod = ref('1d')
const btChartLoading = ref(false)

const isBtKlineMode = computed(() => ['kline', 'week', 'month', 'quarter', 'year'].includes(props.chartMode))

// 图表 tab 按策略过滤：九转只看分时数据，隐藏 K 线周期
const btChartTabs = computed(() => {
  if (props.strategyKey === 'nine-turn') return ['intraday', '5day'] as BtChartMode[]
  return ['intraday', '5day', 'kline', 'week', 'month', 'quarter', 'year'] as BtChartMode[]
})

// K 线指标按钮按策略过滤：箱体类（macd-box / v2）只保留 MACD
const btIndicatorTabs = computed(() => {
  if (BOX_STRATEGIES.has(props.strategyKey)) return ['macd'] as Indicator[]
  return ['ma', 'boll', 'macd', 'rsi', 'bias', 'roc'] as Indicator[]
})

// 双版本九转开关（对齐个股详情分时图）：simplified → 九转(789)；full → 九转13(789+13)；互斥
const btNineOn = computed(() => props.strategyKey === 'nine-turn' && props.btMode === 'simplified')
const btNineFullOn = computed(() => props.strategyKey === 'nine-turn' && props.btMode === 'full')

function toggleNine(full: boolean) {
  emit('update:mode', full ? 'full' : 'simplified')
}

// K 线主图买卖点（按策略决定是否叠加；登记表见 constants.MAIN_CHART_MARK_STRATEGIES）
const klineChartMarks = computed(() => {
  return MAIN_CHART_MARK_STRATEGIES.has(props.strategyKey)
    ? buildTradeMarks(props.result, props.strategyKey) : []
})

// ── 数据拉取 ──
async function fetchIntraday(code: string) {
  btChartLoading.value = true
  try { const r = await getIntraday(code); if (r.code === 200) btIntraday.value = r.data }
  catch { /* 静默 */ } finally { btChartLoading.value = false }
}

async function fetchFiveDay(code: string) {
  btChartLoading.value = true
  try { const r = await get5DayIntraday(code); if (r.code === 200) btFiveDay.value = r.data }
  catch { /* 静默 */ } finally { btChartLoading.value = false }
}

async function fetchKline(code: string, period = '1d', count = 240) {
  btChartLoading.value = true
  try {
    const r = await getKline(code, count, period)
    if (r.code === 200) {
      btKline.value = r.data
      btKlinePeriod.value = period
      // 上抛最新 K 线（BacktestPanel 的 macd-box 前端模拟交易需要）
      emit('update:kline', r.data)
    }
  } catch { /* 静默 */ } finally { btChartLoading.value = false }
}

/** 按模式加载所需数据（数据已存在则跳过，与原页面 loadCurrentChartData 语义一致） */
function loadCurrent(mode: BtChartMode = props.chartMode) {
  const code = props.stockCode
  if (!code) return
  if (mode === 'intraday') {
    if (!btIntraday.value) fetchIntraday(code)
  } else if (mode === '5day') {
    if (!btFiveDay.value) fetchFiveDay(code)
  } else if (['kline', 'week', 'month', 'quarter', 'year'].includes(mode)) {
    const period = PERIOD_MAP[mode] || '1d'
    const count = PERIOD_COUNT[mode] || 240
    if (btKlinePeriod.value !== period || !btKline.value) fetchKline(code, period, count)
  }
}

// 股票切换：清空旧股票图表缓存后重新加载（避免显示上一只股票的数据）
watch(() => props.stockCode, () => {
  btIntraday.value = null
  btFiveDay.value = null
  btKline.value = null
  btKlinePeriod.value = '1d'
  emit('update:kline', null)
  loadCurrent()
})

// 图表模式变化（父级 selectStrategy 默认值 / BacktestPanel chart-request / 本组件 header 切换）→ 按需拉数据
watch(() => props.chartMode, (mode) => { loadCurrent(mode) })

// ── 分时图/5日图买卖点 ──
// MACD 信号买卖点（intraday-t 等策略在 MACD 面板标记信号位置）
const btMacdTradeMarks = computed(() => {
  const result = props.result
  if (!result || BOX_STRATEGIES.has(props.strategyKey)) return []
  if (result.macd_signals && result.macd_signals.length > 0) {
    return result.macd_signals.map((s: any) => ({
      date: s.date, signal: s.signal, reason: s.reason,
      signalName: extractSignalName(s.reason || ''),
    }))
  }
  const marks: Array<{ date: string; signal: string; reason: string }> = []
  for (const t of result.trades) {
    marks.push({ date: t.entry_date, signal: 'buy', reason: t.reason || '' })
    marks.push({ date: t.exit_date, signal: 'sell', reason: t.reason || '' })
  }
  return marks
})

// 从 reason 提取信号名
function extractSignalName(reason: string): string {
  if (!reason) return ''
  const pipeIdx = reason.indexOf(' |')
  if (pipeIdx > 0) return reason.substring(0, pipeIdx).trim()
  return ''
}
function extractAllSignals(reason: string): { buy: string[]; sell: string[] } {
  if (!reason) return { buy: [], sell: [] }
  const parts = reason.split(' | ')
  const buyPart = parts[1] || ''
  const sellPart = parts[2] || ''
  const buyMatch = buyPart.match(/买入:([^|]+)/)
  const sellMatch = sellPart.match(/卖出:([^|]+)/)
  return {
    buy: buyMatch ? buyMatch[1].split('+').filter((s: string) => s !== '无') : [],
    sell: sellMatch ? sellMatch[1].split('+').filter((s: string) => s !== '无') : [],
  }
}
function extractTripleVerify(reason: string): string {
  if (!reason) return ''
  const m = reason.match(/\[置信度:([^\]]+)\]/)
  return m ? m[1] : ''
}
function extractDimDetails(reason: string): { vp: string; macd: string; pat: string } {
  if (!reason) return { vp: '', macd: '', pat: '' }
  const parts = reason.split(' | ')
  if (parts.length >= 4) {
    const dimPart = parts[3].split(' [')[0]
    const dims = dimPart.split('|')
    return { vp: dims[0] || '', macd: dims[1] || '', pat: dims[2] || '' }
  }
  if (parts.length >= 2) {
    const dims = parts[1].split('|')
    return { vp: dims[0] || '', macd: dims[1] || '', pat: dims[2] || '' }
  }
  return { vp: '', macd: '', pat: '' }
}

// 分时图买卖点标记（datetime → HH:mm）
const btIntradayMarks = computed(() => {
  return btMacdTradeMarks.value
    .filter((m: any) => m.date && m.date.length >= 12)
    .map((m: any) => ({
      date: '',
      time: m.date.substring(8, 10) + ':' + m.date.substring(10, 12),
      signal: m.signal,
      reason: m.reason || '',
      signalName: extractSignalName(m.reason || ''),
      tripleVerify: extractTripleVerify(m.reason || ''),
      dimDetails: extractDimDetails(m.reason || ''),
      allSignals: extractAllSignals(m.reason || ''),
    }))
})

// ── ML/其他策略分时买卖点：纯信号模式从 signals（含 time）标注，可连续多个买卖点 ──
const btTradesIntradayMarks = computed(() => {
  const marks: Array<{ time: string; date: string; signal: string; reason?: string; signalName?: string }> = []
  // 纯信号模式（ml-intraday）：所有 buy/sell 信号都标注
  const signals = props.result?.signals || []
  for (const s of signals) {
    if (s.signal !== 'buy' && s.signal !== 'sell') continue
    const dateMMDD = String(s.date || '').substring(4, 8)
    const time = s.time || ''
    if (time) {
      marks.push({
        date: dateMMDD, time,
        signal: s.signal,
        reason: (s.reason || (s.signal === 'buy' ? '买入' : '卖出')) + (s.confidence != null ? ` 置信度${(s.confidence * 100).toFixed(0)}%` : ''),
      })
    }
  }
  if (marks.length > 0) return marks
  // 交易模式 fallback：从 trades 的 entry_time/exit_time 定位
  const trades = props.result?.trades || []
  for (const t of trades) {
    const entryDate = String(t.entry_date || '').substring(4, 8)
    const exitDate = String(t.exit_date || '').substring(4, 8)
    if (t.entry_time) marks.push({ date: entryDate, time: t.entry_time, signal: 'buy', reason: (t.reason || '买入') + ` @${t.entry_price}` })
    if (t.exit_time) marks.push({ date: exitDate, time: t.exit_time, signal: 'sell', reason: (t.reason || '卖出') + ` @${t.exit_price}` })
  }
  return marks
})

// 分时/5日图买卖点：intraday-t 用三因子标记，其余策略用回测成交时间
const intradayTradeMarks = computed(() => {
  if (props.strategyKey === 'intraday-t') return btIntradayMarks.value
  return btTradesIntradayMarks.value
})

// ── 图表模式切换（header tab）──
function switchChartMode(mode: BtChartMode) {
  emit('update:chartMode', mode)
  // 切出分时/5日分时模式时自动关闭 MACDFS（5 日图同样支持 MACDFS 叠加）
  if (mode !== 'intraday' && mode !== '5day') emit('update:macdOn', false)
}
</script>

<style scoped>
/* 走势分析卡片（从个股详情移植） */
.bt-chart-card { margin-bottom: 16px; }
.sd-ind-btns { display:flex; gap:4px; }
.sd-ind-btn { font-size:11px; padding:2px 8px; border-radius:4px; background:#f5f5f5; cursor:pointer; color:#666; }
.sd-ind-btn.active { background:#1a73e8; color:#fff; }
.sd-chart-tabs { display:flex; gap:2px; }
.sd-tab { font-size:12px; padding:4px 10px; border-radius:4px; cursor:pointer; color:#666; }
.sd-tab.active { background:#e8f0fe; color:#1a73e8; font-weight:600; }
.sd-placeholder { text-align:center; padding:60px 20px; color:#ccc; font-size:13px; }
.pattern-notes { margin-top: 12px; padding: 10px 12px; background: #fafbfc; border: 1px solid #eef0f2; border-radius: 4px; }
.pattern-notes-title { font-size: 12px; font-weight: 600; color: #555; margin-bottom: 8px; }
.pattern-note { font-size: 12px; color: #333; padding: 6px 0; border-top: 1px dashed #e8e8e8; }
.pattern-note:first-of-type { border-top: none; }
.pn-head { font-weight: 600; color: #c0392b; }
.pn-detail { margin: 2px 0; color: #444; }
.pn-seg { color: #888; font-family: Consolas, Monaco, monospace; font-size: 11px; }

</style>
