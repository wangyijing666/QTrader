<script setup lang="ts">
/**
 * 极简 K 线图 — 模拟盘展开"简图"标签：只有 K 线 + 买卖点标记
 *
 * 比 BacktestChart（详情图，含指标面板/成交量，高 420px）矮（200px），
 * 便于同时展开多只股票快速浏览；买卖点标记沿用同契约
 * （回测大头针 B/S + 实盘钻石 source='live'）。
 */
import { ref, onMounted, onUnmounted, watch } from 'vue'
import * as echarts from 'echarts'
import type { KlineData } from '@/types'

const props = defineProps<{
  data: KlineData | null
  tradeMarks?: Array<{ date: string; signal: string; skipped?: boolean; reason?: string; source?: 'live' }>
}>()

const container = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null

function dispose() {
  if (chart) { chart.dispose(); chart = null }
}

function findIdx(date: string | number): number {
  if (!props.data) return -1
  const s = String(date)
  for (let i = 0; i < props.data.dates.length; i++) {
    if (String(props.data.dates[i]) === s) return i
  }
  return -1
}

function render() {
  if (!chart || !props.data) return
  chart.clear()
  const d = props.data
  if (d.close.length < 2) {
    chart.setOption({ title: { text: 'K线数据不足', left: 'center', top: 'center', textStyle: { fontSize: 12, color: '#ccc' } } })
    return
  }
  const dates = d.dates.map(t => String(t))
  const ohlc = d.open.map((o, i) => [o, d.close[i], d.low[i], d.high[i]])

  const series: any[] = [{
    name: '', type: 'candlestick', data: ohlc,
    itemStyle: { color: '#e74c3c', color0: '#27ae60', borderColor: '#e74c3c', borderColor0: '#27ae60' },
  }]

  // 买卖点（回测大头针红B/绿S，实盘钻石紫买/橙卖；同一天多个横向错开）
  const marks: any[] = []
  if (props.tradeMarks && props.tradeMarks.length > 0) {
    const countByDate = new Map<string, number>()
    for (const m of props.tradeMarks) {
      countByDate.set(m.date, (countByDate.get(m.date) || 0) + 1)
    }
    const idxByDate = new Map<string, number>()
    for (const m of props.tradeMarks) {
      const idx = findIdx(m.date)
      if (idx < 0) continue
      const isLive = m.source === 'live'
      const isSkipped = m.skipped === true
      const baseColor = isLive
        ? (m.signal === 'buy' ? '#8e44ad' : '#e67e22')
        : (m.signal === 'buy' ? '#e74c3c' : '#27ae60')
      const n = countByDate.get(m.date) || 1
      const k = idxByDate.get(m.date) || 0
      idxByDate.set(m.date, k + 1)
      const offsetX = n > 1 ? (k - (n - 1) / 2) * 12 : 0
      marks.push({
        value: [dates[idx], d.high[idx]],
        symbolOffset: [offsetX, 0],
        symbol: isLive ? 'diamond' : 'pin',
        symbolSize: isLive ? 12 : (isSkipped ? 16 : 24),
        itemStyle: isLive
          ? { color: baseColor, borderColor: '#fff', borderWidth: 1.5 }
          : (isSkipped
              ? { color: baseColor + '30', borderColor: baseColor, borderWidth: 1.5 }
              : { color: baseColor }),
        label: { show: true, formatter: m.signal === 'buy' ? 'B' : 'S',
                 color: isLive ? baseColor : (isSkipped ? baseColor : '#fff'),
                 fontSize: isLive ? 7 : (isSkipped ? 8 : 10), fontWeight: 'bold', position: 'inside' },
      })
    }
  }
  if (marks.length > 0) {
    series.push({
      name: '买卖点', type: 'scatter', data: marks,
      symbol: 'pin', symbolSize: 24,
      tooltip: {
        formatter: (p: any) => {
          const m = props.tradeMarks?.[p.dataIndex]
          if (!m) return ''
          const label = m.source === 'live'
            ? (m.signal === 'buy' ? '实盘买入成交' : '实盘卖出成交')
            : (m.signal === 'buy' ? '回测买入信号' : '回测卖出信号')
          return `<div style="font-size:12px;font-weight:600">${label}</div>${m.reason ? `<div style="font-size:11px;color:#666">${m.reason}</div>` : ''}`
        },
      },
      z: 10,
    })
  }

  chart.setOption({
    tooltip: { trigger: 'axis', axisPointer: { type: 'cross' } },
    grid: { left: '4%', right: '4%', top: 22, bottom: 34, containLabel: true },
    xAxis: {
      type: 'category', data: dates,
      axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false },
    },
    yAxis: {
      type: 'value', axisLabel: { fontSize: 9, color: '#999' },
      splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } }, scale: true,
    },
    dataZoom: [
      { type: 'inside', start: Math.max(0, 100 - Math.round(120 / d.close.length * 100)), end: 100 },
      { type: 'slider', bottom: 4, height: 16, borderColor: '#ddd', fillerColor: 'rgba(26,115,232,0.12)',
        start: Math.max(0, 100 - Math.round(120 / d.close.length * 100)), end: 100 },
    ],
    series,
  })
}

function onResize() {
  chart?.resize()
}

onMounted(() => {
  if (container.value) {
    chart = echarts.init(container.value)
    render()
  }
  window.addEventListener('resize', onResize)
})

onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  dispose()
})

watch(() => props.data, () => { if (chart) render() }, { deep: true })
watch(() => props.tradeMarks, () => { if (chart) render() }, { deep: true })
</script>

<template>
  <div ref="container" class="simple-kline"></div>
</template>

<style scoped>
.simple-kline { width: 100%; height: 200px; }
</style>
