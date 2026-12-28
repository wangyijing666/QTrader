import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import type { FinancialData } from '@/types'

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

// ─── Mock FinancialChart（使用真实组件） ────────────────────────────────
import FinancialChart from '../FinancialChart.vue'

// ─── 测试用 mock 数据 ──────────────────────────────────────────────────
function makeMockFinancialData(overrides?: Partial<FinancialData>): FinancialData {
  return {
    stock_code: '600519.SH',
    report_date: '20260331',
    report_type: 'Q1',
    revenue: 5e10,      // 500亿
    net_profit: 1e10,   // 100亿
    roe: 30.5,
    roa: 15.2,
    gross_margin: 91.5,
    net_margin: 50.1,
    debt_ratio: 20.3,
    current_ratio: 4.5,
    operating_cashflow: 1.2e10,
    total_assets: 2e11,
    total_equity: 1.5e11,
    eps: 8.0,
    bps: 120.0,
    ocfps: 10.0,
    ...overrides,
  }
}

function makeMockFinancialArray(count = 4): FinancialData[] {
  return [
    makeMockFinancialData({ report_date: '20260331', report_type: 'Q1', revenue: 5e10, net_profit: 1e10 }),
    makeMockFinancialData({ report_date: '20251231', report_type: 'Q4', revenue: 12e10, net_profit: 3e10 }),
    makeMockFinancialData({ report_date: '20250930', report_type: 'Q3', revenue: 4e10, net_profit: 0.8e10 }),
    makeMockFinancialData({ report_date: '20250630', report_type: 'Q2', revenue: 4.5e10, net_profit: 0.9e10 }),
  ].slice(0, count)
}

function mountChart(props: {
  data?: FinancialData[]
} = {}) {
  return mount(FinancialChart, {
    props: {
      data: props.data ?? makeMockFinancialArray(),
    },
  })
}

// ─── Tests ─────────────────────────────────────────────────────────────
describe('FinancialChart', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  // 1. Renders container div
  it('renders container div', () => {
    const wrapper = mountChart()
    const container = wrapper.find('.fin-chart')
    expect(container.exists()).toBe(true)
    const chartBody = wrapper.find('.fin-chart-body')
    expect(chartBody.exists()).toBe(true)
    wrapper.unmount()
  })

  // 2. Mounts with null data (cast to any to bypass TypeScript)
  it('mounts with null data', () => {
    expect(() => {
      mountChart({ data: null as any })
    }).not.toThrow()
  })

  // 3. Mounts with empty data array
  it('mounts with empty data array', () => {
    expect(() => {
      mountChart({ data: [] })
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

  // 5. Shows insufficient data message when only 1 data point
  it('shows insufficient data message when data has less than 2 trend points', () => {
    mountChart({
      data: makeMockFinancialArray(1),
    })
    expect(mockChart.setOption).toHaveBeenCalledWith(
      expect.objectContaining({
        title: expect.objectContaining({
          text: '财务趋势数据不足',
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

  // 7. Calls setOption with valid financial data
  it('calls setOption with chart series when data has enough points', () => {
    mountChart()
    expect(mockChart.setOption).toHaveBeenCalled()
    const option = mockChart.setOption.mock.calls[0][0]
    expect(option.xAxis).toBeDefined()
    expect(option.series).toBeDefined()
    // Should have 2 series: revenue bar + net profit line
    expect(option.series.length).toBe(2)
    expect(option.series[0].type).toBe('bar')
    expect(option.series[1].type).toBe('line')
  })

  // 8. Hides chart body when data is empty
  it('adds hidden class to chart body when data is empty', () => {
    const wrapper = mountChart({ data: [] })
    const chartBody = wrapper.find('.fin-chart-body')
    expect(chartBody.classes()).toContain('hidden')
    wrapper.unmount()
  })
})
