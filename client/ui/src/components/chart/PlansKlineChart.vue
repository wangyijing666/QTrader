<script setup lang="ts">
/**
 * PlansKlineChart - 交易计划K线图组件（标注止盈/止损/加仓价格）
 *
 * 从 PlansPage 内联 echarts 代码提取，消除 80+ 行重复逻辑。
 * 同时将原始 fetch 换成 @/api/market 的 getKline（项目约定）。
 */
import { ref, watch, onMounted, onUnmounted, nextTick } from 'vue'
import * as echarts from 'echarts'
import { getKline } from '@/api/market'
import type { PlanPreview } from '@/types'
// MA 统一走 utils/indicators（P2-5）：不再对 MA 值做 toFixed(2) 四舍五入
import { calcMA } from '@/utils/indicators'

const props = defineProps<{
  /** 股票代码 */
  code: string
  /** 交易计划明细（含 take_profit / stop_loss / add_plan） */
  planDetail: PlanPreview['plan'] | null
}>()

const chartEl = ref<HTMLElement | null>(null)
let chartInstance: echarts.ECharts | null = null
// ── 工具函数 ──

function extractPrices(plan: PlanPreview['plan']) {
  const extract = (items: NonNullable<PlanPreview['plan']>['take_profit']): number[] =>
    plan?.conditions_version === 1
      ? (items || []).filter(item => item.kind === 'price_threshold' && item.price)
        .map(item => Number(item.price))
      : []
  return {
    takeProfit: extract(plan?.take_profit || []),
    stopLoss: extract(plan?.stop_loss || []),
    addPlan: extract(plan?.add_plan || []),
  }
}

function fmt(v: number) {
  return parseFloat(v.toFixed(2))
}

// ── 渲染 ──

async function render() {
  if (!props.code || !props.planDetail) return
  try {
    const resp = await getKline(props.code, 120) as any
    // API 返回 {code, dates, close, open, ...} 对象，drawChart 需要数组格式
    const data = resp?.data || resp
    if (!data?.dates?.length) return
    await nextTick()
    drawChart(data, props.planDetail)
  } catch { /* ignore */ }
}

function drawChart(data: any, plan: PlanPreview['plan']) {
  if (!chartEl.value) return
  chartInstance?.dispose()
  chartInstance = echarts.init(chartEl.value)

  // KlineData 格式: {dates: [], close: [], open: [], high: [], low: []}
  const dates = data.dates || []
  const closes = data.close || []
  const opens = data.open || []
  const highs = data.high || []
  const lows = data.low || []

  const candleData = dates.map((_: any, i: number) => [
    fmt(opens[i]), fmt(closes[i]), fmt(lows[i]), fmt(highs[i]),
  ])
  const ma20 = calcMA(closes, 20)
  const ma60 = calcMA(closes, 60)
  const prices = extractPrices(plan)

  const markLines: any[] = []
  prices.takeProfit.forEach((p) => {
    markLines.push({
      yAxis: p,
      label: { show: false },
      lineStyle: { color: '#27ae60', type: 'dashed', width: 1.2 },
    })
  })
  prices.stopLoss.forEach((p) => {
    markLines.push({
      yAxis: p,
      label: { show: false },
      lineStyle: { color: '#e74c3c', type: 'dotted', width: 1.2 },
    })
  })
  prices.addPlan.forEach((p) => {
    markLines.push({
      yAxis: p,
      label: { show: false },
      lineStyle: { color: '#f39c12', type: 'dashed', width: 1 },
    })
  })

  chartInstance.setOption({
    title: { text: `K线图 · ${props.code}`, left: 'center', textStyle: { fontSize: 13 } },
    tooltip: { trigger: 'axis', axisPointer: { type: 'cross' } },
    legend: { data: ['K线', 'MA20', 'MA60'], top: 30, left: 'center' },
    grid: { left: '8%', right: '5%', bottom: '20%' },
    xAxis: {
      type: 'category',
      data: dates,
      axisLabel: {
        rotate: 45, fontSize: 10, interval: 4,
        formatter: (v: string) =>
          v.length === 8 ? `${v.slice(0, 4)}-${v.slice(4, 6)}-${v.slice(6, 8)}` : v,
      },
    },
    yAxis: { type: 'value', scale: true },
    dataZoom: [
      { type: 'inside', start: 50, end: 100 },
      { type: 'slider', start: 50, end: 100 },
    ],
    series: [
      {
        name: 'K线', type: 'candlestick', data: candleData,
        itemStyle: {
          color: '#ef5350', color0: '#26a69a',
          borderColor: '#ef5350', borderColor0: '#26a69a',
        },
        markLine: {
          symbol: 'none', data: markLines,
          label: {
            show: true, fontSize: 11, color: '#333',
            backgroundColor: 'rgba(255,255,255,0.8)',
            padding: [2, 4], borderRadius: 2,
          },
        },
      },
      { name: 'MA20', type: 'line', data: ma20, smooth: true, symbol: 'none', lineStyle: { color: '#ff9800' } },
      { name: 'MA60', type: 'line', data: ma60, smooth: true, symbol: 'none', lineStyle: { color: '#2196f3' } },
    ],
  })
}

// ── 响应式触发 ──
//
// 修复（2026-09-24）：此前只有 watch 且**没有 immediate** —— 计划页的 K 线卡片是
// `v-if="planDetail"`，组件正是在"数据到位"那一刻才被创建，props 在挂载时就已存在，
// 于是 watch 注册后**永远不会触发**：实测默认进入 **0 次** `/kline` 请求、图形空白，
// 侧边栏切走再切回时因为 `planDetail` 换了对象引用才画出来（用户报的"需要切换才能显示"）。
// 首次绘制改由 onMounted 负责（此时 DOM 一定就绪），watch 只负责后续 props 变化。

let resizeObserver: ResizeObserver | null = null

/** 容器尺寸变化时重绘（同屏 AI 面板开合会改变主区宽度，echarts 不会自动跟随） */
function observeResize() {
  if (typeof ResizeObserver === 'undefined' || !chartEl.value) return
  resizeObserver = new ResizeObserver(() => chartInstance?.resize())
  resizeObserver.observe(chartEl.value)
}

onMounted(() => {
  if (props.code && props.planDetail) render()
  observeResize()
})

watch(
  () => [props.code, props.planDetail],
  async ([code, plan]) => {
    if (code && plan) {
      await render()
    }
  },
  { flush: 'post' },
)

onUnmounted(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  chartInstance?.dispose()
})
</script>

<template>
  <div class="plans-kline-chart">
    <div ref="chartEl" class="kline-container"></div>
  </div>
</template>

<style scoped>
.plans-kline-chart { width: 100%; }
.kline-container { height: 400px; width: 100%; }
</style>
