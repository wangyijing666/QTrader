<script setup lang="ts">
/**
 * 回测图表 — 专用 K 线图 + 品柱/箱体/买卖点/资金曲线
 *
 * 封装 KlineChart 并叠加回测特有的标记层：
 * - B/S 买卖点大头针
 * - 箱体边界线段
 * - 资金曲线
 * - MACD 面板带 R/G 品柱圆点
 */
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import * as echarts from 'echarts'
import type { KlineData } from '@/types'
import type { Indicator } from '@/stores/market'
// 指标计算统一走 utils/indicators（P2-5：消除与 KlineChart 的逐行重复）
import { calcMA, calcBOLL, calcMACD, calcRSI, calcBIAS, calcROC } from '@/utils/indicators'

const props = defineProps<{
  data: KlineData | null
  indicator: Indicator
  floatVolume?: number
  navData?: Array<{ date: string; total: number }>
  tradeMarks?: Array<{ date: string; signal: string; skipped?: boolean; reason?: string; source?: 'live' }>
  pinBars?: Array<{ date: string; type: string; strength: number; box_high: number; box_low: number }>
  pinSignals?: Array<{ date: string; type: string; strength: number; box_center_date: string }>
  /** 形态标注：各策略自定义形状（黄金坑=拉升/横盘/挖坑；上下引=放量长上影→触发） */
  patternMarks?: Array<{
    buy_date: string
    detail: string
    pullback_start?: string
    pullback_peak?: string
    platform_start?: string
    platform_end?: string
    shadow_date?: string
    limit_up_date?: string
    trigger_date?: string
    buy_kind?: string
  }>
  boxExpiry?: number
  /** 双均线叠加数据（ma-crossover：快慢线序列 + 金叉/死叉交叉点） */
  maData?: {
    dates: string[]
    fast_period: number
    slow_period: number
    fast: (number | null)[]
    slow: (number | null)[]
  } | null
  /** 布林带叠加数据（boll-band：策略实际 period/devfactor 的三线序列，与 K 线日期对齐） */
  bollData?: {
    dates: string[]
    period: number
    devfactor: number
    mid: (number | null)[]
    upper: (number | null)[]
    lower: (number | null)[]
  } | null
  /** 乖离率叠加数据（bias：策略实际 period/阈值 的百分比序列，与 K 线日期对齐） */
  biasData?: {
    dates: string[]
    period: number
    buy_threshold: number
    sell_threshold: number
    bias: (number | null)[]
  } | null
  /** 动量叠加数据（momentum：策略实际 period/阈值 的 ROC 百分比序列，与 K 线日期对齐） */
  rocData?: {
    dates: string[]
    period: number
    buy_threshold: number
    sell_threshold: number
    roc: (number | null)[]
  } | null
}>()

const container = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null

function dispose() {
  if (chart) { chart.dispose(); chart = null }
}

// ── 指标计算 ──
// 由 utils/indicators 提供（import 见文件头）

const showLowerGrid = computed(() => props.indicator === 'macd' || props.indicator === 'rsi' || props.indicator === 'bias' || props.indicator === 'roc')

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
    chart.setOption({ title: { text: 'K线数据不足', left: 'center', top: 'center', textStyle: { fontSize: 13, color: '#ccc' } } })
    return
  }

  const dates = d.dates.map(t => String(t))
  const volColors = d.close.map((c, i) => c >= (d.open[i] || c) ? '#e74c3c' : '#27ae60')
  const ohlc = d.open.map((o, i) => [o, d.close[i], d.low[i], d.high[i]])

  // ── 基础系列 ──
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

  // 资金曲线
  if (props.navData && props.navData.length > 1) {
    const navMap = new Map(props.navData.map(n => [n.date, n.total]))
    const scale = d.close[0] / props.navData[0].total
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

  // ── B/S 买卖点（回测信号：大头针红B/绿S，已成交实心、未成交半透明；实盘成交：钻石紫买/橙卖）──
  const bsScatter: any[] = []
  if (props.tradeMarks && props.tradeMarks.length > 0) {
    // 同一天多个标记（如同日买+卖）横向错开，避免重叠只显示一个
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
      bsScatter.push({
        value: [dates[idx], d.high[idx]],
        symbolOffset: [offsetX, 0],
        symbol: isLive ? 'diamond' : 'pin',
        symbolSize: isLive ? 14 : (isSkipped ? 20 : 28),
        itemStyle: isLive
          ? { color: baseColor, borderColor: '#fff', borderWidth: 1.5 }
          : (isSkipped
              ? { color: baseColor + '30', borderColor: baseColor, borderWidth: 1.5 }
              : { color: baseColor }),
        label: { show: true, formatter: m.signal === 'buy' ? 'B' : 'S',
                 color: isLive ? baseColor : (isSkipped ? baseColor : '#fff'),
                 fontSize: isLive ? 8 : (isSkipped ? 9 : 11), fontWeight: 'bold', position: 'inside' },
      })
    }
  }
  if (bsScatter.length > 0) {
    baseSeries.push({
      name: '买卖点', type: 'scatter', data: bsScatter,
      xAxisIndex: 0, yAxisIndex: 0, symbol: 'pin', symbolSize: 28,
      tooltip: {
        formatter: (p: any) => {
          const idx = p.dataIndex
          const m = props.tradeMarks?.[idx]
          if (!m) return ''
          const isLive = m.source === 'live'
          const label = isLive
            ? (m.signal === 'buy' ? '实盘买入成交' : '实盘卖出成交')
            : (m.signal === 'buy' ? '回测买入信号' : '回测卖出信号')
          const reason = (m as any).reason || ''
          const signalName = (m as any).signalName || ''
          const color = m.signal === 'buy' ? (isLive ? '#8e44ad' : '#e74c3c') : (isLive ? '#e67e22' : '#27ae60')
          let html = ''
          if (signalName) {
            html += `<div style="font-size:13px;font-weight:700;color:${color}">${signalName}</div>`
          }
          html += `<div style="font-size:12px;font-weight:600;color:${color}">${label}</div>`
          if (reason) html += `<div style="font-size:11px;color:#666">${reason}</div>`
          return html
        },
      },
      z: 10,
    })
  }

  // ── 箱体边界线段 ──
  const boxSegments: any[] = []
  if (props.pinSignals && props.pinSignals.length > 0) {
    for (const ps of props.pinSignals) {
      const centerIdx = findIdx(ps.box_center_date)
      const sigIdx = findIdx(ps.date)
      if (centerIdx < 0 || sigIdx < 0 || sigIdx <= centerIdx) continue
      const pin = props.pinBars?.find(x => String(x.date) === String(ps.box_center_date))
      if (!pin) continue
      const c = ps.type === 'sell' ? 'rgba(231,76,60,0.6)' : 'rgba(39,174,96,0.6)'
      boxSegments.push(
        [{ coord: [dates[centerIdx], pin.box_high], lineStyle: { color: c, type: 'dashed', width: 1 } },
         { coord: [dates[sigIdx], pin.box_high], lineStyle: { color: c, type: 'dashed', width: 1 } }],
        [{ coord: [dates[centerIdx], pin.box_low], lineStyle: { color: c, type: 'dashed', width: 1 } },
         { coord: [dates[sigIdx], pin.box_low], lineStyle: { color: c, type: 'dashed', width: 1 } }],
      )
    }
  }
  // 无买卖点的箱体：绘制 boxExpiry（默认 7）天有效期区间，超期未突破仍显示箱体
  if (props.pinBars) {
    const lastIdx = d.dates.length - 1
    const expiry = props.boxExpiry ?? 7
    for (const p of props.pinBars) {
      const centerIdx = findIdx(p.date)
      if (centerIdx < 0) continue
      if (props.pinSignals?.some(ps => String(ps.box_center_date) === String(p.date))) continue
      const endIdx = Math.min(centerIdx + expiry, lastIdx)
      const c = p.type === 'red' ? 'rgba(231,76,60,0.5)' : 'rgba(39,174,96,0.5)'
      boxSegments.push(
        [{ coord: [dates[centerIdx], p.box_high], lineStyle: { color: c, type: 'dashed', width: 1 } },
         { coord: [dates[endIdx], p.box_high], lineStyle: { color: c, type: 'dashed', width: 1 } }],
        [{ coord: [dates[centerIdx], p.box_low], lineStyle: { color: c, type: 'dashed', width: 1 } },
         { coord: [dates[endIdx], p.box_low], lineStyle: { color: c, type: 'dashed', width: 1 } }],
      )
    }
  }
  if (boxSegments.length > 0) {
    baseSeries[0].markLine = { silent: true, symbol: 'none', data: boxSegments }
  }

  // ── 形态标注：分段色块（黄金坑：拉升/横盘/挖坑；上下引：放量长上影 → 触发）──
  if (props.patternMarks && props.patternMarks.length > 0) {
    const areas: any[] = []
    const shadowLines: any[] = []
    const limitUpLines: any[] = []
    const addArea = (a: string | undefined, b: string | undefined,
                     color: string, text: string, pos: string) => {
      if (!a || !b) return          // 各策略标注字段不同，缺失的段不画
      const ia = findIdx(a)
      const ib = findIdx(b)
      if (ia < 0 || ib < 0 || ib < ia) return
      areas.push([
        {
          xAxis: dates[ia],
          itemStyle: { color },
          label: { show: true, position: pos, formatter: text, fontSize: 10, color: '#555', fontWeight: 'bold' },
        },
        { xAxis: dates[ib] },
      ])
    }
    for (const m of props.patternMarks) {
      addArea(m.pullback_start, m.pullback_peak, 'rgba(231,76,60,0.10)', '拉升', 'insideTop')
      addArea(m.platform_start, m.platform_end, 'rgba(41,128,185,0.14)', '横盘', 'insideTop')
      // 末端段：黄金坑是"挖坑"（灰、淡）；上下引是"放量长上影 → 回踩/震仓"（橙色、更实，
      // 因为形态日到买点日这段正是要核对的判别依据）
      const tailLabel = m.buy_kind === 'down' ? '上影→震仓'
        : (m.buy_kind === 'up' ? '上影→回踩' : '挖坑')
      const tailColor = m.buy_kind ? 'rgba(230,126,34,0.18)' : 'rgba(127,140,141,0.08)'
      addArea(m.shadow_date, m.buy_date, tailColor, tailLabel, 'insideBottom')
      const ish = m.shadow_date ? findIdx(m.shadow_date) : -1
      if (ish >= 0) {
        shadowLines.push([
          { coord: [dates[ish], 'min'], lineStyle: { color: 'rgba(230,126,34,0.8)', type: 'dashed', width: 1 } },
          { coord: [dates[ish], 'max'], lineStyle: { color: 'rgba(230,126,34,0.8)', type: 'dashed', width: 1 } },
        ])
      }
      // 前提条件的关键事件：前期涨停日（紫色虚线 + 文字），
      // 有了它才能在图上核对「涨停 → 缩量调整 → 放量长上影 → 触发」整条链
      const ilu = m.limit_up_date ? findIdx(m.limit_up_date) : -1
      if (ilu >= 0) {
        limitUpLines.push({
          xAxis: dates[ilu],
          label: {
            show: true, formatter: '涨停', position: 'insideEndTop',
            fontSize: 10, color: '#8e44ad', fontWeight: 'bold',
          },
          lineStyle: { color: 'rgba(142,68,173,0.75)', type: 'dashed', width: 1 },
        })
      }
    }
    if (areas.length) baseSeries[0].markArea = { silent: true, data: areas }
    const allLines = [...shadowLines, ...limitUpLines]
    if (allLines.length) {
      const prev = baseSeries[0].markLine?.data || []
      baseSeries[0].markLine = { silent: true, symbol: 'none', data: [...prev, ...allLines] }
    }
  }

  // ── 技术指标 ──
  const indicatorOption = computed(() => {
    if (props.indicator === 'ma') {
      // 双均线策略：用策略参数快慢线替代默认 MA5/10/20/60，并标注金叉/死叉交叉点
      if (props.maData) {
        const { fast_period: fp, slow_period: sp, fast, slow } = props.maData
        const crossPoints: any[] = []
        for (let i = 1; i < fast.length; i++) {
          const f0 = fast[i - 1], s0 = slow[i - 1], f1 = fast[i], s1 = slow[i]
          if (f0 == null || s0 == null || f1 == null || s1 == null) continue
          if (f0 <= s0 && f1 > s1) {
            crossPoints.push({ coord: [dates[i], f1], value: '金叉', itemStyle: { color: '#e74c3c' } })
          } else if (f0 >= s0 && f1 < s1) {
            crossPoints.push({ coord: [dates[i], f1], value: '死叉', itemStyle: { color: '#27ae60' } })
          }
        }
        return [
          {
            name: `MA${fp}`, type: 'line', data: fast, smooth: true, symbol: 'none',
            lineStyle: { width: 1.5, color: '#3498db' },
            markPoint: {
              symbol: 'circle', symbolSize: 9,
              label: { show: true, fontSize: 8, fontWeight: 'bold', color: '#fff', position: 'inside' },
              data: crossPoints,
            },
          },
          { name: `MA${sp}`, type: 'line', data: slow, smooth: true, symbol: 'none', lineStyle: { width: 1.5, color: '#f39c12' } },
        ]
      }
      return [
        { name: 'MA5', type: 'line', data: calcMA(d.close, 5), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#f39c12' } },
        { name: 'MA10', type: 'line', data: calcMA(d.close, 10), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#3498db' } },
        { name: 'MA20', type: 'line', data: calcMA(d.close, 20), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#9b59b6' } },
        { name: 'MA60', type: 'line', data: calcMA(d.close, 60), smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#1abc9c' } },
      ]
    }
    if (props.indicator === 'boll') {
      // 优先用策略实际参数的 bollData（对齐后端 indicators.bollinger，预热期为 null）；
      // 无 bollData（非 boll-band 手动切 BOLL）时前端 calcBOLL(20, 2) 兜底，两端口径一致
      const boll = props.bollData ? { mid: props.bollData.mid, upper: props.bollData.upper, lower: props.bollData.lower } : calcBOLL(d.close)
      const label = props.bollData ? `BOLL(${props.bollData.period},${props.bollData.devfactor})` : ''
      return [
        { name: label || 'BOLL_UPPER', type: 'line', data: boll.upper, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' } },
        { name: 'BOLL_MID', type: 'line', data: boll.mid, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' } },
        { name: 'BOLL_LOWER', type: 'line', data: boll.lower, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#27ae60' } },
      ]
    }
    return []
  })

  if (props.indicator === 'ma' || props.indicator === 'boll') {
    baseSeries.push(...(indicatorOption.value || []))
  }

  // ── 下方指标面板 ──
  let lowerSeries: any[] = []
  if (props.indicator === 'macd') {
    const macd = calcMACD(d.close)
    lowerSeries = [
      { name: 'DIF', type: 'line', data: macd.dif, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#3498db' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: 'DEA', type: 'line', data: macd.dea, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#f39c12' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: 'MACD', type: 'bar', data: macd.macd, xAxisIndex: 1, yAxisIndex: 1, barWidth: '50%', itemStyle: { color: (p: any) => p.value >= 0 ? '#e74c3c' : '#27ae60' } },
    ]
    // MACD 面板的品柱 R/G 圆点
    if (props.pinBars && props.pinBars.length > 0) {
      const scatterPins: any[] = []
      for (const p of props.pinBars) {
        const idx = findIdx(p.date)
        const mv = idx >= 0 && idx < macd.macd.length ? macd.macd[idx] : null
        if (mv == null) continue
        scatterPins.push({
          value: [dates[idx], mv],
          symbol: 'circle', symbolSize: 16,
          itemStyle: { color: p.type === 'red' ? '#e74c3c' : '#27ae60', borderColor: '#fff', borderWidth: 2 },
        })
      }
      if (scatterPins.length > 0) {
        lowerSeries.push({
          name: '品柱', type: 'scatter', data: scatterPins,
          xAxisIndex: 1, yAxisIndex: 1,
          symbol: 'circle', symbolSize: 16,
          label: {
            show: true,
            formatter: (p: any) => {
              const dt = scatterPins[p.dataIndex]?.value?.[0]
              const pi = props.pinBars?.find(x => String(x.date) === String(dt))
              return pi ? (pi.type === 'red' ? 'R' : 'G') : ''
            },
            color: '#fff', fontSize: 9, fontWeight: 'bold', position: 'inside',
          },
        })
      }
    }
  } else if (props.indicator === 'rsi') {
    const rsi = calcRSI(d.close)
    lowerSeries = [
      { name: 'RSI(14)', type: 'line', data: rsi, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '超买(70)', type: 'line', data: rsi.map(() => 70), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '超卖(30)', type: 'line', data: rsi.map(() => 30), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
    ]
  } else if (props.indicator === 'bias') {
    // 优先用策略实际参数的 biasData（对齐后端 indicators.sma），无则前端 calcBIAS(20) 兜底
    const bias = props.biasData ? props.biasData.bias : calcBIAS(d.close)
    const buyT = props.biasData ? props.biasData.buy_threshold : -6
    const sellT = props.biasData ? props.biasData.sell_threshold : 3
    lowerSeries = [
      { name: `BIAS(${props.biasData ? props.biasData.period : 20})`, type: 'line', data: bias, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: `超买(${sellT}%)`, type: 'line', data: bias.map(() => sellT), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: `超卖(${buyT}%)`, type: 'line', data: bias.map(() => buyT), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '0', type: 'line', data: bias.map(() => 0), symbol: 'none', lineStyle: { width: 1, color: '#888', type: 'dotted' }, xAxisIndex: 1, yAxisIndex: 1 },
    ]
  } else if (props.indicator === 'roc') {
    // 优先用策略实际参数的 rocData（对齐后端 indicators.roc），无则前端 calcROC(20) 兜底
    const rocData = props.rocData ? props.rocData.roc : calcROC(d.close)
    const buyT = props.rocData ? props.rocData.buy_threshold : 5
    const sellT = props.rocData ? props.rocData.sell_threshold : 5
    lowerSeries = [
      { name: `ROC(${props.rocData ? props.rocData.period : 20})`, type: 'line', data: rocData, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#e74c3c' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: `买入(${buyT}%)`, type: 'line', data: rocData.map(() => buyT), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: `卖出(-${sellT}%)`, type: 'line', data: rocData.map(() => -sellT), symbol: 'none', lineStyle: { width: 1, color: '#999', type: 'dashed' }, xAxisIndex: 1, yAxisIndex: 1 },
      { name: '0', type: 'line', data: rocData.map(() => 0), symbol: 'none', lineStyle: { width: 1, color: '#888', type: 'dotted' }, xAxisIndex: 1, yAxisIndex: 1 },
    ]
  }

  const hasLower = lowerSeries.length > 0
  const VOL_H = 80, IND_H = 70, SLIDER_HEIGHT = 22, sliderBottom = 4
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
    grids.push({ left: '6%', right: '6%', bottom: BOTTOM_SPACE + VOL_H, height: IND_H })
    xAxes.push({ type: 'category', data: dates, gridIndex: 1, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: false } })
    yAxes.push({ type: 'value', gridIndex: 1, axisLabel: { fontSize: 10 }, splitLine: { show: false }, scale: true })
    grids.push({ left: '6%', right: '6%', bottom: BOTTOM_SPACE, height: VOL_H })
    xAxes.push({ type: 'category', data: dates, gridIndex: 2, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: true, fontSize: 10, color: '#999' } })
    yAxes.push({ type: 'value', gridIndex: 2, axisLabel: { fontSize: 10, show: false }, splitLine: { show: false } })
  } else {
    grids.push({ left: '6%', right: '6%', bottom: BOTTOM_SPACE, height: VOL_H })
    xAxes.push({ type: 'category', data: dates, gridIndex: 1, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { show: true, fontSize: 10, color: '#999' } })
    yAxes.push({ type: 'value', gridIndex: 1, axisLabel: { fontSize: 10, show: false }, splitLine: { show: false } })
  }

  chart.setOption({
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'cross' },
      formatter: (params: any[]) => {
        const k = params.find((p: any) => p.seriesName === '')
        if (k) {
          const i = k.dataIndex
          if (i >= 0 && i < d.open.length) {
            const o = d.open[i], c = d.close[i], h = d.high[i], l = d.low[i], v = d.volume[i], a = (d.amount || [])[i] || 0
            const pre = i > 0 ? d.close[i - 1] : o
            const ch = c - pre, cp = pre ? (ch / pre * 100) : 0
            const fv = props.floatVolume || 0
            const tr = fv > 0 ? (v / fv * 100) : 0
            const fmtA = (x: number) => x >= 1e8 ? (x / 1e8).toFixed(2) + '亿' : x >= 1e4 ? (x / 1e4).toFixed(0) + '万' : x.toFixed(0)
            return `<div style="font-size:12px;font-weight:600">${k.axisValue}</div>
              <div>开盘价: <b>${o.toFixed(2)}</b>　最高价: <b>${h.toFixed(2)}</b></div>
              <div>收盘价: <b>${c.toFixed(2)}</b>　最低价: <b>${l.toFixed(2)}</b></div>
              <div>涨跌额: <b style="color:${ch>=0?'#e74c3c':'#27ae60'}">${ch>=0?'+':''}${ch.toFixed(2)}</b>　涨跌幅: <b style="color:${cp>=0?'#e74c3c':'#27ae60'}">${cp>=0?'+':''}${cp.toFixed(2)}%</b></div>
              <div>成交量: ${v >= 1e8 ? (v/1e8).toFixed(2)+'亿股' : v >= 1e4 ? (v/1e4).toFixed(0)+'万股' : v+'股'}　成交额: ${fmtA(a)}</div>
              ${fv > 0 ? `<div>换手率: <b>${tr.toFixed(2)}%</b></div>` : ''}`
          }
        }
        return params.map((p: any) => `${p.marker} ${p.seriesName}: ${typeof p.value === 'number' ? p.value.toFixed(2) : p.value}`).join('<br/>')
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
      { type: 'slider', xAxisIndex: hasLower ? [0, 1, 2] : [0, 1], bottom: sliderBottom, height: SLIDER_HEIGHT,
        borderColor: '#ddd', fillerColor: 'rgba(26,115,232,0.12)',
        start: Math.max(0, 100 - Math.round(120 / d.close.length * 100)), end: 100 },
    ],
    series: [...baseSeries, ...lowerSeries],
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
watch(() => props.indicator, () => { if (chart) render() })
watch(() => props.navData, () => { if (chart) render() }, { deep: true })
watch(() => props.tradeMarks, () => { if (chart) render() }, { deep: true })
watch(() => props.pinBars, () => { if (chart) render() }, { deep: true })
watch(() => props.patternMarks, () => { if (chart) render() }, { deep: true })
watch(() => props.pinSignals, () => { if (chart) render() }, { deep: true })
watch(() => props.maData, () => { if (chart) render() }, { deep: true })
watch(() => props.bollData, () => { if (chart) render() }, { deep: true })
watch(() => props.biasData, () => { if (chart) render() }, { deep: true })
watch(() => props.rocData, () => { if (chart) render() }, { deep: true })
</script>

<template>
  <div ref="container" class="chart-container"></div>
</template>

<style scoped>
.chart-container { width: 100%; height: 420px; }
</style>
