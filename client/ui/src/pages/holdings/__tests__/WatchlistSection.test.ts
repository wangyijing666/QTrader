/**
 * WatchlistSection 组件测试
 * 验证：组件渲染 / 空状态 / 行情数据展示
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'

// ── Mock child components ──
vi.mock('@/components/common/Card.vue', () => ({
  default: {
    name: 'Card',
    template: '<div class="card-stub"><slot name="header" /><slot /></div>',
    props: ['title'],
  },
}))

vi.mock('@/components/chart/MiniSparkline.vue', () => ({
  default: {
    name: 'MiniSparkline',
    template: '<div class="sparkline-stub" />',
    props: ['prices'],
  },
}))

import WatchlistSection from '../WatchlistSection.vue'
import type { Quote } from '@/types'

// ── Helpers ──
function makeQuote(overrides: Partial<Quote> = {}): Quote {
  return {
    code: '600519.SH',
    name: '贵州茅台',
    last_price: 1500.0,
    change: 20.0,
    change_pct: 1.35,
    open: 1490.0,
    high: 1510.0,
    low: 1485.0,
    last_close: 1480.0,
    volume: 10000,
    amount: 15000000,
    amplitude: 1.7,
    up_stop: 1628.0,
    down_stop: 1332.0,
    turnover_rate: 0.5,
    market_cap: 18800.0,
    float_cap: 18800.0,
    total_volume: 126000000,
    float_volume: 126000000,
    exchange: 'SH',
    ask_prices: [],
    ask_vols: [],
    bid_prices: [],
    bid_vols: [],
    ...overrides,
  } as Quote
}

function mountSection(props: {
  codes?: string[]
  quotes?: Record<string, Quote>
  intradayData?: Record<string, number[]>
  loadingCodes?: Set<string>
} = {}) {
  return mount(WatchlistSection, {
    props: {
      codes: props.codes ?? [],
      quotes: props.quotes ?? {},
      intradayData: props.intradayData ?? {},
      loadingCodes: props.loadingCodes ?? new Set<string>(),
    },
  })
}

// ── Tests ──
describe('WatchlistSection', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders component', () => {
    const wrapper = mountSection()
    expect(wrapper.find('.watchlist-card').exists()).toBe(true)
  })

  it('renders empty state when no codes', () => {
    const wrapper = mountSection({ codes: [] })
    expect(wrapper.find('.wl-empty').exists()).toBe(true)
    expect(wrapper.find('.wl-empty').text()).toContain('自选')
  })

  it('renders table when codes are provided', () => {
    const quotes = { '600519.SH': makeQuote() }
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes,
    })
    expect(wrapper.find('.wl-table').exists()).toBe(true)
    expect(wrapper.find('.wl-tr').exists()).toBe(true)
  })

  it('displays stock name and code in table row', () => {
    const quotes = { '600519.SH': makeQuote() }
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes,
    })
    expect(wrapper.find('.wl-td-name').text()).toBe('贵州茅台')
    expect(wrapper.find('.wl-td-code').text()).toBe('600519.SH')
  })

  it('displays sparkline when intraday data exists', () => {
    const quotes = { '600519.SH': makeQuote() }
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes,
      intradayData: { '600519.SH': [1500, 1501, 1502] },
    })
    expect(wrapper.findComponent({ name: 'MiniSparkline' }).exists()).toBe(true)
  })

  it('shows loading spinner when loadingCodes contains code', () => {
    const quotes = { '600519.SH': makeQuote() }
    const loadingCodes = new Set(['600519.SH'])
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes,
      loadingCodes,
    })
    expect(wrapper.find('.spinner-mini').exists()).toBe(true)
  })

  it('缺少行情时统一显示 --，不拼接 +--%', () => {
    const wrapper = mountSection({ codes: ['002589.SZ'] })
    expect(wrapper.find('.wl-td-name').text()).toBe('--')
    expect(wrapper.text()).not.toContain('+--')
    expect(wrapper.text()).not.toContain('+--%')
  })

  it('行情名称为空时显示 --，不伪造股票名称', () => {
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes: { '600519.SH': makeQuote({ name: '' }) },
    })
    expect(wrapper.find('.wl-td-name').text()).toBe('--')
  })
  it('emits remove event when remove button clicked', async () => {
    const quotes = { '600519.SH': makeQuote() }
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes,
    })
    await wrapper.find('.btn-wl-remove').trigger('click')
    expect(wrapper.emitted('remove')).toBeTruthy()
    expect(wrapper.emitted('remove')![0]).toEqual(['600519.SH'])
  })

  it('emits go-to-stock when row clicked', async () => {
    const quotes = { '600519.SH': makeQuote() }
    const wrapper = mountSection({
      codes: ['600519.SH'],
      quotes,
    })
    await wrapper.find('.wl-tr').trigger('click')
    expect(wrapper.emitted('go-to-stock')).toBeTruthy()
    expect(wrapper.emitted('go-to-stock')![0]).toEqual(['600519.SH'])
  })
})
