<script setup lang="ts">
/**
 * AI 训练营 — 日K回放
 * 随机抽一只股票，回放一年日K：初始揭示 20 根，之后逐日揭示。
 * 用户判断 买入/持有/卖出（全仓），按当日收盘价成交，遵守 T+1。
 * 全部揭示后结算收益率并保存成绩。
 */
import { ref, computed, reactive, onMounted, onUnmounted } from 'vue'
import * as echarts from 'echarts'
import type { KlineData } from '@/types'
import { getRandomStock, getTrainingKline, saveTrainingRecord } from '@/api/training'
import { TradeSimulator, DEFAULT_CAPITAL } from '@/utils/trainingSimulator'
// 日线 MACD 统一走 utils/indicators（P2-5）：由朴素 EMA（种子=首值）改为
// 与后端口径对齐的窗口种子 EMA；行为变化见该模块测试的差异说明
import { calcMACD } from '@/utils/indicators'

const INITIAL_REVEAL = 20

const container = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null

const loading = ref(false)
const started = ref(false)
const finished = ref(false)
const error = ref('')
const msg = ref('点击「开始训练」，随机抽取一只股票回放一年日K')
const stock = ref<{ code: string; name: string }>()
const kline = ref<KlineData>()
const revealCount = ref(0)
const buyMarks = ref<number[]>([])
const sellMarks = ref<number[]>([])
let sim = reactive(new TradeSimulator(DEFAULT_CAPITAL, undefined, true))

const currentPrice = computed(() => {
  if (!kline.value || revealCount.value === 0) return 0
  return kline.value.close[revealCount.value - 1] ?? 0
})
const retPct = computed(() => (started.value ? sim.returnPct(currentPrice.value) : 0))
const totalDays = computed(() => kline.value?.dates.length ?? 0)
const retClass = computed(() => (retPct.value >= 0 ? 'up' : 'down'))

function disposeChart() {
  if (chart) {
    chart.dispose()
    chart = null
  }
}

function renderChart() {
  if (!kline.value || !container.value) return
  if (!chart) chart = echarts.init(container.value)
  const k = kline.value
  const count = revealCount.value
  const dates = k.dates.slice(0, count)
  const candle = dates.map((_, i) => [k.open[i], k.close[i], k.low[i], k.high[i]])
  const vols = k.volume.slice(0, count)

  // 成交量柱按涨跌着色（红涨绿跌）
  const volColors = k.close
    .slice(0, count)
    .map((c, i) => (c >= (k.open[i] || c) ? '#e74c3c' : '#27ae60'))

  // MACD（基于全量收盘价，只截取已揭示部分）
  const macd = calcMACD(k.close)
  const macdData = macd.macd.slice(0, count)
  const difData = macd.dif.slice(0, count)
  const deaData = macd.dea.slice(0, count)

  const buyScatter = buyMarks.value
    .filter((i) => i < count)
    .map((i) => [dates[i], k.low[i]])
  const sellScatter = sellMarks.value
    .filter((i) => i < count)
    .map((i) => [dates[i], k.high[i]])

  chart.setOption({
    animation: false,
    legend: { show: false },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
      formatter: (params: any[]) => {
        const p = params[0]
        const i = p?.dataIndex ?? 0
        return [
          k.dates[i],
          `开 ${k.open[i]}　收 ${k.close[i]}`,
          `高 ${k.high[i]}　低 ${k.low[i]}`,
        ].join('<br/>')
      },
    },
    grid: [
      { left: 8, right: 8, top: 30, bottom: '36%' }, // K线
      { left: 8, right: 8, top: '67%', bottom: '20%' }, // MACD
      { left: 8, right: 8, top: '82%', bottom: 4 }, // 成交量
    ],
    xAxis: [
      { type: 'category', data: dates, boundaryGap: true, axisLabel: { show: false }, axisTick: { show: false } },
      { type: 'category', gridIndex: 1, data: dates, axisLabel: { show: false }, axisTick: { show: false } },
      { type: 'category', gridIndex: 2, data: dates, axisLabel: { color: '#999' } },
    ],
    yAxis: [
      { scale: true, splitLine: { lineStyle: { color: 'rgba(0,0,0,0.05)' } }, axisLabel: { color: '#999' } },
      { gridIndex: 1, splitNumber: 2, axisLabel: { show: false }, splitLine: { show: false } },
      { gridIndex: 2, splitNumber: 2, axisLabel: { show: false }, splitLine: { show: false } },
    ],
    dataZoom: [{ type: 'inside', xAxisIndex: [0, 1, 2], start: 60, end: 100 }],
    series: [
      {
        name: 'K线',
        type: 'candlestick',
        data: candle,
        itemStyle: {
          color: '#e74c3c', color0: '#27ae60',
          borderColor: '#e74c3c', borderColor0: '#27ae60',
        },
      },
      {
        name: 'DIF',
        type: 'line',
        data: difData,
        xAxisIndex: 1, yAxisIndex: 1,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1, color: '#3498db' },
      },
      {
        name: 'DEA',
        type: 'line',
        data: deaData,
        xAxisIndex: 1, yAxisIndex: 1,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1, color: '#f39c12' },
      },
      {
        name: 'MACD',
        type: 'bar',
        data: macdData,
        xAxisIndex: 1, yAxisIndex: 1,
        barWidth: '50%',
        itemStyle: { color: (p: any) => (p.value >= 0 ? '#e74c3c' : '#27ae60') },
      },
      {
        name: '成交量',
        type: 'bar',
        data: vols,
        xAxisIndex: 2, yAxisIndex: 2,
        barWidth: '50%',
        itemStyle: { color: (p: any) => volColors[p.dataIndex] || '#999' },
      },
      {
        name: '买入点',
        type: 'scatter',
        data: buyScatter,
        xAxisIndex: 0, yAxisIndex: 0,
        symbol: 'triangle',
        symbolSize: 12,
        itemStyle: { color: '#e74c3c' },
        z: 6,
      },
      {
        name: '卖出点',
        type: 'scatter',
        data: sellScatter,
        xAxisIndex: 0, yAxisIndex: 0,
        symbol: 'triangle',
        symbolRotate: 180,
        symbolSize: 12,
        itemStyle: { color: '#27ae60' },
        z: 6,
      },
    ],
  })
}

async function start() {
  loading.value = true
  error.value = ''
  try {
    const s = await getRandomStock()
    if (s.code !== 200) throw new Error(s.message || '抽取股票失败')
    const k = await getTrainingKline(s.data.code, 250)
    if (k.code !== 200) throw new Error(k.message || '获取日K失败')

    stock.value = s.data
    kline.value = k.data
    sim = reactive(new TradeSimulator(DEFAULT_CAPITAL, undefined, true))
    revealCount.value = Math.min(INITIAL_REVEAL, k.data.dates.length)
    buyMarks.value = []
    sellMarks.value = []
    started.value = true
    finished.value = false
    msg.value = `已揭示 ${revealCount.value} 根K线，判断后操作：买入 / 卖出 / 下一日`
    nextTickChart()
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function nextTickChart() {
  requestAnimationFrame(renderChart)
}

function doBuy() {
  if (finished.value) return
  try {
    const rec = sim.buy(currentPrice.value, revealCount.value - 1)
    buyMarks.value.push(revealCount.value - 1)
    msg.value = `买入 ${rec.qty} 股 @ ${rec.price}`
    renderChart()
  } catch (e) {
    msg.value = (e as Error).message
  }
}

function doSell() {
  if (finished.value) return
  try {
    const rec = sim.sell(currentPrice.value, revealCount.value - 1)
    sellMarks.value.push(revealCount.value - 1)
    msg.value = `卖出 ${rec.qty} 股 @ ${rec.price}，盈亏 ${rec.profit}`
    renderChart()
  } catch (e) {
    msg.value = (e as Error).message
  }
}

async function nextDay() {
  if (finished.value) return
  if (revealCount.value >= totalDays.value) {
    await finish()
    return
  }
  revealCount.value++
  msg.value = `第 ${revealCount.value}/${totalDays.value} 天 @ ${currentPrice.value}`
  renderChart()
}

async function finish() {
  finished.value = true
  const finalAssets = sim.totalAssets(currentPrice.value)
  const pct = sim.returnPct(currentPrice.value)
  msg.value = `回放结束！收益率 ${pct}%`
  try {
    await saveTrainingRecord({
      mode: 'daily',
      stock_code: stock.value!.code,
      stock_name: stock.value!.name,
      start_date: kline.value!.dates[0],
      end_date: kline.value!.dates[totalDays.value - 1],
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

onMounted(() => {
  renderChart()
  window.addEventListener('resize', onResize)
})
onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  disposeChart()
})
function onResize() {
  chart?.resize()
}
</script>

<template>
  <div class="daily-replay">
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
          <span>当前价</span>
          <b class="mono">{{ currentPrice.toFixed(2) }}</b>
        </div>
        <div class="panel-row">
          <span>持仓</span>
          <b class="mono">{{ sim.qty }} 股</b>
        </div>
        <div class="panel-row">
          <span>成本</span>
          <b class="mono">{{ sim.avgCost.toFixed(2) }}</b>
        </div>
        <div class="panel-row">
          <span>现金</span>
          <b class="mono">{{ sim.cash.toFixed(2) }}</b>
        </div>
        <div class="panel-row">
          <span>收益率</span>
          <b class="mono" :class="retClass">{{ retPct.toFixed(2) }}%</b>
        </div>

        <div class="ops">
          <button class="btn-buy" :disabled="finished" @click="doBuy">买入</button>
          <button class="btn-sell" :disabled="finished" @click="doSell">卖出</button>
          <button class="btn-next" :disabled="finished" @click="nextDay">
            {{ revealCount >= totalDays ? '结算' : '下一日' }}
          </button>
        </div>
        <div class="hint">买入后当日不可卖出（T+1）；持有请直接点「下一日」。</div>

        <div v-if="sim.trades.length" class="trades">
          <div v-for="(t, i) in sim.trades" :key="i" class="trade-row">
            <span :class="t.side">{{ t.side === 'buy' ? '买' : '卖' }}</span>
            <span class="mono">{{ t.price.toFixed(2) }}</span>
            <span class="mono">{{ t.qty }}股</span>
            <span class="mono muted">{{ t.day + 1 }}日</span>
          </div>
        </div>
      </div>
    </div>

    <div v-else class="placeholder">随机股票 + 逐日回放，练买卖点判断与心态。</div>
  </div>
</template>

<style scoped>
.daily-replay {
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
  color: var(--color-danger);
  font-size: var(--text-sm);
  padding: var(--space-2) var(--space-3);
  background: var(--color-danger);
  border-radius: var(--radius-md);
  color: #fff;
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
  min-height: 360px;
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
.ops {
  display: flex;
  gap: var(--space-2);
  margin-top: var(--space-2);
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
.btn-next {
  background: var(--color-primary);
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
  max-height: 180px;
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
