<script setup lang="ts">
import { priceDigits } from '@/utils/financial'
import { marketSourceName } from '@/utils/marketSource'
/**
 * 分时图组件
 * - 完整 240 分钟时间轴对齐 (09:31~11:30, 13:01~15:00)
 * - 价格线 + 均价线 + 成交量柱 + 昨收标记线
 * - MACDFS 模式：副图叠加 DIF/DEA/柱状图
 * - ML 拐点模式：追加买入和卖出概率曲线及阈值
 */
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import * as echarts from 'echarts'
import type { IntradayData, IntradayMlProbability } from '@/types'
import { buildFullTimes, calcMACD, calcNineDisplay, calcNineFull } from '@/utils/intraday'

interface TradeMark {
  time: string
  signal: string
  reason?: string
  price?: number
  signalName?: string
  tripleVerify?: string
  dimDetails?: { vp: string; macd: string; pat: string }
  allSignals?: { buy: string[]; sell: string[] }
}

/** 提示框使用 HTML，外部信号说明只能作为文本放入。 */
function tooltipText(value: string): string {
  return value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

const props = defineProps<{
  data: IntradayData | null
  /** 持仓明细内的紧凑图仅展示价格、分时均价和成交。 */
  compact?: boolean
  macdOn?: boolean
  /** 九转简化版开关：分时图叠加 Setup 7/8/9（高九上方绿 / 低九下方红） */
  nineOn?: boolean
  /** 九转完整版开关：Setup 7/8/9 + Countdown 13（Countdown 橙色） */
  nineFullOn?: boolean
  /** 买卖点标记：{ time: HH:mm, signal: 'buy'|'sell', reason: string } */
  tradeMarks?: TradeMark[]
  mlProbability?: IntradayMlProbability
}>()

const ML_PANEL_HEIGHT = 188
const ML_LINES = [
  { label: '买入概率', field: 'buy_prob', threshold: 'buy_threshold', thresholdLabel: '买入阈值',
    color: '#b42318', position: 'insideStartTop' },
  { label: '卖出概率', field: 'sell_prob', threshold: 'sell_threshold', thresholdLabel: '卖出阈值',
    color: '#18715a', position: 'insideEndTop' },
] as const

const container = ref<HTMLDivElement>()
const probabilityPlot = computed(() => !props.compact && props.mlProbability?.points.length
  ? props.mlProbability : undefined)
const extraPanel = computed(() => probabilityPlot.value ? ML_PANEL_HEIGHT : 0)
const conflictTimes = computed(() => (props.data?.ohlcv_conflicts ?? []).map(time =>
  time.replace(/^(\d\d)(\d\d)$/, '$1:$2')))
let chart: echarts.ECharts | null = null
let resizeObserver: ResizeObserver | undefined

let renderedScope = ''
let renderedLayout = ''

// 仅比较图表使用的数据。同值推送不更新，价格不变时仍能更新成交量或概率。
const plotKey = computed(() => {
  const data = props.data
  return JSON.stringify([
    data?.code, data?.trade_date, data?.as_of, data?.pre_close,
    data?.times, data?.prices, data?.avg_prices, data?.volumes, data?.amounts, data?.opens, data?.seed_prices, data?.point_sources,
    props.compact, props.macdOn, props.nineOn, props.nineFullOn, props.tradeMarks, probabilityPlot.value,
  ])
})

// 当前价格和涨跌幅
const latestPrice = computed(() => {
  if (!props.data?.prices?.length) return null
  return props.data.prices[props.data.prices.length - 1]
})
const digits = computed(() => priceDigits([
  props.data?.pre_close, ...(props.data?.prices ?? []), ...(props.tradeMarks ?? []).map(mark => mark.price),
]))
const changePct = computed(() => {
  const p = latestPrice.value
  const pre = props.data?.pre_close
  if (p == null || !pre || pre <= 0) return null
  return ((p - pre) / pre * 100)
})

// 是否显示历史数据提示（QMT 兜底时 stale=true）
const showStaleBadge = computed(() => props.data?.stale === true)
const staleDate = computed(() => {
  const d = props.data?.trade_date || props.data?.as_of
  if (!d) return ''
  if (d.length === 8) {
    return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  }
  return props.data.as_of
})

// MACD / 九转计算由共用 utils/intraday 提供（buildFullTimes / calcMACD / calcNineDisplay / calcNineFull）

function dispose() {
  if (chart) {
    chart.dispose()
    chart = null
  }
}

function render() {
  if (!chart) return
  if (!props.data) {
    chart.clear()
    renderedScope = renderedLayout = ''
    return
  }
  const d = props.data
  const probability = probabilityPlot.value
  if ((d.prices.length < 2 && !probability) || !Array.isArray(d.times) ||
      !Array.isArray(d.avg_prices) || !Array.isArray(d.volumes) || !Array.isArray(d.amounts)) {
    renderedScope = ''
    chart.setOption({
      title: { text: '分时数据不足', left: 'center', top: 'center', textStyle: { fontSize: 13, color: '#ccc' } },
    }, true)
    return
  }

  const fullTimes = buildFullTimes()

  // 将 HHMM 实际时间转为 HH:MM
  const actualTimes = d.times.map(t => {
    const s = String(t).padStart(4, '0')
    return s.substring(0, 2) + ':' + s.substring(2, 4)
  })

  // 建立时间 -> 数据索引
  const timeIdxMap: Record<string, number> = {}
  for (let j = 0; j < actualTimes.length; j++) {
    timeIdxMap[actualTimes[j]] = j
  }

  // 对齐到完整时间轴（缺失填 null）
  function alignToFull(arr: (number | null)[]): (number | null)[] {
    return fullTimes.map(t => {
      const idx = timeIdxMap[t]
      return idx !== undefined ? (arr[idx] !== undefined ? arr[idx] : null) : null
    })
  }

  const alignedPrices = alignToFull(d.prices)
  const alignedAvgPrices = alignToFull(d.avg_prices.map(p => p != null && p > 0 ? p : null))

  // ── MACD 计算 ──
  const totalBars = (d.seed_prices?.length || 0) + d.prices.length
  const showMacd = !props.compact && props.macdOn && totalBars >= 26
  const macdResult = showMacd ? calcMACD(d.prices, d.seed_prices) : null
  const alignedDIF: (number | null)[] = macdResult ? alignToFull(macdResult.dif) : []
  const alignedDEA: (number | null)[] = macdResult ? alignToFull(macdResult.dea) : []
  const alignedHist: (number | null)[] = macdResult ? alignToFull(macdResult.hist) : []

  // 成交额数据（含颜色）
  const alignedVolData = fullTimes.map(t => {
    const idx = timeIdxMap[t]
    if (idx === undefined) return { value: null, itemStyle: {} }
    const v = d.volumes[idx]
    if (v === undefined) return { value: null, itemStyle: {} }
    const prev = idx === 0 ? d.pre_close ?? d.prices[idx] : d.prices[idx - 1]
    return {
      value: v,
      itemStyle: { color: d.prices[idx] >= prev ? '#e74c3c' : '#27ae60', opacity: 0.4 },
    }
  })

  // MACD 柱状图颜色
  const macdHistData = alignedHist.map(v => {
    if (v === null) return { value: null, itemStyle: {} }
    return {
      value: v,
      itemStyle: { color: v >= 0 ? '#e74c3c' : '#27ae60', opacity: 0.5 },
    }
  })

  // 扩展画布给概率副图，价格、成交量和 MACDFS 面积沿用原有高度。
  const gridSides = { left: 53, right: 21 }
  const extraHeight = extraPanel.value
  const grids: echarts.GridComponentOption[] = props.compact ? [{ ...gridSides, top: 33, bottom: 24 }] : [
    { ...gridSides, top: 38, bottom: (showMacd ? 209 : 137) + extraHeight },
    { ...gridSides, bottom: (showMacd ? 114 : 32) + extraHeight, height: showMacd ? 64 : 74 },
    ...(showMacd ? [{ ...gridSides, bottom: 32 + extraHeight, height: 66 }] : []),
  ]
  const probabilityIndex = grids.length
  if (probability) grids.push({ ...gridSides, height: ML_PANEL_HEIGHT - 50, bottom: 44 })

  // ── x 轴 ──
  const xAxes: any[] = [
    {
      type: 'category', data: fullTimes, gridIndex: 0,
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: {
        fontSize: 10, color: '#526476', hideOverlap: true,
        interval: props.compact ? (_index: number, time: string) =>
          ['09:31', '10:30', '11:30', '14:00', '15:00'].includes(time) : 'auto',
      },
      splitLine: { show: true, interval: 60, lineStyle: { color: '#f5f5f5', type: 'dashed' } },
    },
    {
      type: 'category', data: fullTimes, gridIndex: 1,
      axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false },
    },
  ]
  if (showMacd) {
    xAxes.push({
      type: 'category', data: fullTimes, gridIndex: 2,
      axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false },
    })
  }

  if (probability) {
    xAxes.push({
      type: 'category', data: fullTimes, gridIndex: probabilityIndex,
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: { fontSize: 10, color: '#526476', hideOverlap: true },
    })
  }

  // ── y 轴 ──
  function calcPriceRange(prices: number[], preClose: number) {
    const valid = prices.filter(p => p > 0)
    if (valid.length < 2) return { min: undefined, max: undefined }
    const maxDev = Math.max(
      Math.abs(Math.max(...valid) - preClose),
      Math.abs(Math.min(...valid) - preClose),
    )
    return {
      min: preClose - maxDev * 1.3,
      max: preClose + maxDev * 1.3,
    }
  }

  const previousClose = d.pre_close != null && d.pre_close > 0 ? d.pre_close : null
  const plottedPrices = [...d.prices, ...(props.tradeMarks ?? []).flatMap(mark =>
    mark.price != null && Number.isFinite(mark.price) && mark.price > 0 && timeIdxMap[mark.time] !== undefined
      ? [mark.price] : [])]
  const priceRange = previousClose ? calcPriceRange(plottedPrices, previousClose) : { min: undefined, max: undefined }
  if (props.compact || !previousClose || priceRange.min === priceRange.max) {
    const prices = [...plottedPrices, d.pre_close]
      .filter((price): price is number => price != null && price > 0)
    if (prices.length) {
      const low = Math.min(...prices)
      const high = Math.max(...prices)
      const padding = Math.max((high - low) * 0.08, high * 0.001)
      priceRange.min = low - padding
      priceRange.max = high + padding
    }
  }

  const yAxes: any[] = [
    {
      type: 'value', gridIndex: 0,
      axisLabel: { fontSize: 10, color: '#526476', formatter: (v: number) => v.toFixed(digits.value) },
      splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } },
      min: priceRange.min,
      max: priceRange.max,
    },
    {
      type: 'value', gridIndex: 1,
      axisLabel: { fontSize: 10 }, splitLine: { show: false },
    },
  ]
  if (showMacd) {
    // MACD y 轴：对称缩放
    const validHist = macdResult!.hist.filter((v): v is number => v !== null && !isNaN(v))
    const maxAbs = validHist.length > 0
      ? Math.max(...validHist.map(v => Math.abs(v))) * 1.3
      : 1
    yAxes.push({
      type: 'value', gridIndex: 2,
      axisLabel: { fontSize: 9 },
      splitLine: { lineStyle: { type: 'dashed', color: '#f0f0f0' } },
      min: -maxAbs,
      max: maxAbs,
      splitNumber: 3,
    })
  }

  if (probability) {
    yAxes.push({
      type: 'value', gridIndex: probabilityIndex, min: 0, max: 100, interval: 25,
      name: 'ML 概率', nameGap: 6, nameTextStyle: { fontSize: 10, color: '#526476' },
      axisLabel: { fontSize: 10, formatter: '{value}%' },
      splitLine: { lineStyle: { type: 'dashed', color: '#e8edf2' } },
    })
  }

  // ── series ──
  const PRICE_COLOR = props.compact ? '#284968' : '#2196f3'
  const averageLabel = props.compact ? '分时均价' : '均价'

  const series: any[] = [
    {
      name: '价格', type: 'line', data: alignedPrices, xAxisIndex: 0, yAxisIndex: 0,
      smooth: false, symbol: 'none', itemStyle: { color: PRICE_COLOR },
      lineStyle: { width: 2, color: PRICE_COLOR },
      areaStyle: {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: PRICE_COLOR + '40' },
          { offset: 1, color: PRICE_COLOR + '05' },
        ]),
      },
      markLine: {
        silent: true,
        symbol: 'none',
        data: previousClose == null ? [] : [{ yAxis: previousClose }],
        lineStyle: { color: '#999', type: 'dashed', width: 1 },
        label: { formatter: '昨收 {c}', fontSize: 10, color: '#526476', position: 'insideEndTop' },
      },
    },
    {
      name: averageLabel, type: 'line', data: alignedAvgPrices, xAxisIndex: 0, yAxisIndex: 0,
      smooth: false, symbol: 'none', itemStyle: { color: '#bd7412' },
      lineStyle: { width: 1.3, color: '#bd7412' },
    },
  ]
  if (props.compact) {
    xAxes.length = 1
    yAxes.length = 1
  } else {
    series.push({
      name: '成交量', type: 'bar', data: alignedVolData,
      xAxisIndex: 1, yAxisIndex: 1,
      barWidth: '60%',
    })
  }

  if (showMacd && macdResult) {
    series.push(
      {
        name: 'DIF', type: 'line', data: alignedDIF,
        xAxisIndex: 2, yAxisIndex: 2,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1.5, color: '#2196f3' },
      },
      {
        name: 'DEA', type: 'line', data: alignedDEA,
        xAxisIndex: 2, yAxisIndex: 2,
        smooth: true, symbol: 'none',
        lineStyle: { width: 1.5, color: '#f39c12' },
      },
      {
        name: 'MACD', type: 'bar', data: macdHistData,
        xAxisIndex: 2, yAxisIndex: 2,
        barWidth: '50%',
      },
    )
  }

  const probabilityByTime = new Map(probability?.points.map(point => [point.time, point]))
  if (probability) {
    for (const line of ML_LINES) {
      const threshold = probability[line.threshold] * 100
      series.push({
        name: line.label, type: 'line', xAxisIndex: probabilityIndex, yAxisIndex: probabilityIndex,
        data: fullTimes.map(time => {
          const point = probabilityByTime.get(time)
          return point ? point[line.field] * 100 : null
        }),
        showSymbol: probability.points.length === 1, symbol: 'circle', symbolSize: 5,
        lineStyle: { width: 1.5, color: line.color }, itemStyle: { color: line.color },
        markLine: {
          silent: true, symbol: 'none', data: [{ yAxis: threshold }],
          lineStyle: { color: line.color, type: 'dashed', width: 1 },
          label: { formatter: `${line.thresholdLabel} ${threshold.toFixed(1)}%`, position: line.position,
            fontSize: 10, color: line.color },
        },
      })
    }
  }

  // ── 买卖点 B/S 标记 ──
  const bsScatter: any[] = []
  // 同一分钟可以有多笔不同方向、价格的成交，明细不互相覆盖。
  const tradeMarksByTime = new Map<string, TradeMark[]>()
  for (const mark of props.tradeMarks ?? []) {
    const fullIdx = fullTimes.indexOf(mark.time)
    if (fullIdx < 0 || alignedPrices[fullIdx] == null) continue
    const price = mark.price ?? alignedPrices[fullIdx]
    if (price == null || !Number.isFinite(price) || price <= 0) continue
    const group = tradeMarksByTime.get(mark.time) ?? []
    group.push(mark)
    tradeMarksByTime.set(mark.time, group)
  }
  for (const [time, group] of tradeMarksByTime) {
    const bothSides = group.some(m => m.signal === 'buy') && group.some(m => m.signal === 'sell')
    for (const mark of group) {
      const buy = mark.signal === 'buy'
      bsScatter.push({
        value: [time, mark.price ?? d.prices[timeIdxMap[time]]],
        symbol: 'pin', symbolSize: props.compact ? 23 : 28,
        symbolOffset: bothSides ? [buy ? -10 : 10, 0] : [0, 0],
        itemStyle: { color: buy ? '#b42318' : props.compact ? '#165caf' : '#27ae60' },
        label: {
          show: true, formatter: buy ? 'B' : 'S',
          color: '#fff', fontSize: 11, fontWeight: 'bold', position: 'inside',
        },
      })
    }
  }
  if (bsScatter.length > 0) {
    series.push({
      name: '买卖点', type: 'scatter', data: bsScatter,
      xAxisIndex: 0, yAxisIndex: 0,
      z: 10,
    })
  }

  // ── 九转数字标记（简化版 Setup 7/8/9 / 完整版 + Countdown 13）──
  if (props.nineOn || props.nineFullOn) {
    const nRes: any = props.nineFullOn
      ? calcNineFull(d.prices, d.opens.map(open => open ?? Number.NaN), 4)
      : calcNineDisplay(d.prices, 4)
    const alignedUp = alignToFull((nRes.dispUp || []).map((v: number) => v > 0 ? v : null))
    const alignedDown = alignToFull((nRes.dispDown || []).map((v: number) => v > 0 ? v : null))
    const alignedCdUp = alignToFull((nRes.cdUp || []).map((v: number) => v > 0 ? v : null))
    const alignedCdDown = alignToFull((nRes.cdDown || []).map((v: number) => v > 0 ? v : null))
    const upPts: any[] = []
    const downPts: any[] = []
    const cdUpPts: any[] = []
    const cdDownPts: any[] = []
    for (let j = 0; j < fullTimes.length; j++) {
      const price = alignedPrices[j]
      if (price === null) continue
      if (alignedUp[j] != null) upPts.push({ value: [fullTimes[j], price], num: alignedUp[j] })
      if (alignedDown[j] != null) downPts.push({ value: [fullTimes[j], price], num: alignedDown[j] })
      if (alignedCdUp[j] != null) cdUpPts.push({ value: [fullTimes[j], price], num: alignedCdUp[j] })
      if (alignedCdDown[j] != null) cdDownPts.push({ value: [fullTimes[j], price], num: alignedCdDown[j] })
    }
    const numLabel = (isTop: boolean, color: string) => ({
      show: true, position: isTop ? 'top' : 'bottom',
      formatter: (p: any) => String(p.data.num),
      color,
      fontSize: (p: any) => (p.data.num >= 9 ? 13 : 9),
      fontWeight: (p: any) => (p.data.num >= 9 ? 'bold' : 'normal'),
    })
    const pushScatter = (pts: any[], color: string, name: string, isTop: boolean) => {
      if (pts.length) {
        series.push({ name, type: 'scatter', symbol: 'circle', symbolSize: 5, itemStyle: { color }, z: 11, data: pts, label: numLabel(isTop, color), xAxisIndex: 0, yAxisIndex: 0 })
      }
    }
    pushScatter(upPts, '#27ae60', '高九', true)
    pushScatter(downPts, '#e74c3c', '低九', false)
    if (props.nineFullOn) {
      pushScatter(cdUpPts, '#27ae60', 'CD13卖', true)
      pushScatter(cdDownPts, '#e74c3c', 'CD13买', false)
    }
  }

  const scope = JSON.stringify([d.code, d.trade_date || d.as_of, props.compact])
  const layout = JSON.stringify([Boolean(showMacd), Boolean(probability)])
  const sameScope = renderedScope === scope
  const layoutChanged = renderedLayout !== layout
  const zoomAxes = xAxes.map((_, index) => index)
  chart.setOption({
    // 同股同日更新各序列，行情推送和概率更新均不重播曲线。
    animation: !props.compact && !sameScope,
    title: { show: false },
    legend: {
      type: 'scroll',
      data: ['价格', averageLabel, ...(showMacd ? ['DIF', 'DEA'] : []),
        ...(probability ? ML_LINES.map(line => line.label) : [])],
      top: 3, left: 'center', itemWidth: 17, itemHeight: 9,
      textStyle: { fontSize: 12 },
    },
    tooltip: {
      trigger: 'axis', confine: true,
      extraCssText: 'max-width:min(310px, 88%);white-space:normal;overflow-wrap:anywhere',
      axisPointer: { type: 'cross' },
      formatter: (params: any) => {
        if (!params || params.length === 0) return ''
        const p = params[0]
        const idx = p.dataIndex
        const time = fullTimes[idx] || ''
        const price = alignedPrices[idx]
        const avg = alignedAvgPrices[idx]
        const vol = alignedVolData[idx]?.value

        let html = `<div style="font-size:12px">${time}</div>
          <div>价格: <b>${price != null ? price.toFixed(3) : '--'}</b>`
        if (price != null && props.data?.pre_close && props.data.pre_close > 0) {
          const pct = (price - props.data.pre_close) / props.data.pre_close * 100
          const cls = pct >= 0 ? '#e74c3c' : '#27ae60'
          html += ` <span style="color:${cls};font-weight:600">${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%</span>`
        }
        html += `</div>
          <div>均价: ${avg != null ? avg.toFixed(3) : '--'}</div>
          <div>成交量: ${vol != null ? vol : '--'}</div>`

        const source = d.point_sources?.[timeIdxMap[time]]
        if (source) html += `<div>来源 ${marketSourceName(source)}</div>`

        // 买卖点信号标注
        for (const tm of tradeMarksByTime.get(time) ?? []) {
          const label = tm.signal === 'buy' ? (tm.price == null ? '买入信号' : '买入成交') :
            (tm.price == null ? '卖出信号' : '卖出成交')
          const dim = tm.dimDetails || { vp: '', macd: '', pat: '' }
          const allSigs = tm.allSignals || { buy: [], sell: [] }
          const sigColor = tm.signal === 'buy' ? '#b42318' : '#17844a'
          const fill = tm.price == null ? '' : ' ' + tm.price.toFixed(digits.value)
          const signalName = tm.signalName ? ' ' + tooltipText(tm.signalName) : ''
          html += `<hr style="margin:4px 0;border:none;border-top:2px solid ${sigColor}">`
          html += `<div style="font-size:12px;font-weight:700;color:${sigColor}">${label}${fill}${signalName}</div>`
          if (tm.reason) html += `<div style="font-size:11px;color:#555;margin:2px 0">${tooltipText(tm.reason)}</div>`
          // 所有有效信号（按买入→卖出顺序）
          const allActive = [
            ...allSigs.buy.map((n: string) => ({ name: n, isBuy: true })),
            ...allSigs.sell.map((n: string) => ({ name: n, isBuy: false })),
          ].filter(s => s.name !== '无')
          if (allActive.length > 0) {
            html += '<div style="font-size:10px;color:#555;margin:3px 0;display:flex;flex-wrap:wrap;gap:3px">'
            for (const s of allActive) {
              const c = s.isBuy ? '#e74c3c' : '#27ae60'
              html += `<span style="background:${c}18;color:${c};padding:1px 5px;border-radius:3px;font-weight:600">${s.isBuy ? 'B' : 'S'} ${tooltipText(s.name)}</span>`
            }
            html += '</div>'
          }
          // 三重验证各维度
          if (dim.vp || dim.macd || dim.pat) {
            html += '<div style="font-size:10px;color:#888;margin:2px 0">'
            if (dim.vp) html += `<div>量价: ${tooltipText(dim.vp.replace(/^[+=]/,''))}</div>`
            if (dim.macd) html += `<div>指标: ${tooltipText(dim.macd.replace(/^[+=]/,''))}</div>`
            if (dim.pat) html += `<div>形态: ${tooltipText(dim.pat.replace(/^[+=]/,''))}</div>`
            html += '</div>'
          }
          if (tm.tripleVerify) {
            html += `<div style="font-size:10px;color:#999;border-top:1px solid #eee;margin-top:2px;padding-top:2px">置信度: ${tooltipText(tm.tripleVerify)}</div>`
          }
        }

        if (showMacd && macdResult) {
          const dif = alignedDIF[idx]
          const dea = alignedDEA[idx]
          const hist = alignedHist[idx]
          html += `<hr style="margin:4px 0;border:none;border-top:1px solid #eee">`
          html += `<div>DIF: <span style="color:#2196f3;font-weight:600">${dif != null ? dif.toFixed(3) : '--'}</span></div>`
          html += `<div>DEA: <span style="color:#f39c12;font-weight:600">${dea != null ? dea.toFixed(3) : '--'}</span></div>`
          html += `<div>MACD: <span style="color:${hist != null && hist >= 0 ? '#e74c3c' : '#27ae60'};font-weight:600">${hist != null ? hist.toFixed(3) : '--'}</span></div>`
        }
        const point = probabilityByTime.get(time)
        if (point) {
          html += '<hr style="margin:4px 0;border:none;border-top:1px solid #eee">'
          for (const line of ML_LINES) {
            html += `<div>${line.label} <b style="color:${line.color}">${(point[line.field] * 100).toFixed(1)}%</b></div>`
          }
        }
        return html
      },
    },
    grid: grids,
    xAxis: xAxes,
    yAxis: yAxes,
    axisPointer: { link: probability ? [{ xAxisIndex: 'all' }] : [] },
    ...(!sameScope || layoutChanged ? { dataZoom: props.compact ? [] : [
      { type: 'inside' as const, xAxisIndex: zoomAxes },
      {
        type: 'slider' as const,
        xAxisIndex: zoomAxes,
        bottom: 4,
        height: 14,
        borderColor: '#ddd',
        fillerColor: 'rgba(26,115,232,0.12)',
        labelStyle: { fontSize: 9 },
      },
    ] } : {}),
    series: series.map(item => ({ ...item, id: item.name })),
  }, {
    notMerge: !sameScope,
    // 曲线以稳定 ID 合并，消失的标记及时移除。只在副图布局变化时替换坐标轴。
    replaceMerge: layoutChanged ? ['series', 'grid', 'xAxis', 'yAxis'] : ['series'],
    silent: true,
  })
  renderedScope = scope
  renderedLayout = layout
}

function onResize() {
  chart?.resize()
}

onMounted(() => {
  if (container.value) {
    chart = echarts.init(container.value, undefined, { renderer: 'canvas' })
    render()
    if (typeof ResizeObserver !== 'undefined') {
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

// 合并同一批图表数据和开关变化。只有副图增删改变高度才调整画布尺寸。
watch(plotKey, render, { flush: 'post' })
watch(extraPanel, onResize, { flush: 'post' })
</script>

<template>
  <div class="intraday-wrap" :class="{ compact }">
    <div v-if="latestPrice != null || showStaleBadge" class="intraday-meta">
      <div v-if="latestPrice != null" class="price-overlay">
        <span class="po-price">{{ latestPrice.toFixed(digits) }}</span>
        <span v-if="changePct != null" class="po-pct" :class="changePct > 0 ? 'up' : changePct < 0 ? 'down' : ''">
          {{ changePct > 0 ? '+' : '' }}{{ changePct.toFixed(2) }}%
        </span>
        <span v-else class="po-pct missing" :title="data?.pre_close_reason || undefined">昨收缺失</span>
      </div>
      <span v-if="showStaleBadge" class="stale-badge">历史数据 {{ staleDate }}</span>
    </div>
    <p v-if="conflictTimes.length" class="minute-conflict">
      {{ conflictTimes.join('、') }} 的来源量价不一致，保留原始报价，未补齐冲突数据。
    </p>
    <div ref="container" class="chart-container" :style="{ '--chart-extra': `${extraPanel}px` }"></div>
  </div>
</template>

<style scoped>
.intraday-wrap { position: relative; min-width: 0; container-type: inline-size; }
.intraday-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 4px 10px;
  font-variant-numeric: tabular-nums;
}
.stale-badge, .minute-conflict {
  color: #864511;
  font-size: var(--text-xs);
  line-height: 1.5;
}
.stale-badge { background: #fff4dd; border-radius: 4px; padding: 2px 7px; }
.minute-conflict { margin: 4px 0; overflow-wrap: anywhere; }
.price-overlay { display: flex; align-items: baseline; gap: 8px; }
.po-price {
  font-size: 24px;
  font-weight: 700;
  font-family: "SFMono-Regular", Consolas, monospace;
}
.po-pct {
  font-size: 16px;
  font-weight: 600;
  font-family: "SFMono-Regular", Consolas, monospace;
}
.po-pct.missing { color: var(--color-text-secondary); font-size: var(--text-xs); }
.po-pct.up { color: #e74c3c; }
.po-pct.down { color: #27ae60; }
.chart-container { width: 100%; height: calc(512px + var(--chart-extra)); }
.compact .chart-container { height: 180px; }
.compact .price-overlay { gap: 6px; }
.compact .po-price { font-size: 15px; }
.compact .po-pct { font-size: 12px; }
@container (width < 32rem) {
  .chart-container { height: calc(400px + var(--chart-extra)); }
  .po-price { font-size: 18px; }
  .po-pct { font-size: 13px; }
  .stale-badge { padding: 2px 4px; }
}
</style>
