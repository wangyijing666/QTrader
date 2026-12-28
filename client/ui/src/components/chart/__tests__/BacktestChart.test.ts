/**
 * BacktestChart 组件测试
 * 验证：容器渲染 / 空数据边界 / ECharts 生命周期
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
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

import BacktestChart from '../BacktestChart.vue'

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
  floatVolume?: number
  navData?: Array<{ date: string; total: number }>
  tradeMarks?: Array<{ date: string; signal: string; skipped?: boolean; reason?: string; source?: 'live' }>
  patternMarks?: any[]
} = {}) {
  return mount(BacktestChart, {
    props: {
      data: props.data ?? makeMockKlineData(),
      indicator: props.indicator ?? 'ma',
      ...(props.floatVolume !== undefined && { floatVolume: props.floatVolume }),
      ...(props.navData !== undefined && { navData: props.navData }),
      ...(props.tradeMarks !== undefined && { tradeMarks: props.tradeMarks }),
      ...(props.patternMarks !== undefined && { patternMarks: props.patternMarks }),
    },
  })
}

/** 取最后一次 setOption 里系列的 markArea 标签文案（ECharts 已 mock，只能查 option） */
function lastMarkAreaText(): string {
  const calls = mockChart.setOption.mock.calls
  const opts = calls.map((c: any[]) => c[0]).filter(Boolean)
  const last = opts[opts.length - 1] as any
  return JSON.stringify(last?.series?.[0]?.markArea?.data ?? [])
}

/** 取最后一次 setOption 里系列的 markLine 文案（涨停/形态日的竖线标注走这里） */
function lastMarkLineText(): string {
  const calls = mockChart.setOption.mock.calls
  const opts = calls.map((c: any[]) => c[0]).filter(Boolean)
  const last = opts[opts.length - 1] as any
  return JSON.stringify(last?.series?.[0]?.markLine?.data ?? [])
}

// ─── Tests ─────────────────────────────────────────────────────────────
describe('BacktestChart', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders container div', () => {
    const wrapper = mountChart()
    const container = wrapper.find('.chart-container')
    expect(container.exists()).toBe(true)
  })

  it('mounts with null data', () => {
    const wrapper = mountChart({ data: null })
    expect(wrapper.find('.chart-container').exists()).toBe(true)
    // echarts.init should still be called even with null data
    expect(mockChart.setOption).toHaveBeenCalled()
  })

  it('disposes ECharts on unmount', () => {
    const wrapper = mountChart()
    expect(mockChart.dispose).not.toHaveBeenCalled()
    wrapper.unmount()
    expect(mockChart.dispose).toHaveBeenCalled()
  })

  it('renders golden-pit pattern marks (拉升/横盘/挖坑)', () => {
    mountChart({
      patternMarks: [{
        buy_date: '20260705', detail: '黄金坑',
        pullback_start: '20260701', pullback_peak: '20260703',
        platform_start: '20260703', platform_end: '20260704',
        shadow_date: '20260704',
      }],
    })
    const text = lastMarkAreaText()
    expect(text).toContain('拉升')
    expect(text).toContain('横盘')
    expect(text).toContain('挖坑')
  })

  it('renders shadow-lure pattern marks without 拉升/横盘 (字段缺失不渲染 undefined)', () => {
    // 上下引只有「放量长上影日 → 触发日」两段，没有拉升/平台段
    mountChart({
      patternMarks: [{
        buy_date: '20260705', detail: '上下引', shadow_date: '20260703', buy_kind: 'up',
      }],
    })
    const text = lastMarkAreaText()
    expect(text).not.toContain('undefined')
    expect(text).not.toContain('拉升')
    expect(text).toContain('回踩')
  })

  it('labels shadow-lure buy_kind=down as 震仓', () => {
    mountChart({
      patternMarks: [{
        buy_date: '20260705', detail: '上下引', shadow_date: '20260703', buy_kind: 'down',
      }],
    })
    expect(lastMarkAreaText()).toContain('震仓')
  })

  it('marks 涨停 day when marks carry limit_up_date', () => {
    // 上下引的前提条件含"前期涨停"，图上标出来才能核对整条链
    mountChart({
      patternMarks: [{
        buy_date: '20260705', detail: '上下引', shadow_date: '20260703',
        limit_up_date: '20260702', buy_kind: 'up',
      }],
    })
    expect(lastMarkLineText()).toContain('涨停')
  })

  it('omits 涨停 marker when field missing (黄金坑无此前提)', () => {
    mountChart({
      patternMarks: [{
        buy_date: '20260705', detail: '黄金坑',
        pullback_start: '20260701', pullback_peak: '20260703',
        platform_start: '20260703', platform_end: '20260704',
        shadow_date: '20260704',
      }],
    })
    expect(lastMarkLineText()).not.toContain('涨停')
  })
})
