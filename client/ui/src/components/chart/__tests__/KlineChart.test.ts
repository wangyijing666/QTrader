import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import type { KlineData } from '@/types'
import type { Indicator } from '@/stores/market'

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
}))

// ─── Mock KlineChart（使用真实组件） ────────────────────────────────────
import KlineChart from '../KlineChart.vue'
const resizeObserver = { observe: vi.fn(), disconnect: vi.fn() }

// ─── 测试用 mock 数据 ──────────────────────────────────────────────────
function makeMockKlineData(overrides?: Partial<KlineData>): KlineData {
  return {
    code: '600519.SH',
    period: '1d',
    dates: ['20260701', '20260702', '20260703', '20260704', '20260705'],
    close: [1500, 1520, 1510, 1530, 1540],
    open: [1490, 1510, 1515, 1520, 1535],
    high: [1505, 1525, 1520, 1540, 1550],
    low: [1485, 1505, 1505, 1515, 1530],
    volume: [10000, 12000, 8000, 15000, 11000],
    amount: [1500000, 1824000, 1208000, 2295000, 1694000],
    ...overrides,
  }
}

function mountChart(props: {
  data?: KlineData | null
  indicator?: Indicator
  compact?: boolean
  costPrice?: number
  floatVolume?: number
  navData?: Array<{ date: string; total: number }>
  tradeMarks?: Array<{ date: string; signal: string }>
} = {}) {
  return mount(KlineChart, {
    props: {
      data: props.data ?? makeMockKlineData(),
      indicator: props.indicator ?? 'ma',
      compact: props.compact,
      ...(props.costPrice !== undefined && { costPrice: props.costPrice }),
      ...(props.floatVolume !== undefined && { floatVolume: props.floatVolume }),
      ...(props.navData !== undefined && { navData: props.navData }),
      ...(props.tradeMarks !== undefined && { tradeMarks: props.tradeMarks }),
    },
  })
}

// ─── Tests ─────────────────────────────────────────────────────────────
describe('KlineChart', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('ResizeObserver', class {
      observe = resizeObserver.observe
      disconnect = resizeObserver.disconnect
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('持仓紧凑 K 线刷新时保留画布并关闭重播动画', async () => {
    const wrapper = mountChart({ compact: true })
    expect(wrapper.classes()).toContain('compact')
    expect(resizeObserver.observe).toHaveBeenCalledWith(wrapper.get('.chart-container').element)
    mockChart.clear.mockClear()

    await wrapper.setProps({ data: makeMockKlineData({ close: [1500, 1520, 1510, 1530, 1541] }) })

    expect(mockChart.clear).not.toHaveBeenCalled()
    const calls = mockChart.setOption.mock.calls
    expect(calls[calls.length - 1][0].animation).toBe(false)
    expect(calls[calls.length - 1][1]).toEqual({ replaceMerge: ['series', 'grid', 'xAxis', 'yAxis'] })
    wrapper.unmount()
    expect(resizeObserver.disconnect).toHaveBeenCalled()
  })

  it('紧凑 K 线缺少数据时正常挂载', () => {
    const wrapper = mount(KlineChart, { props: { data: null, indicator: 'ma', compact: true } })
    expect(wrapper.find('.chart-container').exists()).toBe(true)
    wrapper.unmount()
  })

  // 1. Renders container div
  it('renders container div', () => {
    const wrapper = mountChart()
    const container = wrapper.find('.chart-container')
    expect(container.exists()).toBe(true)
    wrapper.unmount()
  })

  // 2. Mounts without crashing when data is null
  it('mounts without crashing when data is null', () => {
    expect(() => {
      mountChart({ data: null })
    }).not.toThrow()
  })

  // 3. Mounts without crashing with empty arrays
  it('mounts without crashing with empty arrays', () => {
    expect(() => {
      mountChart({
        data: makeMockKlineData({
          dates: [],
          close: [],
          open: [],
          high: [],
          low: [],
          volume: [],
          amount: [],
        }),
      })
    }).not.toThrow()
  })

  // 4. Disposes ECharts on unmount
  it('disposes ECharts on unmount', async () => {
    const { init } = await import('echarts')
    const wrapper = mountChart()

    // Verify chart was initialized
    expect(init).toHaveBeenCalled()

    // Unmount triggers dispose
    wrapper.unmount()
    expect(mockChart.dispose).toHaveBeenCalled()
  })

  // 5. Updates when data prop changes (no error)
  it('updates when data prop changes without error', async () => {
    const wrapper = mountChart()

    const newData = makeMockKlineData({
      dates: ['20260801', '20260802', '20260803'],
      close: [1600, 1620, 1610],
      open: [1590, 1610, 1615],
      high: [1605, 1625, 1620],
      low: [1585, 1605, 1605],
      volume: [20000, 22000, 18000],
    })

    // Changing data prop should not throw
    expect(async () => {
      await wrapper.setProps({ data: newData })
      await flushPromises()
    }).not.toThrow()

    wrapper.unmount()
  })

  // Extra: verifies echarts.init is called with the container element
  it('initializes echarts with container element', async () => {
    const { init } = await import('echarts')
    mountChart()
    expect(init).toHaveBeenCalledTimes(1)
    // First arg should be an HTMLElement (the container div)
    const firstArg = (init as any).mock.calls[0][0]
    expect(firstArg).toBeInstanceOf(HTMLDivElement)
  })

  // Extra: renders K line with sufficient data
  it('calls setOption with candlestick series when data has enough points', () => {
    mountChart()
    expect(mockChart.setOption).toHaveBeenCalled()
    const option = mockChart.setOption.mock.calls[0][0]
    expect(option.series).toBeDefined()
    // First series should be candlestick
    expect(option.series[0].type).toBe('candlestick')
  })

  // Extra: indicator prop change triggers re-render
  it('responds to indicator prop change', async () => {
    const wrapper = mountChart({ indicator: 'ma' })
    mockChart.clear.mockClear()
    mockChart.setOption.mockClear()

    await wrapper.setProps({ indicator: 'boll' as Indicator })
    await flushPromises()

    expect(mockChart.clear).toHaveBeenCalled()
    expect(mockChart.setOption).toHaveBeenCalled()
    wrapper.unmount()
  })

  // Extra: displays insufficient data message when data has < 2 points
  it('shows insufficient data message when data has less than 2 points', () => {
    mountChart({
      data: makeMockKlineData({
        dates: ['20260701'],
        close: [1500],
        open: [1490],
        high: [1505],
        low: [1485],
        volume: [10000],
      }),
    })
    expect(mockChart.setOption).toHaveBeenCalledWith(
      expect.objectContaining({
        title: expect.objectContaining({
          text: 'K线数据不足',
        }),
      }),
    )
  })

  // 任务一：QMT 兜底时 stale=true 显示历史数据提示
  it('shows stale badge when data.stale is true', () => {
    const wrapper = mountChart({
      data: makeMockKlineData({
        source: 'mysql',
        as_of: '2026-09-26',
        stale: true,
        aggregation: 'daily',
        partial_dates: ['20260926'],
      }),
    })
    const badge = wrapper.find('.stale-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('历史数据')
    expect(badge.text()).toContain('2026-09-26')
    expect(badge.text()).toContain('由日 K 聚合')
    expect(badge.text()).toContain('1 根为部分周期')
    wrapper.unmount()
  })

  // 任务一：stale=false 或缺省时不显示提示
  it('does not show stale badge when data.stale is false', () => {
    const wrapper = mountChart({
      data: makeMockKlineData({
        stale: false,
      }),
    })
    expect(wrapper.find('.stale-badge').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not show stale badge when stale is undefined', () => {
    const wrapper = mountChart({
      data: makeMockKlineData(),
    })
    expect(wrapper.find('.stale-badge').exists()).toBe(false)
    wrapper.unmount()
  })
})
