<script setup lang="ts">
/** 趋势折线（ECharts）；空数据只显示占位，不初始化图表 */
import * as echarts from 'echarts'
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { TimeseriesPoint } from '@/api/metrics'

const props = defineProps<{
  points: TimeseriesPoint[]
  valueKey?: 'count' | 'p95' | 'sum'
  unit?: string
  label?: string
}>()

const el = ref<HTMLDivElement | null>(null)
let chart: echarts.ECharts | null = null

function valueOf(point: TimeseriesPoint): number {
  const key = props.valueKey || 'count'
  const raw = point[key]
  return raw === null || raw === undefined ? 0 : Number(raw)
}

function render() {
  if (!el.value || props.points.length === 0) {
    chart?.clear()
    return
  }
  try {
    if (!chart) chart = echarts.init(el.value)
    chart.setOption({
      grid: { left: 48, right: 16, top: 16, bottom: 28 },
      tooltip: {
        trigger: 'axis',
        valueFormatter: (value: unknown) =>
          `${Number(value).toFixed(3)}${props.unit || ''}`,
      },
      xAxis: {
        type: 'category',
        boundaryGap: false,
        data: props.points.map((p) => (p.ts_iso || '').slice(5, 16)),
        axisLabel: { fontSize: 11, color: '#8a8f99' },
        axisLine: { lineStyle: { color: '#dcdfe6' } },
      },
      yAxis: {
        type: 'value',
        axisLabel: { fontSize: 11, color: '#8a8f99' },
        splitLine: { lineStyle: { color: '#eef0f4' } },
      },
      series: [{
        name: props.label || '值',
        type: 'line',
        smooth: true,
        showSymbol: false,
        data: props.points.map(valueOf),
        lineStyle: { width: 2, color: '#4f7cff' },
        areaStyle: { color: 'rgba(79, 124, 255, 0.12)' },
      }],
    }, true)
  } catch {
    // 测试环境 / 无 canvas 时静默降级，不影响其它卡片
  }
}

onMounted(render)
watch(() => props.points, render, { deep: true })
onBeforeUnmount(() => {
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div class="trend-chart">
    <div v-if="points.length === 0" class="trend-empty">当前窗口暂无数据</div>
    <div v-else ref="el" class="trend-canvas"></div>
  </div>
</template>

<style scoped>
.trend-chart {
  min-height: 220px;
}

.trend-canvas {
  width: 100%;
  height: 220px;
}

.trend-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 220px;
  color: var(--color-text-muted);
  font-size: var(--text-base);
}
</style>
