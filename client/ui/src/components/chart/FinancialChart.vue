<script setup lang="ts">
/**
 * 财务趋势图组件（§6.5）— 营收/净利润混合图
 * - 柱状图 = 营收(亿元，蓝)，折线 = 净利润(亿元，橙)
 * - 双 Y 轴：左营收(亿)、右净利润(亿)
 * - X 轴下方标注营收同比涨跌幅（正红负绿，无同比显示 --）
 * - 悬浮 tooltip 展示报告期 / 营收 / 净利润及各自同比
 */
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import * as echarts from 'echarts'
import type { FinancialData } from '@/types'
import { buildTrend } from '@/utils/financial'

const props = defineProps<{
  data: FinancialData[]   // 倒序（最新在前），组件内部转升序
}>()

const container = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null

const trend = computed(() => buildTrend(props.data))
const hasData = computed(() => trend.value.length >= 2)

function render() {
  if (!container.value) return
  if (!chart) chart = echarts.init(container.value, undefined, { renderer: 'canvas' })

  if (!hasData.value) {
    chart.setOption({
      title: {
        text: '财务趋势数据不足',
        left: 'center', top: 'center',
        textStyle: { fontSize: 13, color: '#ccc', fontWeight: 400 },
      },
    })
    return
  }

  const labels = trend.value.map(t => t.label)
  const revenues = trend.value.map(t => t.revenue)
  const netProfits = trend.value.map(t => t.netProfit)

  // 同比涨跌幅颜色：正红负绿，无同比灰
  const yoyText = (v: number | null): string => {
    if (v == null) return '--'
    return (v >= 0 ? '+' : '') + v.toFixed(1) + '%'
  }
  const yoyColor = (v: number | null): string => {
    if (v == null) return 'na'
    return v >= 0 ? 'up' : 'down'
  }

  chart.setOption({
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'rgba(255,255,255,0.97)',
      borderColor: '#eee',
      textStyle: { color: '#333', fontSize: 12 },
      formatter: (params: any) => {
        const p = Array.isArray(params) ? params[0] : params
        const t = trend.value[p?.dataIndex]
        if (!t) return ''
        const colored = (v: number | null) => {
          if (v == null) return '<span style="color:#999">--</span>'
          const c = v >= 0 ? '#e02020' : '#0a8f3c'
          return `<span style="color:${c}">${v >= 0 ? '+' : ''}${v.toFixed(1)}%</span>`
        }
        const yi = (v: number | null) => (v == null ? '--' : v.toFixed(2) + '亿')
        return [
          `<div style="font-weight:600;margin-bottom:4px">${t.label}</div>`,
          `营收: ${yi(t.revenue)} ${colored(t.revenueYoy)}`,
          `净利润: ${yi(t.netProfit)} ${colored(t.netProfitYoy)}`,
        ].join('<br>')
      },
    },
    legend: {
      top: 0,
      left: 'center',
      itemWidth: 14,
      itemHeight: 10,
      data: ['营收(亿)', '净利润(亿)'],
      textStyle: { fontSize: 12, color: '#666' },
    },
    grid: { top: 36, left: 8, right: 8, bottom: 8, containLabel: true },
    xAxis: {
      type: 'category',
      data: labels,
      axisTick: { alignWithLabel: true },
      axisLine: { lineStyle: { color: '#e5e5e5' } },
      axisLabel: {
        interval: 0,
        // 两行：第一行报告期名，第二行营收同比涨跌幅（正红负绿）
        formatter: (value: string, index: number) => {
          const yoy = trend.value[index]?.revenueYoy ?? null
          return `{p|${value}}\n{${yoyColor(yoy)}|${yoyText(yoy)}}`
        },
        rich: {
          p: { fontSize: 11, color: '#666', lineHeight: 16 },
          up: { fontSize: 10, color: '#e02020', lineHeight: 13 },
          down: { fontSize: 10, color: '#0a8f3c', lineHeight: 13 },
          na: { fontSize: 10, color: '#bbb', lineHeight: 13 },
        },
      },
    },
    yAxis: [
      {
        type: 'value',
        name: '营收(亿)',
        nameTextStyle: { fontSize: 11, color: '#999' },
        axisLabel: { fontSize: 10, color: '#999' },
        splitLine: { lineStyle: { color: '#f0f0f0' } },
      },
      {
        type: 'value',
        name: '净利润(亿)',
        nameTextStyle: { fontSize: 11, color: '#999' },
        axisLabel: { fontSize: 10, color: '#999' },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '营收(亿)',
        type: 'bar',
        data: revenues,
        barWidth: '40%',
        itemStyle: { color: '#4e8ff7', borderRadius: [3, 3, 0, 0] },
      },
      {
        name: '净利润(亿)',
        type: 'line',
        yAxisIndex: 1,
        data: netProfits,
        symbol: 'circle',
        symbolSize: 6,
        smooth: true,
        itemStyle: { color: '#f39c12' },
        lineStyle: { color: '#f39c12', width: 2 },
      },
    ],
  }, true)
}

watch(() => props.data, render, { deep: true })

function dispose() {
  if (chart) { chart.dispose(); chart = null }
}

function onResize() {
  chart?.resize()
}

onMounted(() => {
  render()
  window.addEventListener('resize', onResize)
})

onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  dispose()
})
</script>

<template>
  <div class="fin-chart">
    <div ref="container" class="fin-chart-body" :class="{ hidden: !hasData }"></div>
  </div>
</template>

<style scoped>
.fin-chart {
  width: 100%;
}
.fin-chart-body {
  width: 100%;
  height: 240px;
}
.fin-chart-body.hidden {
  display: none;
}
</style>
