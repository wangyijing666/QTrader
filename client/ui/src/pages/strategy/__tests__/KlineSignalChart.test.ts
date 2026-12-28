import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import KlineSignalChart from '../KlineSignalChart.vue'
import { getKline, getIntraday, get5DayIntraday } from '@/api/market'

vi.mock('@/api/market', () => ({ getKline: vi.fn(), getIntraday: vi.fn(), get5DayIntraday: vi.fn() }))
// 图表子组件重（ECharts）：占位/空态判断在本层，直接 mock 掉
vi.mock('@/components/chart/IntradayChart.vue', () => ({ default: { template: '<div class="mock-intraday" />' } }))
vi.mock('@/components/chart/FiveDayChart.vue', () => ({ default: { template: '<div class="mock-five" />' } }))
vi.mock('@/components/chart/BacktestChart.vue', () => ({ default: { template: '<div class="mock-backtest-chart" />' } }))

const mockGetKline = vi.mocked(getKline)
const KL = { dates: ['20260601', '20260602'], open: [10, 11], high: [11, 12], low: [9, 10], close: [11, 12], volume: [100, 120] }

const QUOTE = {
  code: '600519', name: '贵州茅台', exchange: 'SH',
  last_price: 1505, change: -5, change_pct: -0.33,
  open: 1500, high: 1520, low: 1490, last_close: 1505,
  volume: 100000, amount: 1.5e8, turnover_rate: 0.5, market_cap: 1.9e12,
}

function mountChart(result: any = null) {
  return mount(KlineSignalChart, {
    props: {
      strategyKey: 'macd-box', stockCode: '', chartMode: 'kline', indicator: 'macd',
      macdOn: false, btMode: 'simplified', result, nav: [], quote: QUOTE,
    } as any,
  })
}

/**
 * 空态占位回归锁（2026-10-07 修复）：
 * 「暂无图表数据」的 v-else 曾被「形态识别明细」块隔开、误绑到 pattern_marks 条件——
 * 任何无形态标注的策略（如 macd-box）有图也显示占位。
 */
describe('KlineSignalChart 图表空态占位', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getIntraday).mockResolvedValue({ code: 200, data: null } as never)
    vi.mocked(get5DayIntraday).mockResolvedValue({ code: 200, data: null } as never)
  })

  it('日K 就绪：渲染 BacktestChart，不再显示"暂无图表数据"（回归锁）', async () => {
    mockGetKline.mockResolvedValue({ code: 200, data: KL } as never)
    const w = mountChart()
    await w.setProps({ stockCode: '600519' })
    await flushPromises()
    expect(w.find('.mock-backtest-chart').exists()).toBe(true)
    expect(w.text()).not.toContain('暂无图表数据')
  })

  it('无数据且未在加载：显示占位', async () => {
    const w = mountChart()
    await flushPromises()
    expect(w.find('.sd-placeholder').exists()).toBe(true)
    expect(w.text()).toContain('暂无图表数据')
  })

  it('加载中：显示加载文案、不显示占位', async () => {
    mockGetKline.mockReturnValue(new Promise(() => { /* 挂起模拟加载中 */ }) as never)
    const w = mountChart()
    await w.setProps({ stockCode: '600519' })
    await flushPromises()
    expect(w.text()).toContain('加载图表数据')
    expect(w.text()).not.toContain('暂无图表数据')
  })

  it('形态标注（golden-pit/shadow-lure）：明细独立渲染，有图不误显占位', async () => {
    mockGetKline.mockResolvedValue({ code: 200, data: KL } as never)
    const result = { pattern_marks: [{ buy_date: '20260601', buy_kind: 'up', detail: '上引回踩验证通过' }] }
    const w = mountChart(result)
    await w.setProps({ stockCode: '600519' })
    await flushPromises()
    expect(w.text()).toContain('形态识别明细')
    expect(w.text()).toContain('上引回踩验证通过')
    expect(w.text()).not.toContain('暂无图表数据')
  })
})
