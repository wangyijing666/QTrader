<script setup lang="ts">
/**
 * AI 训练营 — 分时回放
 * 随机抽一只股票 + 随机历史交易日，播放当日分时（速度可调）。
 * 播放到哪一刻就按那一刻价格买卖（全仓），当日可买可卖（不设 T+1）。
 * 播放结束结算收益率并保存成绩。
 */
import { ref, computed, reactive, onMounted, onUnmounted } from 'vue'
import * as echarts from 'echarts'
import {
  getRandomStock,
  getTrainingKline,
  getTrainingIntraday,
  saveTrainingRecord,
} from '@/api/training'
import type { IntradayReplayData } from '@/api/training'
import { TradeSimulator, DEFAULT_CAPITAL } from '@/utils/trainingSimulator'
// 分时 MACD 统一走 utils/indicators（P2-5：消除与 utils/intraday.ts 的重复实现）
import { calcMACDWithSeed } from '@/utils/indicators'

const SPEEDS = [1, 2, 4, 8]

const container = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null
let timer: number | null = null

const loading = ref(false)
const started = ref(false)
const finished = ref(false)
const error = ref('')
const msg = ref('点击「开始训练」，随机股票 + 随机日期播放分时')
const stock = ref<{ code: string; name: string }>()
const data = ref<IntradayReplayData>()
const playing = ref(false)
const speed = ref(1)
const currentIndex = ref(0)
let sim = reactive(new TradeSimulator(DEFAULT_CAPITAL, undefined, false))

const currentPrice = computed(() => {
  if (!data.value) return 0
  return data.value.prices[currentIndex.value] ?? 0
})
const retPct = computed(() => (started.value ? sim.returnPct(currentPrice.value) : 0))
const changePct = computed(() => {
  const d = data.value
  if (!d || !d.pre_close) return 0
  return ((currentPrice.value - d.pre_close) / d.pre_close) * 100
})
const currentTime = computed(() => {
  const d = data.value
  if (!d) return '--:--'
  const t = d.times[currentIndex.value] ?? ''
  return t.length === 4 ? `${t.slice(0, 2)}:${t.slice(2)}` : t
})
const progress = computed(() => {
  if (!data.value) return 0
  return Math.round((currentIndex.value / (data.value.prices.length - 1)) * 100)
})
const retClass = computed(() => (retPct.value >= 0 ? 'up' : 'down'))

function disposeChart() {
  if (chart) {
    chart.dispose()
    chart = null
  }
}

function renderChart() {
  if (!data.value || !container.value) return
  if (!chart) chart = echarts.init(container.value)
  const d = data.value
  const n = currentIndex.value + 1
  const times = d.times.slice(0, n)
  const shown = d.prices.slice(0, n)
  const avgs = d.avg_prices.slice(0, n)
  const vols = d.volumes.slice(0, n)

  // 成交量柱按涨跌着色（当前价 vs 前一根价，首根比昨收）
  const volData = vols.map((v, i) => {
    const prev = i === 0 ? d.pre_close : d.prices[i - 1]
    return {
      value: v,
      itemStyle: { color: d.prices[i] >= prev ? '#e74c3c' : '#27ae60', opacity: 0.4 },
    }
  })

  // MACD（分钟级 12/26/9）：历史分时无 seed_prices，用昨收近似种子。
  // EMA/DIF/DEA 均因果计算（只依赖已揭示数据），不偷看未来。
  const macd = calcMACDWithSeed(d.prices, Array(60).fill(d.pre_close))
  const shownDif = macd ? macd.dif.slice(0, n) : []
  const shownDea = macd ? macd.dea.slice(0, n) : []
  const histData = macd
    ? macd.hist.slice(0, n).map(v =>
        v === null ? { value: null, itemStyle: {} }
          : { value: v, itemStyle: { color: v >= 0 ? '#e74c3c' : '#27ae60', opacity: 0.5 } },
      )
    : []

  // MACD y 轴对称范围
  const validHist = (macd?.hist || []).filter((v): v is number => v !== null && !isNaN(v))
  const maxAbs = validHist.length > 0 ? Math.max(...validHist.map(v => Math.abs(v))) * 1.3 : 1

  chart.setOption({
    animation: false,
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
      formatter: (params: any[]) => {
        const p = params[0]
        const i = p?.dataIndex ?? 0
        const t = times[i] || ''
        const tm = t.length === 4 ? `${t.slice(0, 2)}:${t.slice(2)}` : t
        const price = shown[i]
        const pct = d.pre_close && price != null ? ((price - d.pre_close) / d.pre_close) * 100 : 0
        return [
          tm,
          `价格 ${price != null ? price.toFixed(2) : '--'} <b style="color:${pct >= 0 ? '#e74c3c' : '#27ae60'}">${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%</b>`,
          `均价 ${avgs[i] != null ? avgs[i].toFixed(2) : '--'}`,
          `成交量 ${vols[i] ?? '--'}`,
        ].join('<br/>')
      },
    },
    legend: {
      data: ['价格', '均价', 'DIF', 'DEA'],
      top: 2, left: 'center', itemWidth: 18, itemHeight: 10,
      textStyle: { fontSize: 12 },
    },
    grid: [
      { left: '6%', right: '6%', top: 32, bottom: '36%' }, // 价格
      { left: '6%', right: '6%', bottom: '18%', height: '15%' }, // MACD
      { left: '6%', right: '6%', bottom: 8, height: '14%' }, // 成交量
    ],
    xAxis: [
      { type: 'category', data: times, boundaryGap: false, axisLabel: { color: '#999', formatter: (v: string) => (v.length === 4 ? `${v.slice(0, 2)}:${v.slice(2)}` : v) } },
      { type: 'category', gridIndex: 1, data: times, axisLabel: { show: false }, axisTick: { show: false } },
      { type: 'category', gridIndex: 2, data: times, axisLabel: { show: false }, axisTick: { show: false } },
    ],
    yAxis: [
      { scale: true, splitLine: { lineStyle: { color: 'rgba(0,0,0,0.05)' } }, axisLabel: { color: '#999' } },
      { gridIndex: 1, axisLabel: { fontSize: 9 }, splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } }, min: -maxAbs, max: maxAbs, splitNumber: 3 },
      { gridIndex: 2, splitNumber: 2, axisLabel: { show: false }, splitLine: { show: false } },
    ],
    dataZoom: [{ type: 'inside', xAxisIndex: [0, 1, 2], start: 0, end: 100 }],
    series: [
      {
        name: '价格',
        type: 'line',
        data: shown,
        xAxisIndex: 0, yAxisIndex: 0,
        showSymbol: false,
        lineStyle: { width: 2, color: '#1a73e8' },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: 'rgba(26,115,232,0.25)' },
            { offset: 1, color: 'rgba(26,115,232,0.03)' },
          ]),
        },
        markLine: {
          symbol: 'none',
          silent: true,
          label: { show: false },
          data: [
            { yAxis: d.pre_close, lineStyle: { color: '#999', type: 'dashed' } },
            { xAxis: times[times.length - 1], lineStyle: { color: '#f39c12', type: 'dashed' } },
          ],
        },
      },
      {
        name: '均价',
        type: 'line',
        data: avgs,
        xAxisIndex: 0, yAxisIndex: 0,
        showSymbol: false,
        lineStyle: { width: 1, color: '#f39c12' },
      },
      {
        name: 'DIF',
        type: 'line',
        data: shownDif,
        xAxisIndex: 1, yAxisIndex: 1,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1.5, color: '#2196f3' },
      },
      {
        name: 'DEA',
        type: 'line',
        data: shownDea,
        xAxisIndex: 1, yAxisIndex: 1,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1.5, color: '#f39c12' },
      },
      {
        name: 'MACD',
        type: 'bar',
        data: histData,
        xAxisIndex: 1, yAxisIndex: 1,
        barWidth: '50%',
      },
      {
        name: '成交量',
        type: 'bar',
        data: volData,
        xAxisIndex: 2, yAxisIndex: 2,
        barWidth: '60%',
      },
    ],
  })
}

async function start() {
  loading.value = true
  error.value = ''
  stopTimer()
  try {
    const attempts = 1
    let lastErr: Error | null = null
    for (let a = 0; a < attempts; a++) {
      try {
        await setupRound()
        lastErr = null
        break
      } catch (e) {
        lastErr = e as Error
        if (a < attempts - 1) continue
        throw lastErr
      }
    }
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

/** 单轮开局：随机抽股 → 随机日期 → 分时回放 */
async function setupRound() {
  const rs = await getRandomStock()
  if (rs.code !== 200) throw new Error(rs.message || '抽取股票失败')
  const s = rs.data

  const k = await getTrainingKline(s.code, 250)
  if (k.code !== 200) throw new Error(k.message || '获取日K失败')
  const dates = k.data.dates
  if (!dates.length) throw new Error('该股无日K数据')
  const date = dates[Math.floor(Math.random() * dates.length)]
  const it = await getTrainingIntraday(s.code, date)
  if (it.code !== 200) throw new Error(it.message || `获取 ${date} 分时失败`)

  stock.value = s
  data.value = it.data
  sim = reactive(new TradeSimulator(DEFAULT_CAPITAL, undefined, false))
  currentIndex.value = 0
  playing.value = true
  finished.value = false
  started.value = true
  msg.value = `${s.name} ${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6)}，分时开始播放`
  startTimer()
  nextTickChart()
}

function startTimer() {
  stopTimer()
  // 速度 = 每根K线出现的间隔：1x 每 3 秒一根，8x 每 3/8 秒一根（逐根出现，间隔随速度缩短）
  const intervalMs = 3000 / speed.value
  timer = window.setInterval(() => {
    if (!playing.value || finished.value) return
    const d = data.value
    if (!d) return
    if (currentIndex.value >= d.prices.length - 1) {
      finish()
      return
    }
    currentIndex.value += 1
    renderChart()
  }, intervalMs)
}

function stopTimer() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function togglePlay() {
  if (finished.value) return
  playing.value = !playing.value
  if (playing.value) {
    startTimer()
  } else {
    stopTimer()
  }
}

function setSpeed(v: number) {
  speed.value = v
  // 播放中切换速度：重启定时器让新间隔立即生效
  if (playing.value && !finished.value) startTimer()
}

function onSeek(e: Event) {
  const v = Number((e.target as HTMLInputElement).value)
  if (!data.value) return
  currentIndex.value = Math.round((v / 100) * (data.value.prices.length - 1))
  renderChart()
}

function doBuy() {
  if (finished.value) return
  try {
    const rec = sim.buy(currentPrice.value, currentIndex.value)
    msg.value = `买入 ${rec.qty} 股 @ ${rec.price}`
  } catch (e) {
    msg.value = (e as Error).message
  }
}

function doSell() {
  if (finished.value) return
  try {
    const rec = sim.sell(currentPrice.value, currentIndex.value)
    msg.value = `卖出 ${rec.qty} 股 @ ${rec.price}，盈亏 ${rec.profit}`
  } catch (e) {
    msg.value = (e as Error).message
  }
}

async function finish() {
  stopTimer()
  playing.value = false
  finished.value = true
  const finalAssets = sim.totalAssets(currentPrice.value)
  const pct = sim.returnPct(currentPrice.value)
  msg.value = `回放结束！收益率 ${pct}%`
  try {
    await saveTrainingRecord({
      mode: 'intraday',
      stock_code: stock.value!.code,
      stock_name: stock.value!.name,
      start_date: data.value!.date,
      end_date: data.value!.date,
      initial_capital: DEFAULT_CAPITAL,
      final_assets: finalAssets,
      return_pct: pct,
      trade_count: sim.trades.length,
      buy_points: sim.trades.map((t) => ({ side: t.side, price: t.price, qty: t.qty, day: t.day })),
    })
  } catch {
    msg.value += '（成绩保存失败）'
  }
}

function nextTickChart() {
  requestAnimationFrame(renderChart)
}

onMounted(() => {
  renderChart()
  window.addEventListener('resize', onResize)
})

onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  stopTimer()
  disposeChart()
})
function onResize() {
  chart?.resize()
}
</script>

<template>
  <div class="intraday-replay">
    <div class="toolbar">
      <div class="left">
        <button class="btn-primary" :disabled="loading" @click="start">
          {{ loading ? '加载中…' : started ? '重新开局' : '开始训练' }}
        </button>
        <span v-if="stock" class="stock">{{ stock.name }}（{{ stock.code }}）</span>
      </div>
      <div class="msg">{{ msg }}</div>
    </div>

    <div v-if="error" class="error">{{ error }}</div>

    <div v-if="started" class="replay-body">
      <div class="chart-wrap">
        <div ref="container" class="chart"></div>
      </div>

      <div class="panel">
        <div class="panel-row">
          <span>时间</span>
          <b class="mono">{{ currentTime }}</b>
        </div>
        <div class="panel-row">
          <span>现价</span>
          <b class="mono">{{ currentPrice.toFixed(2) }}</b>
        </div>
        <div class="panel-row">
          <span>涨跌幅</span>
          <b class="mono" :class="changePct >= 0 ? 'up' : 'down'">{{ changePct.toFixed(2) }}%</b>
        </div>
        <div class="panel-row">
          <span>持仓</span>
          <b class="mono">{{ sim.qty }} 股</b>
        </div>
        <div class="panel-row">
          <span>收益率</span>
          <b class="mono" :class="retClass">{{ retPct.toFixed(2) }}%</b>
        </div>

        <div class="controls">
          <button class="btn-play" :disabled="finished" @click="togglePlay">
            {{ playing ? '暂停' : '播放' }}
          </button>
          <div class="speeds">
            <button
              v-for="s in SPEEDS"
              :key="s"
              class="speed"
              :class="{ active: speed === s }"
              @click="setSpeed(s)"
            >{{ s }}x</button>
          </div>
        </div>

        <input
          class="seek"
          type="range"
          min="0"
          max="100"
          :value="progress"
          @input="onSeek"
        />

        <div class="ops">
          <button class="btn-buy" :disabled="finished" @click="doBuy">买入</button>
          <button class="btn-sell" :disabled="finished" @click="doSell">卖出</button>
        </div>
        <div class="hint">播放到哪一刻就按那一刻价格成交；当日可买可卖（不限 T+1）。</div>

        <div v-if="sim.trades.length" class="trades">
          <div v-for="(t, i) in sim.trades" :key="i" class="trade-row">
            <span :class="t.side">{{ t.side === 'buy' ? '买' : '卖' }}</span>
            <span class="mono">{{ t.price.toFixed(2) }}</span>
            <span class="mono">{{ t.qty }}股</span>
            <span class="mono muted">{{ currentTime }}</span>
          </div>
        </div>
      </div>
    </div>

    <div v-else class="placeholder">随机股票 + 随机历史交易日，练盘中买卖点判断。</div>
  </div>
</template>

<style scoped>
.intraday-replay {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  height: 100%;
}

.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
  flex-wrap: wrap;
}
.left {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}
.stock {
  font-weight: 600;
  color: var(--color-text);
}
.msg {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.error {
  color: #fff;
  font-size: var(--text-sm);
  padding: var(--space-2) var(--space-3);
  background: var(--color-danger);
  border-radius: var(--radius-md);
}

.replay-body {
  display: flex;
  gap: var(--space-4);
  flex: 1;
  min-height: 0;
}
.chart-wrap {
  flex: 1;
  min-width: 0;
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: var(--space-3);
}
.chart {
  width: 100%;
  height: 100%;
  min-height: 440px;
}

.panel {
  width: 240px;
  flex-shrink: 0;
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: var(--space-4);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}
.panel-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: var(--text-sm);
  color: var(--color-text-secondary);
}
.panel-row b {
  color: var(--color-text);
  font-size: var(--text-md);
}
.mono {
  font-family: var(--font-mono);
}
.up {
  color: var(--color-up);
}
.down {
  color: var(--color-down);
}
.controls {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  margin-top: var(--space-2);
}
.btn-play {
  padding: var(--space-2) var(--space-4);
  border: none;
  border-radius: var(--radius-md);
  background: var(--color-primary);
  color: #fff;
  cursor: pointer;
}
.btn-play:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.speeds {
  display: flex;
  gap: var(--space-1);
}
.speed {
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--color-border);
  background: var(--color-surface-alt);
  border-radius: var(--radius-sm);
  cursor: pointer;
  color: var(--color-text-secondary);
  font-size: var(--text-xs);
}
.speed.active {
  border-color: var(--color-primary);
  color: var(--color-primary);
  background: var(--color-primary-bg);
}
.seek {
  width: 100%;
  accent-color: var(--color-primary);
}
.ops {
  display: flex;
  gap: var(--space-2);
}
.ops button {
  flex: 1;
  padding: var(--space-3) 0;
  border: none;
  border-radius: var(--radius-md);
  font-size: var(--text-base);
  cursor: pointer;
  color: #fff;
}
.ops button:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.btn-buy {
  background: var(--color-up);
}
.btn-sell {
  background: var(--color-down);
}
.hint {
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}
.trades {
  border-top: 1px solid var(--color-border-light);
  padding-top: var(--space-3);
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  max-height: 160px;
  overflow-y: auto;
}
.trade-row {
  display: flex;
  gap: var(--space-3);
  font-size: var(--text-xs);
  align-items: center;
}
.trade-row .buy {
  color: var(--color-up);
  font-weight: 700;
}
.trade-row .sell {
  color: var(--color-down);
  font-weight: 700;
}
.muted {
  color: var(--color-text-muted);
}
.placeholder {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--color-text-muted);
  font-size: var(--text-md);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
}
</style>
