<script setup lang="ts">
/**
 * 5 日分时拼接图
 * - 5 个交易日的分时数据首尾拼接成一条连续曲线
 * - 横坐标：连续 5 个交易日（每个交易日内 09:31~15:00）
 * - 显示价格线 + 均价线 + 图例 + dataZoom
 * - 分时策略叠加：MACDFS（DIF/DEA/柱副图）、九转（789 / 789+13）、买卖点 B/S
 */
import { computed, ref, onMounted, onUnmounted, watch } from 'vue'
import * as echarts from 'echarts'
import type { FiveDayData } from '@/types'
import StaleBadge from '@/components/common/StaleBadge.vue'
import { buildFullTimes, calcMACD, calcNineDisplay, calcNineFull } from '@/utils/intraday'
import { marketSourceName, marketTime } from '@/utils/marketSource'

const props = defineProps<{
  data: FiveDayData | null
  /** 持仓展开区使用紧凑布局及原位刷新。 */
  compact?: boolean
  /** MACDFS 开关：叠加 DIF/DEA/柱状图副图 */
  macdOn?: boolean
  /** 九转简化版开关：Setup 7/8/9（高九上方绿 / 低九下方红） */
  nineOn?: boolean
  /** 九转完整版开关：Setup 7/8/9 + Countdown 13 */
  nineFullOn?: boolean
  /** 买卖点标记：{ date: MMDD(匹配 days[].date), time: HH:mm, signal } */
  tradeMarks?: Array<{ date: string; time: string; signal: string; reason?: string }>
}>()

const container = ref<HTMLDivElement>()
const latestMinute = computed(() => props.data?.last_minute_at ? marketTime(props.data.last_minute_at) : '')
const latestPreClose = computed(() => {
  const value = props.data?.pre_close
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null
})
let chart: echarts.ECharts | null = null
let resizeObserver: ResizeObserver | undefined

function dispose() {
  if (chart) {
    chart.dispose()
    chart = null
  }
}

const DAY_POINTS = 240

function render() {
  if (!chart) return
  const dd = props.data
  if (!props.compact || !dd?.days?.length) chart.clear()
  if (!dd) return
  if (!dd.days?.length) {
    chart.setOption({ title: { text: '5日数据不足', left: 'center', top: 'center', textStyle: { fontSize: 13, color: '#ccc' } } })
    return
  }

  const fullTimes = buildFullTimes()
  const totalPoints = DAY_POINTS * dd.days.length

  // 拼接 5 天数据 + 构建 x 轴标签
  const prices: (number | null)[] = new Array(totalPoints).fill(null)
  const avgPrices: (number | null)[] = new Array(totalPoints).fill(null)
  const xLabels: string[] = []

  for (let d = 0; d < dd.days.length; d++) {
    const day = dd.days[d]
    const offset = d * DAY_POINTS
    for (let i = 0; i < DAY_POINTS; i++) {
      prices[offset + i] = day.prices[i] ?? null
      avgPrices[offset + i] = day.avg_prices[i] ?? null
    }
    // 每个交易日的时间标签
    for (let i = 0; i < DAY_POINTS; i++) {
      if (i === 0) {
        xLabels.push(day.date + day.weekday)
      } else if (i % 60 === 0) {
        xLabels.push(fullTimes[i])
      } else {
        xLabels.push('')
      }
    }
  }

  // 昨收只对应末日，缺失时保留真实价格范围。
  const validPrices = prices.filter((p): p is number => p != null)
  const preClose = latestPreClose.value
  const axisPrices = preClose === null ? validPrices : [...validPrices, preClose]
  const digits = axisPrices.some(price => Math.abs(price * 100 - Math.round(price * 100)) > 0.001) ? 3 : 2
  let yMin: number | undefined
  let yMax: number | undefined
  if (axisPrices.length) {
    const low = Math.min(...axisPrices)
    const high = Math.max(...axisPrices)
    const padding = Math.max((high - low) / 8, 10 ** -digits)
    yMin = low - padding
    yMax = high + padding
  }

  // 日期间隔标记线
  const markLines: any[] = []
  for (let d = 1; d < dd.days.length; d++) {
    const x = d * DAY_POINTS - 0.5
    markLines.push({
      xAxis: x,
      lineStyle: { color: '#ddd', type: 'dashed', width: 1 },
      label: { show: false },
      silent: true,
    })
  }

  const macdResult = props.macdOn ? {
    dif: Array<number | null>(totalPoints).fill(null),
    dea: Array<number | null>(totalPoints).fill(null),
    hist: Array<number | null>(totalPoints).fill(null),
  } : null
  const nineRes = props.nineOn || props.nineFullOn ? {
    dispUp: Array<number>(totalPoints).fill(0),
    dispDown: Array<number>(totalPoints).fill(0),
    cdUp: Array<number>(totalPoints).fill(0),
    cdDown: Array<number>(totalPoints).fill(0),
  } : null
  let showMacd = false
  // 只用连续可核对的分钟。缺口后重新起算，末日昨收不为更早的行情提供种子。
  if (macdResult || nineRes) {
    for (let start = 0; start < totalPoints;) {
      if (prices[start] === null) {
        start++
        continue
      }
      let end = start + 1
      while (end < totalPoints && prices[end] !== null) end++
      const run = prices.slice(start, end) as number[]
      const macd = macdResult && calcMACD(run, undefined)
      if (macdResult && macd) {
        showMacd = true
        macdResult.dif.splice(start, run.length, ...macd.dif)
        macdResult.dea.splice(start, run.length, ...macd.dea)
        macdResult.hist.splice(start, run.length, ...macd.hist)
      }
      if (nineRes) {
        // 后续分钟沿用前一笔价格近似开盘。首根缺少这笔价格，不参与依赖开盘价的比较。
        const full = props.nineFullOn ? calcNineFull(run, [Number.NaN, ...run.slice(0, -1)]) : null
        const nine = full ?? calcNineDisplay(run)
        nineRes.dispUp.splice(start, run.length, ...nine.dispUp)
        nineRes.dispDown.splice(start, run.length, ...nine.dispDown)
        if (full) {
          nineRes.cdUp.splice(start, run.length, ...full.cdUp)
          nineRes.cdDown.splice(start, run.length, ...full.cdDown)
        }
      }
      start = end
    }
  }

  // ── 买卖点定位：day.date(MMDD) + time(HH:mm) → 拼接索引 ──
  const bsScatter: any[] = []
  const markByIdx: Record<number, { signal: string; reason?: string }> = {}
  if (props.tradeMarks && props.tradeMarks.length > 0) {
    for (const m of props.tradeMarks) {
      const dayIdx = dd.days.findIndex(d => d.date === m.date)
      if (dayIdx < 0) continue
      const timeIdx = fullTimes.indexOf(m.time)
      if (timeIdx < 0) continue
      const idx = dayIdx * DAY_POINTS + timeIdx
      const price = prices[idx]
      if (price === null) continue
      bsScatter.push({
        value: [idx, price],
        symbol: 'pin', symbolSize: 28,
        itemStyle: { color: m.signal === 'buy' ? '#e74c3c' : '#27ae60' },
        label: {
          show: true, formatter: m.signal === 'buy' ? 'B' : 'S',
          color: '#fff', fontSize: 11, fontWeight: 'bold', position: 'inside',
        },
      })
      markByIdx[idx] = m
    }
  }

  // ── 九转数字 scatter ──
  const upPts: any[] = []
  const downPts: any[] = []
  const cdUpPts: any[] = []
  const cdDownPts: any[] = []
  if (nineRes) {
    for (let j = 0; j < totalPoints; j++) {
      const price = prices[j]
      if (price === null) continue
      if (nineRes.dispUp?.[j]) upPts.push({ value: [j, price], num: nineRes.dispUp[j] })
      if (nineRes.dispDown?.[j]) downPts.push({ value: [j, price], num: nineRes.dispDown[j] })
      if (nineRes.cdUp?.[j]) cdUpPts.push({ value: [j, price], num: nineRes.cdUp[j] })
      if (nineRes.cdDown?.[j]) cdDownPts.push({ value: [j, price], num: nineRes.cdDown[j] })
    }
  }
  const numLabel = (isTop: boolean, color: string) => ({
    show: true, position: isTop ? 'top' : 'bottom',
    formatter: (p: any) => String(p.data.num),
    color,
    fontSize: (p: any) => (p.data.num >= 9 ? 13 : 9),
    fontWeight: (p: any) => (p.data.num >= 9 ? 'bold' : 'normal'),
  })
  const pushNineScatter = (pts: any[], color: string, name: string, isTop: boolean) => {
    if (pts.length) {
      series.push({ name, type: 'scatter', symbol: 'circle', symbolSize: 5, itemStyle: { color }, z: 11, data: pts, label: numLabel(isTop, color), xAxisIndex: 0, yAxisIndex: 0 })
    }
  }

  // ── grids / axes ──
  const grids = showMacd
    ? [
        { left: '5%', right: '5%', top: 36, bottom: '32%' },
        { left: '5%', right: '5%', bottom: '12%', height: '15%' },
      ]
    : [{ left: '5%', right: '5%', top: 36, bottom: 50 }]

  const xAxes: any[] = [
    {
      type: 'category', data: xLabels, gridIndex: 0,
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: {
        fontSize: 10, color: '#999',
        interval: 0,
        formatter: (val: string) => val || '',
        showMaxLabel: true,
      },
      splitLine: { show: false },
    },
  ]
  if (showMacd) {
    xAxes.push({
      type: 'category', data: xLabels, gridIndex: 1,
      axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false },
    })
  }

  const yAxes: any[] = [
    {
      type: 'value', gridIndex: 0,
      axisLabel: { fontSize: 10, formatter: (v: number) => v.toFixed(digits) },
      splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } },
      min: yMin, max: yMax, scale: true,
    },
  ]
  if (showMacd && macdResult) {
    const validHist = macdResult.hist.filter((v): v is number => v !== null && !isNaN(v))
    const maxAbs = validHist.length > 0 ? Math.max(...validHist.map(v => Math.abs(v))) * 1.3 : 1
    yAxes.push({
      type: 'value', gridIndex: 1,
      axisLabel: { fontSize: 9 },
      splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } },
      min: -maxAbs, max: maxAbs, splitNumber: 3,
    })
  }

  // ── series ──
  const series: any[] = [
    {
      name: '价格', type: 'line',
      data: prices,
      smooth: true, symbol: 'none',
      lineStyle: { width: 2, color: '#2196f3' },
      areaStyle: {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: '#2196f340' },
          { offset: 1, color: '#2196f305' },
        ]),
      },
      markLine: {
        silent: true,
        symbol: 'none',
        data: preClose === null ? markLines : [
          { yAxis: preClose, lineStyle: { color: '#999', type: 'dashed', width: 1 },
            label: { position: 'insideEndTop', formatter: `末日昨收 ${preClose.toFixed(digits)}`, fontSize: 10 } },
          ...markLines,
        ],
      },
    },
    {
      name: '均价', type: 'line',
      data: avgPrices,
      smooth: true, symbol: 'none',
      lineStyle: { width: 1.5, color: '#f39c12', type: 'dashed' },
    },
  ]

  if (showMacd && macdResult) {
    const macdHistData = macdResult.hist.map(v => {
      if (v === null) return { value: null, itemStyle: {} }
      return { value: v, itemStyle: { color: v >= 0 ? '#e74c3c' : '#27ae60', opacity: 0.5 } }
    })
    series.push(
      {
        name: 'DIF', type: 'line', data: macdResult.dif,
        xAxisIndex: 1, yAxisIndex: 1,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1.5, color: '#2196f3' },
      },
      {
        name: 'DEA', type: 'line', data: macdResult.dea,
        xAxisIndex: 1, yAxisIndex: 1,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1.5, color: '#f39c12' },
      },
      {
        name: 'MACD', type: 'bar', data: macdHistData,
        xAxisIndex: 1, yAxisIndex: 1,
        barWidth: '50%',
      },
    )
  }

  if (bsScatter.length > 0) {
    series.push({ name: '买卖点', type: 'scatter', data: bsScatter, xAxisIndex: 0, yAxisIndex: 0, z: 10 })
  }
  if (nineRes) {
    pushNineScatter(upPts, '#27ae60', '高九', true)
    pushNineScatter(downPts, '#e74c3c', '低九', false)
    if (props.nineFullOn) {
      pushNineScatter(cdUpPts, '#27ae60', 'CD13卖', true)
      pushNineScatter(cdDownPts, '#e74c3c', 'CD13买', false)
    }
  }

  chart.setOption({
    title: { show: false },
    animation: !props.compact,
    legend: {
      data: ['价格', '均价', ...(showMacd ? ['DIF', 'DEA'] : [])],
      top: 4, left: 'center',
      itemWidth: 18, itemHeight: 10,
      textStyle: { fontSize: 11 },
    },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
      formatter: (params: any[]) => {
        if (!params || params.length === 0) return ''
        const idx = params[0].dataIndex
        const dayIdx = Math.floor(idx / DAY_POINTS)
        const timeIdx = idx % DAY_POINTS
        const day = dd.days[dayIdx]
        if (!day) return ''
        const time = fullTimes[timeIdx] || ''
        const price = prices[idx]
        const avg = avgPrices[idx]
        let html = `<div style="font-size:12px">${day.date} ${day.weekday} ${time}</div>
          <div>价格: <b>${price != null ? price.toFixed(3) : '--'}</b></div>
          <div>均价: <b>${avg != null ? avg.toFixed(3) : '--'}</b></div>`
        const mark = markByIdx[idx]
        if (mark) {
          const label = mark.signal === 'buy' ? '买入信号' : '卖出信号'
          html += `<div style="font-size:11px;color:${mark.signal === 'buy' ? '#e74c3c' : '#27ae60'};font-weight:600">${label}${mark.reason ? ': ' + mark.reason : ''}</div>`
        }
        if (showMacd && macdResult) {
          const dif = macdResult.dif[idx]
          const dea = macdResult.dea[idx]
          const hist = macdResult.hist[idx]
          html += `<hr style="margin:4px 0;border:none;border-top:1px solid #eee">`
          html += `<div>DIF: <span style="color:#2196f3;font-weight:600">${dif != null ? dif.toFixed(3) : '--'}</span></div>`
          html += `<div>DEA: <span style="color:#f39c12;font-weight:600">${dea != null ? dea.toFixed(3) : '--'}</span></div>`
          html += `<div>MACD: <span style="color:${hist != null && hist >= 0 ? '#e74c3c' : '#27ae60'};font-weight:600">${hist != null ? hist.toFixed(3) : '--'}</span></div>`
        }
        return html
      },
    },
    grid: grids,
    xAxis: xAxes,
    yAxis: yAxes,
    dataZoom: [
      { type: 'inside', xAxisIndex: showMacd ? [0, 1] : [0], start: 0, end: 100 },
      {
        type: 'slider', xAxisIndex: showMacd ? [0, 1] : [0],
        start: 0, end: 100,
        bottom: 4, height: 18,
        borderColor: '#ddd',
        fillerColor: 'rgba(26,115,232,0.12)',
      },
    ],
    series,
  }, props.compact ? { replaceMerge: ['series', 'grid', 'xAxis', 'yAxis'] } : undefined)
}

function onResize() {
  chart?.resize()
}

onMounted(() => {
  if (container.value) {
    chart = echarts.init(container.value, undefined, { renderer: 'canvas' })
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

watch(() => props.data, () => {
  if (chart) render()
}, { deep: true })
watch(() => props.macdOn, () => { if (chart) render() })
watch(() => props.nineOn, () => { if (chart) render() })
watch(() => props.nineFullOn, () => { if (chart) render() })
watch(() => props.tradeMarks, () => { if (chart) render() }, { deep: true })
</script>

<template>
  <div class="five-day-chart">
    <div v-if="data?.stale || data?.source || latestMinute || (data?.days?.length && latestPreClose === null)" class="five-day-meta">
      <StaleBadge :stale="data?.stale" :as-of="data?.as_of" label="历史分时" />
      <span v-if="data?.source" class="five-day-source">{{ marketSourceName(data.source) }}</span>
      <span v-if="latestMinute" class="five-day-minute">末根 {{ latestMinute }}</span>
      <span v-if="data?.days?.length && latestPreClose === null">末日昨收未取得</span>
    </div>
    <div ref="container" class="chart-container" :class="{ compact }"></div>
  </div>
</template>

<style scoped>
.five-day-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}
.chart-container {
  width: 100%;
  height: 400px;
}
.chart-container.compact { height: 320px; }
</style>
