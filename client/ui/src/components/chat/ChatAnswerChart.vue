<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId, watch } from 'vue'
import * as echarts from 'echarts'
import type { ChatChart } from '@/types'

const props = defineProps<{ chart?: ChatChart | null }>()
const chartData = computed(() => props.chart?.labels.length && props.chart.series.length ? props.chart : null)
const canvas = ref<HTMLDivElement>()
const selected = ref(Math.max(0, (props.chart?.labels.length ?? 0) - 1))
const captionId = useId()
const tradingDate = /^\d{4}-\d{2}-\d{2}$/
const colors = ['#1d5bad', '#93550a', '#7151a1']
const height = computed(() => chartData.value?.type === 'line' ? 182
  : Math.max(125, (chartData.value?.labels.length ?? 0) * 36 + 36))
let plot: echarts.ECharts | undefined
let observer: ResizeObserver | undefined

/** 数值由当轮数据给出。百分比有符号，空值保留为缺失。 */
function format(value: number | null | undefined, unit: string): string {
  if (value == null || !Number.isFinite(value)) return '暂无数据'
  if (unit === '%') return (value > 0 ? '+' : '') + value.toFixed(2) + '%'
  return value.toLocaleString('zh-CN', { maximumFractionDigits: 4 }) + ' ' + unit
}

function readSeries(item: ChatChart['series'][number], index: number, unit: string): string {
  const value = format(item.values[index], unit)
  return item.prices?.[index] != null ? format(item.prices[index], item.price_unit ?? '') + ' · ' + value : value
}

function lineOptions(data: ChatChart): echarts.EChartsOption {
  return {
    color: colors,
    grid: { left: 8, right: 24, top: 12, bottom: 8, containLabel: true },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: data.labels,
      axisLabel: {
        hideOverlap: true, showMaxLabel: true, interval: Math.max(0, Math.ceil(data.labels.length / 5) - 1),
        formatter: (value: string) => tradingDate.test(value) ? value.slice(5) : value,
      },
      axisTick: { show: false },
    },
    yAxis: { type: 'value', scale: true, splitNumber: 4,
      axisLabel: { formatter: data.unit === '%' ? '{value}%' : '{value}' },
      splitLine: { lineStyle: { color: '#e8edf4' } },
    },
    tooltip: {
      trigger: 'axis', triggerOn: 'mousemove|click|mousewheel', confine: true, renderMode: 'richText',
      formatter: (params) => {
        const index = Array.isArray(params) ? params[0]?.dataIndex : params.dataIndex
        return index === undefined ? '' : [
          data.labels[index], ...data.series.map(item => item.name + '  ' + readSeries(item, index, data.unit)),
        ].join('\n')
      },
    },
    series: data.series.map(item => ({
      name: item.name, type: 'line', data: item.values, connectNulls: false,
      showSymbol: data.labels.length <= 18, symbolSize: 5, lineStyle: { width: 2 },
    })),
  }
}

function barOptions(data: ChatChart): echarts.EChartsOption {
  const values = data.series[0].values
  const bound = Math.max(1, ...values.map(value => Math.abs(value ?? 0))) * 1.36
  return {
    grid: { left: 6, right: 14, top: 8, bottom: 5, containLabel: true },
    xAxis: { type: 'value', min: -bound, max: bound, axisLabel: { show: false },
      splitLine: { show: false } },
    yAxis: { type: 'category', data: data.labels, inverse: true, axisLine: { show: false }, axisTick: { show: false },
      axisLabel: { width: 85, overflow: 'truncate' } },
    series: [{
      type: 'bar', barMaxWidth: 14,
      data: values.map(value => ({ value, itemStyle: { color: (value ?? 0) < 0 ? '#16734d' : '#ac352c' },
        label: { show: value != null, position: (value ?? 0) < 0 ? 'left' : 'right', color: '#233447',
          formatter: format(value, data.unit) } })),
    }],
  }
}

function dispose() {
  observer?.disconnect()
  observer = undefined
  plot?.dispose()
  plot = undefined
}

watch([chartData, canvas], ([data, element]) => {
  if (!data || !element) {
    dispose()
    return
  }
  if (plot?.getDom() !== element) dispose()
  if (!plot) {
    plot = echarts.init(element)
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => plot?.resize({ silent: true }))
      observer.observe(element)
    }
    plot.on('updateAxisPointer', (event: unknown) => {
      const pointer = event as { axesInfo?: Array<{ axisDim: string; value: unknown }> }
      const point = pointer.axesInfo?.find(axis => axis.axisDim === 'x')?.value
      const current = chartData.value
      if (current?.type === 'line' && typeof point === 'number' && current.labels[point]) selected.value = point
    })
  }
  selected.value = data.labels.length - 1
  plot.setOption({ animation: false, ...(data.type === 'line' ? lineOptions(data) : barOptions(data)) }, true)
}, { flush: 'post' })

function showSelectedPoint() {
  plot?.dispatchAction({ type: 'showTip', seriesIndex: 0, dataIndex: selected.value })
}

onBeforeUnmount(dispose)
</script>

<template>
  <figure v-if="chartData" class="chat-chart" :aria-labelledby="captionId">
    <figcaption :id="captionId">
      <strong>{{ chartData.title }}</strong>
      <span>{{ chartData.date }} · {{ chartData.basis }}</span>
    </figcaption>
    <div ref="canvas" class="chart-canvas" :style="{ height: height + 'px' }" aria-hidden="true" />
    <div v-if="chartData.type === 'line'" class="chart-values">
      <select v-model.number="selected" :aria-label="tradingDate.test(chartData.labels[0]) ? '选择交易日' : '选择分时时刻'"
        @change="showSelectedPoint">
        <option v-for="(label, index) in chartData.labels" :key="label" :value="index">{{ label }}</option>
      </select>
      <ul>
        <li v-for="(item, index) in chartData.series" :key="item.name">
          <span class="chart-key" :style="{ backgroundColor: colors[index] }" aria-hidden="true" />
          <span>{{ item.name }}</span>
          <strong>{{ readSeries(item, selected, chartData.unit) }}</strong>
        </li>
      </ul>
    </div>
    <ul v-else class="visually-hidden">
      <li v-for="(label, index) in chartData.labels" :key="label">
        {{ label }} {{ format(chartData.series[0].values[index], chartData.unit) }}
      </li>
    </ul>
  </figure>
</template>

<style scoped>
.chat-chart {
  margin: var(--space-3) 0;
  padding: var(--space-2) 0;
  border-block: 1px solid var(--color-border-light);
  min-inline-size: 0;
}
figcaption {
  display: grid;
  gap: 2px;
  color: var(--color-text);
  font-size: var(--text-sm);
}
figcaption span { color: var(--color-text-tertiary); }
.chart-canvas { inline-size: 100%; touch-action: pan-y; }
.chart-values { display: flex; gap: var(--space-2); align-items: start; font-size: var(--text-xs); }
.chart-values select {
  flex: none;
  min-block-size: 28px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  background: var(--color-surface);
  font: inherit;
  font-variant-numeric: tabular-nums;
}
.chart-values select:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.chart-values ul { margin: 0; padding: 3px 0 0; min-inline-size: 0; list-style: none; }
.chart-values li { display: flex; align-items: baseline; flex-wrap: wrap; gap: var(--space-1); }
.chart-values strong { font-variant-numeric: tabular-nums; }
.chart-key { width: 8px; height: 2px; flex: none; align-self: center; }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
</style>
