import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import type { FiveDayData, FiveDayItem } from '@/types'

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

// ─── Mock FiveDayChart（使用真实组件） ──────────────────────────────────
import FiveDayChart from '../FiveDayChart.vue'
const resizeObserver = { observe: vi.fn(), disconnect: vi.fn() }

// ─── 测试用 mock 数据 ──────────────────────────────────────────────────
function makeMockFiveDayItem(overrides?: Partial<FiveDayItem>): FiveDayItem {
  const prices: (number | null)[] = Array.from({ length: 240 }, (_, i) => 1500 + i * 0.5)
  const avg_prices: (number | null)[] = Array.from({ length: 240 }, (_, i) => 1500 + i * 0.3)
  const volumes: (number | null)[] = Array.from({ length: 240 }, () => 1000)

  return {
    date: '0713',
    weekday: '周一',
    prices,
    avg_prices,
    volumes,
    ...overrides,
  }
}

function makeMockFiveDayData(overrides?: Partial<FiveDayData>): FiveDayData {
  return {
    code: '600519.SH',
    pre_close: 1500,
    days: [
      makeMockFiveDayItem({ date: '0709', weekday: '周三' }),
      makeMockFiveDayItem({ date: '0710', weekday: '周四' }),
      makeMockFiveDayItem({ date: '0711', weekday: '周五' }),
      makeMockFiveDayItem({ date: '0712', weekday: '周一' }),
      makeMockFiveDayItem({ date: '0713', weekday: '周二' }),
    ],
    ...overrides,
  }
}

function mountChart(props: {
  data?: FiveDayData | null
  compact?: boolean
  macdOn?: boolean
  nineOn?: boolean
  nineFullOn?: boolean
} = {}) {
  return mount(FiveDayChart, {
    props: {
      data: props.data ?? makeMockFiveDayData(),
      compact: props.compact,
      macdOn: props.macdOn,
      nineOn: props.nineOn,
      nineFullOn: props.nineFullOn,
    },
  })
}

// ─── Tests ─────────────────────────────────────────────────────────────
describe('FiveDayChart', () => {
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

  it('持仓紧凑五日图刷新时保留画布并关闭重播动画', async () => {
    const wrapper = mountChart({ compact: true })
    const container = wrapper.get('.chart-container')
    expect(container.classes()).toContain('compact')
    expect(resizeObserver.observe).toHaveBeenCalledWith(container.element)
    mockChart.clear.mockClear()

    await wrapper.setProps({ data: makeMockFiveDayData({ pre_close: 1499 }) })

    expect(mockChart.clear).not.toHaveBeenCalled()
    const calls = mockChart.setOption.mock.calls
    expect(calls[calls.length - 1][0].animation).toBe(false)
    expect(calls[calls.length - 1][1]).toEqual({ replaceMerge: ['series', 'grid', 'xAxis', 'yAxis'] })
    wrapper.unmount()
    expect(resizeObserver.disconnect).toHaveBeenCalled()
  })

  it('历史五日分时标明来源和截止日，更新数据时保留画布', async () => {
    const wrapper = mountChart({ data: makeMockFiveDayData({ source: 'tdx_file', as_of: '20261023', stale: true }) })
    const container = wrapper.get('.chart-container').element

    expect(wrapper.get('.stale-badge').text()).toBe('历史分时（截至 2026-10-23）')
    expect(wrapper.get('.five-day-source').text()).toBe('通达信')

    await wrapper.setProps({ data: makeMockFiveDayData() })

    expect(wrapper.find('.stale-badge').exists()).toBe(false)
    expect(wrapper.get('.chart-container').element).toBe(container)
    wrapper.unmount()
  })

  it('盘中 QMT 五日图只有上一交易日时仍展示末根的实际时间', () => {
    const archived = { source: 'qmt_shared' as const, trade_date: '20261218',
      last_minute_at: '2026-12-18T15:00:00+08:00' }
    const wrapper = mountChart({ data: { ...makeMockFiveDayData(), ...archived } })

    expect(wrapper.get('.five-day-source').text()).toBe('国金 QMT')
    expect(wrapper.get('.five-day-minute').text()).toBe('末根 2026-12-18 15:00:00')
    expect(mockChart.setOption.mock.lastCall![0].series[0].markLine.data[0].label.position).toBe('insideEndTop')
    wrapper.unmount()
  })

  it('紧凑五日图缺少数据时正常挂载', () => {
    const wrapper = mount(FiveDayChart, { props: { data: null, compact: true } })
    expect(wrapper.find('.chart-container').exists()).toBe(true)
    wrapper.unmount()
  })

  it('没取得末日昨收仍按真实价格缩放，紧凑图清空时撤下旧行情', async () => {
    const prices = [null, 3.761, 3.762, null]
    const wrapper = mountChart({ compact: true, data: makeMockFiveDayData({
      code: '510300.SH', pre_close: null, days: [makeMockFiveDayItem({ prices, avg_prices: [] })],
    }) })

    const option = mockChart.setOption.mock.lastCall![0]
    expect(option.yAxis[0].min).toBeGreaterThan(3.75)
    expect(option.yAxis[0].max).toBeLessThan(3.77)
    expect(option.yAxis[0].axisLabel.formatter(3.761)).toBe('3.761')
    expect(option.series[0].markLine.data).toEqual([])
    expect(wrapper.text()).toContain('末日昨收未取得')
    expect(option.series[0].data.slice(0, 4)).toEqual(prices)

    await wrapper.setProps({ data: null })
    expect(mockChart.clear).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('MACD 只使用连续真实分钟，缺口后重新预热', () => {
    const prices = Array.from({ length: 90 }, (_, index) => index < 35 || index > 39 ? 10 + index / 100 : null)
    const wrapper = mountChart({ macdOn: true, data: makeMockFiveDayData({
      pre_close: 10, days: [makeMockFiveDayItem({ prices, avg_prices: [] })],
    }) })

    const option = mockChart.setOption.mock.lastCall![0]
    const hist = option.series.find((line: { name: string }) => line.name === 'MACD').data
    expect(hist[33].value).toBeTypeOf('number')
    expect(hist[35].value).toBeNull()
    expect(hist[72].value).toBeNull()
    expect(hist[73].value).toBeTypeOf('number')
    expect(hist[90].value).toBeNull()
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

  // 3. Mounts with empty days array
  it('mounts with empty days array', () => {
    expect(() => {
      mountChart({
        data: makeMockFiveDayData({ days: [] }),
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

  // 5. Shows insufficient data message when days is empty
  it('shows insufficient data message when days is empty', () => {
    mountChart({
      data: makeMockFiveDayData({ days: [] }),
    })
    expect(mockChart.setOption).toHaveBeenCalledWith(
      expect.objectContaining({
        title: expect.objectContaining({
          text: '5日数据不足',
        }),
      }),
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

  // 7. Calls setOption with valid data
  it('calls setOption with data when days are provided', () => {
    mountChart()
    expect(mockChart.setOption).toHaveBeenCalled()
    const option = mockChart.setOption.mock.calls[0][0]
    expect(option.xAxis).toBeDefined()
    expect(option.series).toBeDefined()
  })
})
