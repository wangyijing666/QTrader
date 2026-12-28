<script setup lang="ts">
/**
 * K 线图组件
 * - K线 + 成交量 + 可切换技术指标 (MA/BOLL/MACD/RSI)
 * - 当数据来自 MySQL 兜底（stale=true）时显示历史数据提示
 */
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import * as echarts from 'echarts'
import type { KlineData } from '@/types'
import type { Indicator } from '@/stores/market'
// 指标计算统一走 utils/indicators（P2-5：消除 5 处重复实现）
import { calcMA, calcBOLL, calcMACD, calcRSI, calcBIAS, calcROC } from '@/utils/indicators'

const props = defineProps<{
  data: KlineData | null
  indicator: Indicator
  /** 持仓展开区使用紧凑布局及原位刷新。 */
  compact?: boolean
  costPrice?: number
  floatVolume?: number    // 流通股本（股），用于计算换手率
  navData?: Array<{ date: string; total: number }>  // 资金曲线（回测结果）
  tradeMarks?: Array<{ date: string; signal: string; price?: number }>  // 有效买卖点
}>()

// 是否显示历史数据提示（QMT 兜底时 stale=true）
const showStaleBadge = computed(() => props.data?.stale === true)
const staleDate = computed(() => {
  if (!props.data?.as_of) return ''
  // as_of 格式 "20260926" -> "2026-09-26"
  const d = props.data.as_of
  if (d.length === 8) {
    return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  }
  return props.data.as_of
})

const container = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null
let resizeObserver: ResizeObserver | undefined

function dispose() {
  if (chart) {
    chart.dispose()
    chart = null
  }
}

// 信号选项生成
const indicatorOption = computed(() => {
  if (!props.data) return null



  if (props.indicator === 'ma') {
    return [
      { name: 'MA5', type: 'line', data: calcMA(props.data.close, 5), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#f39c12' } },
      { name: 'MA10', type: 'line', data: calcMA(props.data.close, 10), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#3498db' } },
      { name: 'MA20', type: 'line', data: calcMA(props.data.close, 20), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#9b59b6' } },
      { name: 'MA60', type: 'line', data: calcMA(props.data.close, 60), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#1abc9c' } },
    ]
  }

  if (props.indicator === 'boll') {
    const boll = calcBOLL(props.data.close)
    return [
      { name: 'BOLL_UPPER', type: 'line', data: boll.upper, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' } },
      { name: 'BOLL_MID', type: 'line', data: boll.mid, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' } },
      { name: 'BOLL_LOWER', type: 'line', data: boll.lower, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#27ae60' } },
    ]
  }

  // MACD 和 RSI 使用单独的下方 grid
  return []
})

const showLowerGrid = computed(() => props.indicator === 'macd' || props.indicator === 'rsi' || props.indicator === 'bias' || props.indicator === 'roc')

function render() {
  if (!chart || !props.data) return
  if (!props.compact) chart.clear()  // 详情页切换指标时清除旧图
  const d = props.data
  if (d.close.length < 2) {
    chart.clear()
    chart.setOption({ title: { text: 'K线数据不足', left: 'center', top: 'center', textStyle: { fontSize: 13, color: '#ccc' } } })
    return
  }

  const dates = d.dates.map(t => String(t))
  const volColors = d.close.map((c, i) => c >= (d.open[i] || c) ? '#e74c3c' : '#27ae60')

  // K线数据: [open, close, low, high]
  const ohlc = d.open.map((o, i) => [o, d.close[i], d.low[i], d.high[i]])

  // 基础选项
  const baseSeries: any[] = [
    {
      name: '', type: 'candlestick', data: ohlc,
      xAxisIndex: 0, yAxisIndex: 0,
      itemStyle: { color: '#e74c3c', color0: '#27ae60', borderColor: '#e74c3c', borderColor0: '#27ae60' },
    },
    {
      name: '', type: 'bar', data: d.volume,
      xAxisIndex: showLowerGrid.value ? 2 : 1,
      yAxisIndex: showLowerGrid.value ? 2 : 1,
      itemStyle: { color: (p: any) => volColors[p.dataIndex] || '#999' },
      barWidth: '50%',
    },
  ]

  // 成本价标记线
  if (props.costPrice) {
    baseSeries.push({
      type: 'line', data: d.close.map(() => props.costPrice),
      symbol: 'none', lineStyle: { color: '#f39c12', width: 1, type: 'dashed' },
      name: '',
    })
  }

  // 资金曲线叠加（回测结果归一化到股价尺度）
  if (props.navData && props.navData.length > 1) {
    const navMap = new Map(props.navData.map((n: any) => [n.date, n.total]))
    const firstClose = d.close[0]
    const firstNav = props.navData[0].total
    const scale = firstClose / firstNav
    const navLine = d.dates.map((date: string) => {
      const v = navMap.get(date)
      return v != null ? +(v * scale).toFixed(2) : null
    })
    baseSeries.push({
      name: '资金', type: 'line', data: navLine,
      smooth: true, symbol: 'none',
      lineStyle: { color: '#e74c3c', width: 1.5 },
      xAxisIndex: 0, yAxisIndex: 0,
    })
  }

  // 买卖点标记（有效交易）
  if (props.tradeMarks && props.tradeMarks.length > 0) {
    const dateSet = new Set(d.dates)
    const marks = props.tradeMarks
      .filter((m: any) => dateSet.has(m.date))
      .map((m: any) => {
        const idx = d.dates.indexOf(m.date)
        // 带 price 的标记（模拟盘成交流水）落在实际成交价上，用圆点以免遮挡 K 线；
        // 不带 price 的沿用 pin 落在当日最高价（回测买卖点原行为）
        const atPrice = typeof m.price === 'number' && m.price > 0
        return {
          coord: [d.dates[idx], atPrice ? m.price : d.high[idx]],
          symbol: atPrice ? 'circle' : 'pin',
          symbolSize: atPrice ? 18 : 28,
          itemStyle: { color: m.signal === 'buy' ? '#e74c3c' : '#27ae60' },
          label: { show: true, formatter: m.signal === 'buy' ? 'B' : 'S', color: '#fff', fontSize: 10, fontWeight: 'bold', position: 'inside' },
        }
      })
    if (marks.length > 0) {
      baseSeries[0].markPoint = { data: marks, symbol: 'pin', symbolSize: 28 }
    }
  }

  // 技术指标叠加
  if (props.indicator === 'ma' || props.indicator === 'boll') {
    const indSeries = indicatorOption.value || []
    baseSeries.push(...indSeries)
  }

  // MACD 或 RSI 指标（独立 grid）
  let lowerSeries: any[] = []
  if (props.indicator === 'macd') {
    const macd = calcMACD(d.close)
    lowerSeries = [
      { name: 'DIF', type: 'line', data: macd.dif, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#3498db' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: 'DEA', type: 'line', data: macd.dea, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#f39c12' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: 'MACD', type: 'bar', data: macd.macd, xAxisIndex: 1, yAxisIndex: 1, barWidth: '50%', itemStyle: { color: (p: any) => p.value >= 0 ? '#e74c3c' : '#27ae60' } },
    ]
  } else if (props.indicator === 'rsi') {
    const rsi = calcRSI(d.close)
    lowerSeries = [
      { name: 'RSI(14)', type: 'line', data: rsi, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '超买(70)', type: 'line', data: rsi.map(() => 70), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '超卖(30)', type: 'line', data: rsi.map(() => 30), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
    ]
  } else if (props.indicator === 'bias') {
    const bias = calcBIAS(d.close)
    lowerSeries = [
      { name: 'BIAS(20)', type: 'line', data: bias, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '超买(3%)', type: 'line', data: bias.map(() => 3), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '超卖(-6%)', type: 'line', data: bias.map(() => -6), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '0', type: 'line', data: bias.map(() => 0), symbol: 'none', lineStyle: { width: 1, color: '#888', type: 'dotted' }, xAxisIndex: 1, yAxisIndex: 1 },
    ]
  } else if (props.indicator === 'roc') {
    const rocData = calcROC(d.close)
    lowerSeries = [
      { name: 'ROC(20)', type: 'line', data: rocData, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '买入(5%)', type: 'line', data: rocData.map(() => 5), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '卖出(-5%)', type: 'line', data: rocData.map(() => -5), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '0', type: 'line', data: rocData.map(() => 0), symbol: 'none', lineStyle: { width: 1, color: '#888', type: 'dotted' }, xAxisIndex: 1, yAxisIndex: 1 },
    ]
  }

  const hasLower = lowerSeries.length > 0

  // 底部 grid 高度（px）
  const VOL_H = props.compact ? 56 : 80
  const IND_H = 70
  const SLIDER_HEIGHT = 22
  const sliderBottom = 4

  // 底部总空间 = slider高度 + 留白
  const BOTTOM_SPACE = SLIDER_HEIGHT + sliderBottom + 16

  const grids: any[] = [{
    left: '6%', right: '6%', top: 32,
    bottom: (hasLower ? VOL_H + IND_H : VOL_H) + BOTTOM_SPACE,
  }]
  const xAxes: any[] = [
    { type: 'category', data: dates, gridIndex: 0, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false } },
  ]
  const yAxes: any[] = [
    { type: 'value', gridIndex: 0, axisLabel: { fontSize: 10 }, splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } }, scale: true },
  ]

  if (hasLower) {
    grids.push({
      left: '6%', right: '6%',
      bottom: BOTTOM_SPACE + VOL_H, height: IND_H,
    })
    xAxes.push(
      { type: 'category', data: dates, gridIndex: 1, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false } },
    )
    yAxes.push(
      { type: 'value', gridIndex: 1, axisLabel: { fontSize: 10 }, splitLine: { show: false }, scale: true },
    )

    // 成交量 grid (放在最底层，显示横坐标标签)
    grids.push({
      left: '6%', right: '6%',
      bottom: BOTTOM_SPACE, height: VOL_H,
    })
    xAxes.push(
      { type: 'category', data: dates, gridIndex: 2, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: true, fontSize: 10, color: '#999' } },
    )
    yAxes.push(
      { type: 'value', gridIndex: 2, axisLabel: { fontSize: 10, show: false }, splitLine: { show: false } },
    )
  } else {
    // 成交量放在下方，显示横坐标标签
    grids.push({
      left: '6%', right: '6%',
      bottom: BOTTOM_SPACE, height: VOL_H,
    })
    xAxes.push(
      { type: 'category', data: dates, gridIndex: 1, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: true, fontSize: 10, color: '#999' } },
    )
    yAxes.push(
      { type: 'value', gridIndex: 1, axisLabel: { fontSize: 10, show: false }, splitLine: { show: false } },
    )
  }

  chart.setOption({
    animation: !props.compact,
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
      formatter: function(params: any[]) {
        const kline = params.find((p: any) => p.seriesName === '')
        if (kline) {
          const date = kline.axisValue || ''
          const i = kline.dataIndex
          if (i >= 0 && i < d.open.length) {
            const o = d.open[i], c = d.close[i]
            const h = d.high[i], l = d.low[i]
            const v = d.volume[i], a = (d.amount || [])[i] || 0
            // 涨跌额 / 涨跌幅（与上一日收盘比较）
            const preClose = i > 0 ? d.close[i - 1] : o
            const change = c - preClose
            const changePct = preClose ? (change / preClose * 100) : 0
            // 换手率
            const floatVol = props.floatVolume || 0
            const turnoverRate = floatVol > 0 ? (v / floatVol * 100) : 0
            // 格式化
            const fmtAmt = (x: number) => x >= 1e8 ? (x / 1e8).toFixed(2) + '亿'
              : x >= 1e4 ? (x / 1e4).toFixed(0) + '万' : x.toFixed(0)
            const fmtVol = (x: number) => x >= 1e8 ? (x / 1e8).toFixed(2) + '亿股'
              : x >= 1e4 ? (x / 1e4).toFixed(0) + '万股' : x + '股'
            return `<div style="font-size:12px;font-weight:600">${date}</div>
              <div>开盘价: <b>${o.toFixed(2)}</b>　最高价: <b>${h.toFixed(2)}</b></div>
              <div>收盘价: <b>${c.toFixed(2)}</b>　最低价: <b>${l.toFixed(2)}</b></div>
              <div>涨跌额: <b style="color:${change>=0?'#e74c3c':'#27ae60'}">${change>=0?'+':''}${change.toFixed(2)}</b>　涨跌幅: <b style="color:${changePct>=0?'#e74c3c':'#27ae60'}">${changePct>=0?'+':''}${changePct.toFixed(2)}%</b></div>
              <div>成交量: ${fmtVol(v)}　成交额: ${fmtAmt(a)}</div>
              ${floatVol > 0 ? `<div>换手率: <b>${turnoverRate.toFixed(2)}%</b></div>` : ''}`
          }
        }
        // 默认模式：显示技术指标值
        return params.map((p: any) => {
          const v = typeof p.value === 'number' ? p.value.toFixed(2) : p.value
          return `${p.marker} ${p.seriesName}: ${v}`
        }).join('<br/>')
      },
    },
    legend: {
      top: 4, left: 'center', itemWidth: 18, itemHeight: 10,
      textStyle: { fontSize: 11 },
      selectedMode: 'multiple',
    },
    grid: grids,
    xAxis: xAxes,
    yAxis: yAxes,
    dataZoom: [
      { type: 'inside', xAxisIndex: hasLower ? [0, 1, 2] : [0, 1], start: Math.max(0, 100 - Math.round(120 / d.close.length * 100)), end: 100 },
      { type: 'slider', xAxisIndex: hasLower ? [0, 1, 2] : [0, 1], bottom: sliderBottom, height: SLIDER_HEIGHT, borderColor: '#ddd', fillerColor: 'rgba(26,115,232,0.12)',
        start: Math.max(0, 100 - Math.round(120 / d.close.length * 100)), end: 100 },
    ],
    series: [...baseSeries, ...lowerSeries],
  }, props.compact ? { replaceMerge: ['series', 'grid', 'xAxis', 'yAxis'] } : undefined)
}

function onResize() {
  chart?.resize()
}

onMounted(() => {
  if (container.value) {
    chart = echarts.init(container.value)
    render()
    if (props.compact) {
      resizeObserver = new ResizeObserver(onResize)
      resizeObserver.observe(container.value)
    }
  }
  window.addEventListener('resize', onResize)
})

onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  resizeObserver?.disconnect()
  dispose()
})

watch(() => props.data, () => { if (chart) render() }, { deep: true })
watch(() => props.indicator, () => { if (chart) render() })
watch(() => props.navData, () => { if (chart) render() }, { deep: true })
watch(() => props.tradeMarks, () => { if (chart) render() }, { deep: true })
</script>

<template>
  <div class="kline-wrapper" :class="{ compact }">
    <div v-if="showStaleBadge" class="stale-badge">
      历史数据（截至 {{ staleDate }}）
      <template v-if="data?.aggregation === 'daily'"> · 由日 K 聚合</template>
      <template v-if="data?.partial_dates?.length"> · {{ data.partial_dates.length }} 根为部分周期</template>
    </div>
    <div ref="container" class="chart-container"></div>
  </div>
</template>

<style scoped>
.kline-wrapper {
  position: relative;
  width: 100%;
}
.stale-badge {
  position: absolute;
  top: 8px;
  right: 60px;
  z-index: 10;
  padding: 4px 10px;
  background: linear-gradient(135deg, #f39c12 0%, #e67e22 100%);
  color: #fff;
  font-size: 12px;
  font-weight: 500;
  border-radius: 4px;
  box-shadow: 0 2px 6px rgba(243, 156, 18, 0.4);
  pointer-events: none;
}
.chart-container {
  width: 100%;
  height: 420px;
}
.compact .chart-container { height: 320px; }
.compact .stale-badge {
  position: static;
  width: fit-content;
  max-width: 100%;
  margin-bottom: 4px;
  padding: 3px 6px;
  color: var(--color-text-secondary);
  background: var(--color-surface-hover);
  border: 1px solid var(--color-border);
  box-shadow: none;
}
</style>
