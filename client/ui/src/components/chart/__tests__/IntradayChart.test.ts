import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import type { IntradayData, IntradayMlProbability } from '@/types'

// ─── Mock ECharts ──────────────────────────────────────────────────────
const mockChart = {
  setOption: vi.fn(),
  clear: vi.fn(),
  dispose: vi.fn(),
  resize: vi.fn(),
  on: vi.fn(),
  off: vi.fn(),
}

vi.mock('echarts', () => ({
  init: vi.fn(() => mockChart),
  default: { init: vi.fn(() => mockChart) },
  graphic: {
    LinearGradient: vi.fn(() => ({})),
  },
}))

// ─── Mock IntradayChart（使用真实组件） ──────────────────────────────────
import IntradayChart from '../IntradayChart.vue'

// ─── 测试用 mock 数据 ──────────────────────────────────────────────────
function makeMockIntradayData(overrides?: Partial<IntradayData>): IntradayData {
  return {
    code: '600519.SH',
    pre_close: 1500,
    times: ['0931', '0932', '0933', '0934', '0935'],
    prices: [1500, 1505, 1502, 1508, 1510],
    avg_prices: [1500, 1502.5, 1502.3, 1503.8, 1505],
    volumes: [1000, 1200, 800, 1500, 1100],
    amounts: [1500000, 1806000, 1201600, 2262000, 1661000],
    opens: [1498, 1502, 1503, 1505, 1509],
    ...overrides,
  }
}

function mountChart(props: {
  data?: IntradayData | null
  compact?: boolean
  macdOn?: boolean
  nineOn?: boolean
  nineFullOn?: boolean
  mlProbability?: IntradayMlProbability
  tradeMarks?: Array<{ time: string; signal: string; reason?: string; price?: number }>
} = {}) {
  return mount(IntradayChart, {
    props: {
      data: props.data === undefined ? makeMockIntradayData() : props.data,
      compact: props.compact,
      macdOn: props.macdOn,
      nineOn: props.nineOn,
      nineFullOn: props.nineFullOn,
      tradeMarks: props.tradeMarks,
      mlProbability: props.mlProbability,
    },
  })
}

// ─── Tests ─────────────────────────────────────────────────────────────
describe('IntradayChart', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  // 1. Renders container div
  it('renders container div', () => {
    const wrapper = mountChart()
    const container = wrapper.find('.chart-container')
    expect(container.exists()).toBe(true)
    wrapper.unmount()
  })

  it('昨收缺失时不显示零涨幅，三位报价保留到厘', () => {
    const wrapper = mountChart({ data: makeMockIntradayData({
      pre_close: null, prices: [2.411, 2.412, 2.413, 2.416, 2.418],
    }) })
    expect(wrapper.get('.po-price').text()).toBe('2.418')
    expect(wrapper.get('.po-pct').text()).toContain('昨收缺失')
    expect(wrapper.text()).not.toContain('+0.00%')
    expect(mockChart.setOption.mock.calls[0][0].yAxis[0].axisLabel.formatter(2.411)).toBe('2.411')
    wrapper.unmount()
  })

  it('行情撤下后清除画布，避免旧股票图形留在空态后方', async () => {
    const wrapper = mountChart()
    expect(mockChart.setOption).toHaveBeenCalledTimes(1)
    await wrapper.setProps({ data: null })
    expect(mockChart.clear).toHaveBeenCalledTimes(1)
    await wrapper.setProps({ data: makeMockIntradayData() })
    expect(mockChart.setOption.mock.lastCall?.[1]?.notMerge).toBe(true)
    wrapper.unmount()
  })

  // 2. Mounts without crashing when data is null/undefined
  it('mounts without crashing when data is null', () => {
    expect(() => {
      mountChart({ data: null })
    }).not.toThrow()
  })

  // 3. Disposes ECharts on unmount
  it('disposes ECharts on unmount', async () => {
    const { init } = await import('echarts')
    const wrapper = mountChart()

    // Verify chart was initialized
    expect(init).toHaveBeenCalled()

    // Unmount triggers dispose
    wrapper.unmount()
    expect(mockChart.dispose).toHaveBeenCalled()
  })

  // 4. Mounts with mock intraday data
  it('mounts with mock intraday data', () => {
    const wrapper = mountChart()
    expect(mockChart.setOption).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('持仓紧凑图用真实成交价标记，不绘制成交量副图', () => {
    const wrapper = mountChart({
      compact: true,
      tradeMarks: [{ time: '09:33', signal: 'sell', price: 1502.5 }],
    })
    const calls = mockChart.setOption.mock.calls
    const option = calls[calls.length - 1][0]
    expect(option.animation).toBe(false)
    expect(option.grid).toHaveLength(1)
    expect(option.series.map((series: { name: string }) => series.name)).toEqual(['价格', '分时均价', '买卖点'])
    expect(option.series.at(-1).data[0].value).toEqual(['09:33', 1502.5])
    wrapper.unmount()
  })

  // 5. Mounts with empty intraday arrays (insufficient data message)
  it('shows insufficient data message when prices has less than 2 points', () => {
    mountChart({
      data: makeMockIntradayData({
        times: ['0931'],
        prices: [1500],
        avg_prices: [1500],
        volumes: [1000],
        amounts: [1500000],
        opens: [1498],
      }),
    })
    expect(mockChart.setOption).toHaveBeenCalledWith(
      expect.objectContaining({
        title: expect.objectContaining({
          text: '分时数据不足',
        }),
      }),
      true,
    )
  })

  // 6. Initializes echarts with container element
  it('initializes echarts with container element', async () => {
    const { init } = await import('echarts')
    mountChart()
    expect(init).toHaveBeenCalledTimes(1)
    const firstArg = (init as any).mock.calls[0][0]
    expect(firstArg).toBeInstanceOf(HTMLDivElement)
  })

  // 7. Renders wrapper div
  it('renders the intraday-wrap wrapper div', () => {
    const wrapper = mountChart()
    const wrap = wrapper.find('.intraday-wrap')
    expect(wrap.exists()).toBe(true)
    wrapper.unmount()
  })

  // 8. QMT 兜底（stale=true）显示历史数据提示
  it('shows stale badge when data.stale is true', () => {
    const wrapper = mountChart({
      data: makeMockIntradayData({ source: 'mysql', as_of: '20260926', stale: true }),
    })
    const badge = wrapper.find('.stale-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('历史数据')
    expect(badge.text()).toContain('2026-09-26')  // as_of 紧凑格式被格式化
    wrapper.unmount()
  })

  it('历史报价与日期同框，给纵轴和缩放条留出独立空间且不平滑价格', () => {
    const wrapper = mountChart({ data: makeMockIntradayData({ stale: true, trade_date: '20260926' }) })
    const meta = wrapper.get('.intraday-meta')
    expect(meta.text()).toContain('1510.00')
    expect(meta.text()).toContain('2026-09-26')
    const option = mockChart.setOption.mock.lastCall![0]
    expect(option.grid[0].left).toBeGreaterThanOrEqual(46)
    expect(option.grid[1].bottom).toBeGreaterThan(option.dataZoom[1].height + option.dataZoom[1].bottom)
    expect(option.series[0].markLine.label.position).toBe('insideEndTop')
    expect(option.series[0].smooth).toBe(false)
    expect(option.legend.type).toBe('scroll')
    expect(option.tooltip.confine).toBe(true)
    wrapper.unmount()
  })

  it('分钟来源存在冲突时标明时刻与未补齐的量价', async () => {
    const wrapper = mountChart({ data: makeMockIntradayData({ ohlcv_conflicts: ['0931', '0933'] }) })
    expect(wrapper.get('.minute-conflict').text()).toContain('09:31、09:33')
    expect(wrapper.get('.minute-conflict').text()).toContain('未补齐')
    await wrapper.setProps({ data: makeMockIntradayData() })
    expect(wrapper.find('.minute-conflict').exists()).toBe(false)
    wrapper.unmount()
  })

  // 9. stale=false 时不显示提示
  it('does not show stale badge when data.stale is false', () => {
    const wrapper = mountChart({ data: makeMockIntradayData({ stale: false }) })
    expect(wrapper.find('.stale-badge').exists()).toBe(false)
    wrapper.unmount()
  })

  // 10. stale 缺省时不显示提示
  it('does not show stale badge when stale is undefined', () => {
    const wrapper = mountChart()
    expect(wrapper.find('.stale-badge').exists()).toBe(false)
    wrapper.unmount()
  })

  // 11. 回归：切换 MACDFS / 九转 必须带 replaceMerge。
  //     合并模式（setOption 无第二参数）不会移除新配置里没有的 series/grid，
  //     取消勾选时 DIF/DEA/MACD 线与多余副图 grid 会残留（表现为"取消不刷新"）。
  it('re-renders with replaceMerge so unchecking MACDFS/nine removes their series', async () => {
    const wrapper = mountChart({ macdOn: true, nineOn: true, data: makeMockIntradayData({ seed_prices: Array(26).fill(1500) }) })
    await wrapper.vm.$nextTick()

    mockChart.setOption.mockClear()
    await wrapper.setProps({ macdOn: false, nineOn: false })
    await wrapper.vm.$nextTick()

    expect(mockChart.setOption).toHaveBeenCalled()
    const calls = mockChart.setOption.mock.calls
    const lastCall = calls[calls.length - 1]!
    expect(lastCall[1]).toMatchObject({ replaceMerge: ['series', 'grid', 'xAxis', 'yAxis'] })

    wrapper.unmount()
  })

  it('同股同日静默更新成交量及概率，保留图轴和缩放', async () => {
    const { init } = await import('echarts')
    const data = makeMockIntradayData({ trade_date: '2026-11-25' })
    const probability = {
      buy_threshold: 0.83, sell_threshold: 0.88,
      points: [{ time: '09:35', buy_prob: 0.32, sell_prob: 0.42 }],
    }
    const wrapper = mountChart({ data, mlProbability: probability })
    const first = mockChart.setOption.mock.lastCall![0]
    const container = wrapper.get('.chart-container').element

    await wrapper.setProps({
      data: { ...data, volumes: [1000, 1200, 800, 1500, 1800] },
      mlProbability: { ...probability, points: [{ time: '09:35', buy_prob: 0.35, sell_prob: 0.45 }] },
    })

    const [updated, options] = mockChart.setOption.mock.lastCall!
    expect(mockChart.setOption).toHaveBeenCalledTimes(2)
    expect(options).toMatchObject({ notMerge: false, replaceMerge: ['series'] })
    expect(updated.animation).toBe(false)
    expect(updated.dataZoom).toBeUndefined()
    expect(updated.series[0].id).toBe(first.series[0].id)
    expect(updated.series[2].data[4].value).toBe(1800)
    expect(updated.series[3].data[4]).toBe(35)
    expect(wrapper.get('.chart-container').element).toBe(container)
    expect(init).toHaveBeenCalledTimes(1)
    expect(mockChart.clear).not.toHaveBeenCalled()
    expect(mockChart.dispose).not.toHaveBeenCalled()

    await wrapper.setProps({ data: { ...data, trade_date: '2026-11-26' } })
    expect(mockChart.setOption.mock.lastCall![1]).toMatchObject({ notMerge: true })
    expect(mockChart.setOption.mock.lastCall![0].dataZoom).toHaveLength(2)
    wrapper.unmount()
  })

  it('ML 概率副图与 MACDFS 共用时间轴，显示双阈值和缺失分钟，关闭后移除', async () => {
    const wrapper = mountChart({ macdOn: true, data: makeMockIntradayData({ seed_prices: Array(26).fill(1500) }) })
    await wrapper.setProps({ mlProbability: {
      buy_threshold: 0.83, sell_threshold: 0.88,
      points: [
        { time: '09:31', buy_prob: 0.5, sell_prob: 0.2 },
        { time: '09:33', buy_prob: 0.7, sell_prob: 0.75 },
      ],
    } })

    const calls = mockChart.setOption.mock.calls
    const option = calls[calls.length - 1]![0]
    const buy = option.series.find((entry: { name: string }) => entry.name === '买入概率')
    const sell = option.series.find((entry: { name: string }) => entry.name === '卖出概率')
    expect(option.grid).toHaveLength(4)
    expect(option.xAxis[3].data).toEqual(option.xAxis[0].data)
    expect(option.yAxis[3]).toMatchObject({ min: 0, max: 100 })
    expect(option.dataZoom[0].xAxisIndex).toEqual([0, 1, 2, 3])
    expect(buy.data.slice(0, 4)).toEqual([50, null, 70, null])
    expect(sell.data.slice(0, 4)).toEqual([20, null, 75, null])
    expect(buy.markLine.data[0].yAxis).toBeCloseTo(83)
    expect(sell.markLine.data[0].yAxis).toBeCloseTo(88)
    expect(option.tooltip.formatter([{ dataIndex: 2 }])).toContain('75.0%')

    await wrapper.setProps({ mlProbability: undefined })
    const removed = calls[calls.length - 1]![0]
    expect(removed.grid).toHaveLength(3)
    expect(removed.series.map((entry: { name: string }) => entry.name)).not.toContain('买入概率')
    expect(removed.dataZoom[0].xAxisIndex).toEqual([0, 1, 2])
    wrapper.unmount()
  })

  // 12. tradeMarks → 渲染「买卖点」scatter 序列
  it('renders trade marks scatter series when tradeMarks provided', () => {
    const wrapper = mountChart({
      tradeMarks: [{ time: '09:33', signal: 'buy', reason: '顺势偏强：均价偏离看跌' }],
    })
    const calls = mockChart.setOption.mock.calls
    const opt: any = calls[calls.length - 1]![0]
    const markSeries = (opt.series || []).find((s: any) => s.name === '买卖点')
    expect(markSeries).toBeTruthy()
    expect(markSeries.type).toBe('scatter')
    wrapper.unmount()
  })

  // 13. tooltip 显示买卖点理由（reason）
  it('tooltip shows trade mark reason', () => {
    mountChart({
      tradeMarks: [{ time: '09:33', signal: 'buy', reason: '顺势偏强：均价偏离看跌' }],
    })
    const calls = mockChart.setOption.mock.calls
    const opt: any = calls[calls.length - 1]![0]
    const html = opt.tooltip.formatter([{ dataIndex: 2 }])  // times[2] = 09:33
    expect(html).toContain('顺势偏强')
    expect(html).toContain('买入信号')
  })

  it('同一分钟保留全部成交、实际价格与原因，外部文本只按纯文字展示', () => {
    const wrapper = mountChart({ tradeMarks: [
      { time: '09:33', signal: 'buy', price: 1481.123, reason: '开仓 <目标>' },
      { time: '09:33', signal: 'sell', price: 1530.01, reason: '平仓 & 止盈' },
      { time: '09:33', signal: 'buy', price: 1530.01 },
    ] })
    const opt = mockChart.setOption.mock.calls[0][0]
    const marks = opt.series.find((s: { name: string }) => s.name === '买卖点').data
    expect(marks.map((m: { value: [string, number] }) => m.value)).toEqual([
      ['09:33', 1481.123], ['09:33', 1530.01], ['09:33', 1530.01],
    ])
    expect(opt.yAxis[0].min).toBeLessThan(1481.123)
    expect(opt.yAxis[0].max).toBeGreaterThan(1530.01)
    expect(marks[1].symbolOffset).not.toEqual(marks[2].symbolOffset)
    const html = opt.tooltip.formatter([{ dataIndex: 2 }])
    expect(html.match(/买入成交/g)).toHaveLength(2)
    expect(html).toContain('卖出成交')
    expect(html).toContain('1481.123')
    expect(html).toContain('1530.01')
    expect(html).toContain('开仓 &lt;目标&gt;')
    expect(html).toContain('平仓 &amp; 止盈')
    wrapper.unmount()
  })

  // 14. tradeMarks 内容未变（仅新数组引用）→ 不重绘
  //     回归背景（2026-10-09）：父组件每 15s 轮询会用新数组替换成交列表，
  //     标记虽同名同值但引用变化，原 watch（deep + 清指纹）无条件重绘 → 图表周期性闪烁
  it('does not re-render when tradeMarks content is unchanged', async () => {
    const wrapper = mountChart({
      tradeMarks: [{ time: '09:33', signal: 'buy', reason: 'r' }],
    })
    mockChart.setOption.mockClear()

    await wrapper.setProps({ tradeMarks: [{ time: '09:33', signal: 'buy', reason: 'r' }] })

    expect(mockChart.setOption).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  // 15. tradeMarks 内容变化 → 照常重绘
  it('re-renders when tradeMarks content changes', async () => {
    const wrapper = mountChart({
      tradeMarks: [{ time: '09:33', signal: 'buy', reason: 'r' }],
    })
    mockChart.setOption.mockClear()

    await wrapper.setProps({ tradeMarks: [{ time: '10:30', signal: 'sell', reason: 'r' }] })

    expect(mockChart.setOption).toHaveBeenCalled()
    wrapper.unmount()
  })
})
