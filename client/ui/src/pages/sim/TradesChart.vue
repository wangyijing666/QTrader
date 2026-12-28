<script setup lang="ts">
defineOptions({ name: 'TradesChart' })
/**
 * 模拟盘成交图（spec 64 成交流水可视化）
 *
 * 两种视图：
 * - **日K**：选定股票的日K + 成交买卖点；同日同方向的多笔成交聚合为一个标记，
 *   纵坐标取该方向当日成交均价（否则同日多笔会重叠在同一点上）。
 *   落在 K 线范围之外的成交显式提示笔数，不静默丢弃。
 * - **分时**：同一天既买又卖时（做T）日K上两点重合看不出先后，改按成交日切到
 *   分时图，用成交的**日内时刻**（`trade_time`）定位买卖点。
 *   历史行没有日内时刻（旧数据），不标注并提示重新回放补齐。
 */
import { ref, computed, watch } from 'vue'
import KlineChart from '@/components/chart/KlineChart.vue'
import IntradayChart from '@/components/chart/IntradayChart.vue'
import { getKline, getIntradayByDate } from '@/api/market'
import { getSimTrades } from '@/api/sim'
import { buildFullTimes } from '@/utils/intraday'
import type { KlineData, IntradayData, SimTrade } from '@/types'

const props = defineProps<{
  /** 可选股票（成交流水 ∪ 持仓 ∪ 挂载清单） */
  codes: Array<{ code: string; label: string }>
  /** 有新成交或完整重读账本后刷新当前股票。 */
  revision?: number
}>()

/** 日K根数上限（后端 count 上限 1000，约 4 年，覆盖成交流水跨度） */
const KLINE_COUNT = 1000

const selected = ref('')
const view = ref<'kline' | 'intraday'>('kline')
const kline = ref<KlineData | null>(null)
const trades = ref<SimTrade[]>([])
const loading = ref(false)
const err = ref('')
const tradeError = ref('')
let chartRequest = 0
let intradayRequest = 0

/** 分时视图状态 */
const day = ref('')
const intraday = ref<IntradayData | null>(null)
const intraLoading = ref(false)
const intraErr = ref('')

/**
 * 图表上那条分时曲线**实际对应**的成交日（数据到位后才更新）
 *
 * 买卖点/明细/提示都以它为准，而不是跟着下拉框 `day` 走：`day` 一变就重算标记，
 * 而曲线要等 QMT 请求（1s+），会让图表先重绘一次「旧曲线 + 新标记」（错配），
 * 数据回来再绘一次 —— 用户看到的就是"切日期刷了两遍"。
 */
const loadedDay = ref('')

/** 成交日期键：trade_date "YYYY-MM-DD" → K 线 dates "YYYYMMDD" */
function dateKey(t: SimTrade): string {
  return String(t.trade_date).replace(/-/g, '').slice(0, 8)
}

/** 成交日（YYYY-MM-DD）：分时视图按日回看 */
function dayKey(t: SimTrade): string {
  return String(t.trade_date).slice(0, 10)
}

/** 买卖点：按 (日期, 方向) 聚合，price 取该方向当日成交均价 */
const marks = computed(() => {
  const agg = new Map<string, { date: string; signal: string; amount: number; qty: number }>()
  for (const t of trades.value) {
    const date = dateKey(t)
    const key = `${date}:${t.side}`
    const cur = agg.get(key) || { date, signal: t.side, amount: 0, qty: 0 }
    cur.amount += Number(t.amount) || 0
    cur.qty += Number(t.qty) || 0
    agg.set(key, cur)
  }
  return [...agg.values()]
    .filter(a => a.qty > 0)
    .map(a => ({ date: a.date, signal: a.signal, price: +(a.amount / a.qty).toFixed(3) }))
})

/** 落在 K 线范围外的成交笔数（显式提示，避免被当成"没有成交"） */
const offChart = computed(() => {
  if (!kline.value) return 0
  const dates = new Set(kline.value.dates.map(date => String(date).replace(/-/g, '')))
  return trades.value.filter(t => !dates.has(dateKey(t))).length
})

/** 该股有成交的日期（倒序，供分时视图切换） */
const tradeDays = computed(() =>
  [...new Set(trades.value.map(dayKey))].sort().reverse())

/** 分时视图中选中日的成交（按曲线实际对应日，见 loadedDay 说明） */
const dayTrades = computed(() =>
  trades.value.filter(t => dayKey(t) === (loadedDay.value || day.value)))

/** 不平移开盘成交或行情缺口中的成交，保留原时刻与账本价格。 */
const minuteGrid = new Set(buildFullTimes())
const locatedTrades = computed(() => {
  const data = intraday.value
  const marks: { time: string; signal: string; price: number; reason: string }[] = []
  const unmatched: string[] = []
  if (!data || !loadedDay.value) return { marks, unmatched }
  const actual = new Set(data.times.filter((_, i) => data.prices[i] > 0 && Number.isFinite(data.prices[i])))
  for (const trade of dayTrades.value) {
    if (!trade.trade_time) continue
    const time = trade.trade_time.slice(0, 5)
    if (minuteGrid.has(time) && actual.has(time.replace(':', '')) && trade.price > 0 && Number.isFinite(trade.price)) {
      marks.push({ time, signal: trade.side, price: trade.price, reason: trade.reason || '' })
    } else {
      unmatched.push(time)
    }
  }
  return { marks, unmatched }
})

/** 选中日中缺日内时刻的笔数（旧数据，重新回放可补齐） */
const noTimeCount = computed(() =>
  dayTrades.value.filter(t => !t.trade_time).length)

async function load(code: string): Promise<void> {
  const request = ++chartRequest
  ++intradayRequest
  const selectedDay = day.value
  day.value = loadedDay.value = ''
  intraday.value = null
  intraLoading.value = false
  intraErr.value = err.value = tradeError.value = ''
  kline.value = null
  trades.value = []
  loading.value = !!code
  if (!code) return

  const [daily, ledger] = await Promise.allSettled([
    getKline(code, KLINE_COUNT, '1d'),
    getSimTrades(500, code),
  ])
  if (request !== chartRequest || selected.value !== code) return
  if (daily.status === 'rejected') {
    err.value = 'K 线加载失败'
  } else if (daily.value.code !== 200 || !daily.value.data) {
    err.value = daily.value.msg || '未取得日 K 线'
  } else if (daily.value.data.code !== code || daily.value.data.period !== '1d') {
    err.value = '无法核实日线标的或周期'
  } else {
    kline.value = daily.value.data
  }
  if (ledger.status === 'rejected') {
    tradeError.value = '成交流水加载失败'
  } else if (ledger.value.code !== 200 || !Array.isArray(ledger.value.data?.trades)) {
    tradeError.value = ledger.value.msg || '成交流水数据不完整'
  } else if (ledger.value.data.trades.some(t => t.stock_code !== code)) {
    tradeError.value = '成交流水标的与所选股票不一致'
  } else {
    trades.value = ledger.value.data.trades
    day.value = tradeDays.value.includes(selectedDay) ? selectedDay : tradeDays.value[0] || ''
  }
  loading.value = false
}

/** 同一标的内换日可以暂留已标明日期的旧图。换标的、切视图或账本更新则作废旧请求。 */
async function loadIntraday(): Promise<void> {
  const request = ++intradayRequest
  const code = selected.value
  const wantDay = day.value
  intraLoading.value = false
  intraErr.value = ''
  if (view.value !== 'intraday' || !code || !wantDay || loading.value) {
    intraday.value = null
    loadedDay.value = ''
    return
  }
  intraLoading.value = true
  try {
    const r = await getIntradayByDate(code, wantDay)
    if (request !== intradayRequest) return
    if (r.code !== 200 || !r.data) {
      intraErr.value = r.msg || '该日无分时数据'
    } else if (r.data.code !== code || r.data.trade_date?.replace(/-/g, '') !== wantDay.replace(/-/g, '')) {
      intraErr.value = '无法核实分时标的或交易日，已隐藏曲线'
    } else {
      intraday.value = r.data
      loadedDay.value = wantDay
    }
  } catch {
    if (request === intradayRequest) intraErr.value = '分时数据加载失败'
  } finally {
    if (request === intradayRequest) {
      intraLoading.value = false
      if (intraErr.value) {
        intraday.value = null
        loadedDay.value = ''
      }
    }
  }
}

// 可选股票变化时保持选中有效（默认第一只）
watch(() => props.codes, (list) => {
  if (!list.length) {
    selected.value = ''
    return
  }
  if (!list.some(c => c.code === selected.value)) selected.value = list[0].code
}, { immediate: true, deep: true })

watch([selected, () => props.revision], ([code]) => { void load(code) }, { immediate: true })
watch([view, day, selected], loadIntraday)
</script>

<template>
  <div class="trades-chart">
    <div class="tc-bar">
      <select v-model="selected" aria-label="成交图股票" class="tc-select" :disabled="!codes.length">
        <option v-for="c in codes" :key="c.code" :value="c.code">{{ c.label }}</option>
      </select>
      <div class="tc-tabs">
        <button :class="{ active: view === 'kline' }" @click="view = 'kline'">日K</button>
        <button :class="{ active: view === 'intraday' }" @click="view = 'intraday'">分时</button>
      </div>
      <select v-if="view === 'intraday' && tradeDays.length" v-model="day" aria-label="成交日" class="tc-day">
        <option v-for="d in tradeDays" :key="d" :value="d">{{ d }}</option>
      </select>
      <!-- 状态位：同一时刻只占一处，避免提示插入/移除顶动下方图表 -->
      <span v-if="loading" class="tc-dim">加载中…</span>
      <span v-else-if="tradeError || (view === 'kline' && err)" class="tc-error" role="alert">
        {{ [tradeError, view === 'kline' ? err : ''].filter(Boolean).join('，') }}
        <button type="button" @click="load(selected)">重试</button>
      </span>
      <span v-else-if="intraLoading" class="tc-dim">分时加载中…<template v-if="loadedDay">当前显示 {{ loadedDay }}</template></span>
      <span v-else-if="intraErr" class="tc-error">{{ intraErr }}</span>
      <span v-else-if="view === 'kline' && codes.length" class="tc-dim">
        {{ tradeDays.length }} 个成交日
        <template v-if="offChart">（另有 {{ offChart }} 笔在图表日期之外）</template>
      </span>
    </div>

    <p v-if="trades.length === 500" class="tc-dim">按该股最近 500 笔成交绘制，可能未覆盖全部交易。</p>
    <!-- 日K视图 -->
    <template v-if="view === 'kline'">
      <KlineChart v-if="kline" :data="kline" indicator="ma" :trade-marks="marks" />
      <p v-else-if="!loading && !err" class="tc-empty">{{ codes.length ? '暂无 K 线数据' : '暂无成交股票' }}</p>
    </template>

    <!-- 分时视图：容器常驻（框架在、数据后填，不整块出现/消失） -->
    <template v-else>
      <div class="tc-chart-wrap">
        <IntradayChart :data="intraday" :trade-marks="locatedTrades.marks" />
        <!-- 空态提示浮在容器上，不参与布局（否则会顶动图表） -->
        <p v-if="!intraday" class="tc-overlay">
          {{ loading || intraLoading ? '分时加载中…' : (tradeError || intraErr || (day ? '该日暂无分时数据' : '没有可选成交日')) }}
        </p>
      </div>
      <p v-if="locatedTrades.unmatched.length" class="tc-dim tc-unmatched" role="status">
        {{ locatedTrades.unmatched.length }} 笔成交未在分钟图标注（{{ [...new Set(locatedTrades.unmatched)].join('、') }}）。
        分钟图从 09:31 开始，只标有当分钟行情和有效成交价的记录。完整明细见下表。
      </p>
      <p v-if="noTimeCount" class="tc-dim">
        另有 {{ noTimeCount }} 笔无日内时刻（旧数据）：重新「历史重演」后可在分时图显示
      </p>
      <div v-if="dayTrades.length" class="tc-scroll" tabindex="0" role="region" aria-label="所选日成交明细">
      <table class="tc-list">
        <thead>
          <tr><th>时刻</th><th>方向</th><th>价格</th><th>数量</th><th>理由</th></tr>
        </thead>
        <tbody>
          <tr v-for="(t, i) in dayTrades" :key="i">
            <td class="dim">{{ t.trade_time || '—' }}</td>
            <td :class="t.side === 'buy' ? 'up' : 'down'">{{ t.side === 'buy' ? '买' : '卖' }}</td>
            <td>{{ t.price }}</td>
            <td>{{ t.qty }}</td>
            <td class="reason">{{ t.reason }}</td>
          </tr>
        </tbody>
      </table>
      </div>
    </template>
  </div>
</template>

<style scoped>
.trades-chart { min-width: 0; margin-bottom: 12px; container-type: inline-size; }
.tc-bar { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; flex-wrap: wrap; }
.tc-select, .tc-day {
  min-height: 32px;
  border: 1px solid #cbd5e1;
  border-radius: 5px;
  background: #fff;
  color: var(--color-text);
  padding-inline: 7px;
  font: inherit;
  font-variant-numeric: tabular-nums;
}
.tc-select { min-width: 160px; max-width: 100%; }
.tc-day { min-width: 122px; }
.tc-tabs { display: flex; border: 1px solid #ddd; border-radius: 6px; overflow: hidden; }
.tc-tabs button {
  min-height: 30px; padding: 4px 12px; border: none; background: #fff; cursor: pointer; font-size: 13px;
}
.tc-tabs button.active { background: var(--color-primary-active); color: #fff; }
.tc-dim { color: var(--color-text-secondary); font-size: 12px; }
.tc-error { color: var(--color-danger); font-size: 12px; }
.tc-empty { color: #888; text-align: center; padding: 24px 0; margin: 0; }
/* 分时图容器常驻：空态浮层不占布局，避免加载前后顶动图表 */
.tc-chart-wrap { position: relative; }
.tc-overlay {
  position: absolute; top: 45%; left: 0; right: 0; margin: 0;
  text-align: center; color: #aaa; font-size: 13px; pointer-events: none;
}
.tc-scroll { overflow-x: auto; }
.tc-list { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }
.tc-list th, .tc-list td {
  text-align: left; padding: 4px 8px; border-bottom: 1px solid #f0f0f0;
}
.tc-list th { color: var(--color-text-secondary); background: var(--color-surface-hover); font-weight: 500; }
.tc-list .dim { color: var(--color-text-secondary); }
.tc-list .up { color: #b42318; }
.tc-list .down { color: #147441; }
.tc-list :is(th, td):not(:last-child) { white-space: nowrap; font-variant-numeric: tabular-nums; }
.tc-list .reason { line-height: 1.55; overflow-wrap: anywhere; color: var(--color-text-secondary); }
.tc-unmatched { line-height: 1.6; color: #864511; }
.tc-bar :is(button, select):focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
@container (width < 34rem) {
  .tc-bar { gap: 6px; }
  .tc-select { flex: 1 1 133px; min-width: 0; }
  .tc-tabs button { padding-inline: 9px; }
  .tc-day { flex: 1 0 120px; }
  .tc-list, .tc-list thead, .tc-list tbody { display: block; }
  .tc-list tr { display: grid; grid-template-columns: 1.2fr .85fr 1.15fr 1fr; }
  .tc-list th, .tc-list td { padding: 5px 4px; font-size: 12px; }
  .tc-list td:not(:last-child) { border-bottom: 0; }
  .tc-list :is(th,td):nth-child(3), .tc-list :is(th,td):nth-child(4) { text-align: right; }
  .tc-list th:last-child { position: absolute; clip-path: inset(50%); }
  .tc-list .reason { grid-column: 1 / -1; padding-top: 0; }
}
</style>
