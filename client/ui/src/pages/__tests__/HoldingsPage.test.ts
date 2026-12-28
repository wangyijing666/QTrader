/** 持仓页：交易告警和自选股报价订阅。 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, KeepAlive, reactive, ref } from 'vue'
import type { PortfolioSummary, TradeActivityState, TradeDeal, TradeOrder } from '@/types'

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  loadHoldings: vi.fn(),
  wsOn: vi.fn(),
  wsOff: vi.fn(),
  subscribe: vi.fn(),
  unsubscribe: vi.fn(),
  getQuoteSnapshot: vi.fn(),
  store: {
    positions: [],
    summary: null as PortfolioSummary | null,
    asset: null,
    ordersActivity: { status: 'idle' } as TradeActivityState<TradeOrder>,
    dealsActivity: { status: 'idle' } as TradeActivityState<TradeDeal>,
    loading: false,
    error: '',
    loadHoldings: vi.fn(),
    fetchTradeActivity: vi.fn(),
    fetchPortfolio: vi.fn(),
    verifyAccountRevision: vi.fn(() => true),
  },
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: mocks.push }) }))
vi.mock('@/stores/holdings', () => ({ useHoldingsStore: () => reactive(mocks.store) }))
vi.mock('@/stores/operation', () => ({
  useOperationStore: () => ({
    start: () => 'op-1',
    complete: vi.fn(),
    fail: vi.fn(),
  }),
}))
vi.mock('@/api/market', () => ({
  getQuotes: vi.fn().mockResolvedValue({ code: 200, data: {} }),
  getBatchIntraday: vi.fn().mockResolvedValue({ code: 200, data: {} }),
}))
vi.mock('@/api/ws', () => ({ marketWS: {
  on: mocks.wsOn,
  subscribe: mocks.subscribe,
  unsubscribe: mocks.unsubscribe,
  getQuoteSnapshot: mocks.getQuoteSnapshot,
} }))
vi.mock('@/composables/useWatchlist', () => ({
  useWatchlist: () => ({
    codes: watchlistCodes,
    ready: Promise.resolve(),
    sync: vi.fn().mockResolvedValue(undefined),
    remove: vi.fn().mockResolvedValue(undefined),
  }),
}))

const watchlistCodes = ref<string[]>([])

const stubs = {
  Card: {
    template: '<section class="card-stub"><slot name="header" /><slot name="extra" /><slot /></section>',
  },
  Spinner: { template: '<div class="spinner-stub" />' },
  Modal: {
    props: ['show', 'title'],
    emits: ['update:show'],
    template: `<div v-if="show" class="modal-stub">
      <h2>{{ title }}</h2>
      <slot />
    </div>`,
  },
  PositionTable: {
    emits: ['quick-sell', 'go-to-stock'],
    template: `<button class="quick-sell-stub" @click="$emit('quick-sell', '600519.SH', '贵州茅台')">
      卖出
    </button>`,
  },
  WatchlistSection: {
    props: ['quotes'],
    template: '<div class="watchlist-stub">{{ Object.keys(quotes).join(",") }} {{ quotes["600519.SH"]?.last_price }}</div>',
  },
  WatchFactorChanges: { props: ['codes'], template: '<section class="changes-stub">{{ codes.join(",") }}</section>' },
  HoldingFactorRisk: { template: '<section aria-label="持仓风险" />' },
}

import HoldingsPage from '../HoldingsPage.vue'

function pendingOrder(): TradeOrder {
  return {
    stock_code: '600519.SH',
    stock_name: '贵州茅台',
    side: '卖出',
    traded: 0,
    volume: 100,
    price: 1500,
    status: '未成交',
    is_done: false,
  }
}

const emptyOrders = { status: 'ready', rows: [], trade_date: '2026-11-17',
  read_at: '2026-11-17T15:10:00+08:00' } as const satisfies TradeActivityState<TradeOrder>

function mountPage() {
  return mount(HoldingsPage, { global: { stubs } })
}

describe('HoldingsPage', () => {
  it('不将其他账户的提醒展示在持仓页', async () => {
    mocks.store.verifyAccountRevision.mockReturnValueOnce(false)
    vi.mocked(fetch).mockResolvedValueOnce({ json: async () => ({ code: 200, account_revision: 'account-b',
      data: { alerts: [{ alert_id: 'other', stock_code: '000001.SZ', stock_name: '另一账户提醒' }] },
    }) } as Response)
    const wrapper = mountPage()
    await flushPromises()
    expect(mocks.store.verifyAccountRevision).toHaveBeenCalledWith('account-b')
    expect(wrapper.text()).not.toContain('另一账户提醒')
    wrapper.unmount()
  })

  it('把当前自选名单交给收盘变化面板', async () => {
    watchlistCodes.value = ['600519.SH']
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('.changes-stub').text()).toBe('600519.SH')
    expect(wrapper.find('[aria-label="持仓风险"]').exists()).toBe(true)
    wrapper.unmount()
  })
  it('跨零点后标明上一交易日收益，并保留净盈亏', async () => {
    mocks.store.summary = {
      ...mocks.store.summary!,
      trade_date: '2026-11-17',
      read_at: '2026-11-18T00:06:48+08:00',
    }

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.text()).toContain('收益交易日 2026-11-17')
    expect(wrapper.text()).toContain('开盘前沿用上一交易日')
    expect(wrapper.get('.daily-profit-amount').text()).toBe('-1,280.74')
    wrapper.unmount()
  })

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    watchlistCodes.value = []
    mocks.wsOn.mockReturnValue(mocks.wsOff)
    mocks.getQuoteSnapshot.mockReturnValue(undefined)
    mocks.store.positions = []
    mocks.store.summary = {
      total_asset: 74563.33, cash: 46862.93, market_value: 27700.40,
      total_profit: -3928.89, total_profit_ratio: -5.27, position_profit: -3928.89,
      today_profit: -1270.40, today_profit_ratio: -1.68, holding_count: 2,
      today_net_profit: -1280.74, today_net_profit_ratio: -1.69,
      profit_count: 0, loss_count: 2, today_profit_count: 0, today_loss_count: 3,
      position_ratio: 37.2, positions: [], positions_ok: true, holding_rows: [],
    }
    mocks.store.asset = null
    mocks.store.ordersActivity = { status: 'ready', rows: [pendingOrder()], trade_date: '2026-11-17',
      read_at: '2026-11-17T15:10:00+08:00' }
    mocks.store.dealsActivity = { status: 'idle' }
    mocks.store.loading = false
    mocks.store.error = ''
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      json: async () => ({ code: 200, account_revision: 'account-a', data: { alerts: [] } }),
    }))
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('待成交委托的撤单按钮只展示不可执行告警', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('#activity-tab-order').trigger('click')
    await wrapper.find('.btn-cancel').trigger('click')

    const modal = wrapper.find('.modal-stub')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('贵州茅台')
    expect(modal.text()).toContain('本次撤单不会提交')
    expect(modal.text()).toContain('请在券商客户端手动处理')
    const buttons = modal.findAll('button')
    expect(buttons).toHaveLength(1)
    expect(buttons[0].classes()).toContain('trade-warning-ack')
    expect(buttons[0].text()).toBe('我知道了')
    expect(mocks.store.loadHoldings).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('点击持仓卖出只弹下单告警，不调用交易接口', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const fetchMock = vi.mocked(fetch)
    const callsBefore = fetchMock.mock.calls.length

    await wrapper.find('.quick-sell-stub').trigger('click')

    expect(wrapper.find('.modal-stub').text()).toContain('本次下单不会提交')
    expect(fetchMock.mock.calls.length).toBe(callsBefore)
    expect(wrapper.text()).not.toContain('确认下单')
    wrapper.unmount()
  })

  it('移除交割单上传入口后仍显示净盈亏和交易记录', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('input[type="file"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('导入券商交割单')
    expect(wrapper.text()).not.toContain('确认导入')
    expect(wrapper.get('.daily-profit-amount').text()).toBe('-1,280.74')
    expect(wrapper.get('#activity-tab-deal').text()).toBe('成交')
    expect(wrapper.get('#activity-tab-order').text()).toBe('委托')
    wrapper.unmount()
  })

  it('有委托时可查看无成交状态、切换标签并刷新', async () => {
    mocks.store.dealsActivity = { status: 'ready', rows: [], trade_date: '2026-11-17',
      read_at: '2026-11-17T15:10:00+08:00' }
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.text()).toContain('QMT 客户端缓存')
    expect(wrapper.text()).toContain('未查到当日成交')
    expect(wrapper.get('#activity-tab-deal').attributes('aria-selected')).toBe('true')
    await wrapper.get('.activity-tabs').trigger('keydown', { key: 'ArrowRight' })
    expect(wrapper.get('#activity-tab-order').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('.activity-panel').text()).toContain('贵州茅台')
    await wrapper.get('.activity-refresh').trigger('click')
    expect(mocks.store.fetchTradeActivity).toHaveBeenCalledTimes(1)
    expect(mocks.store.fetchPortfolio).toHaveBeenCalledWith(true)
    wrapper.unmount()
  })

  it.each([
    { status: 'idle' },
    { status: 'loading' },
    { status: 'unavailable', message: '今日委托记录不可用' },
    emptyOrders,
  ] satisfies TradeActivityState<TradeOrder>[])('委托处于 $status 且无记录时隐藏卡片，即使有成交', async (orders) => {
    mocks.store.ordersActivity = orders
    mocks.store.dealsActivity = { ...emptyOrders, rows: [pendingOrder()] }
    const wrapper = mountPage()
    try {
      await flushPromises()
      expect(wrapper.find('.activity-panel').exists()).toBe(false)
      expect(wrapper.find('.account-overview').exists()).toBe(true)
    } finally {
      wrapper.unmount()
    }
  })

  it('已有委托时保留卡片等待刷新结果，刷新确认无委托后隐藏', async () => {
    const store = reactive(mocks.store)
    const wrapper = mountPage()
    try {
      await flushPromises()
      const card = wrapper.get('.activity-panel').element
      store.ordersActivity = { status: 'loading' }
      await flushPromises()
      expect(wrapper.get('.activity-panel').element).toBe(card)

      store.ordersActivity = emptyOrders
      await flushPromises()
      expect(wrapper.find('.activity-panel').exists()).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('已结束委托不显示撤单按钮', async () => {
    mocks.store.ordersActivity = { status: 'ready', rows: [{ ...pendingOrder(), is_done: true, status: '已成' }],
      trade_date: '2026-11-17', read_at: '2026-11-17T15:10:00+08:00' }
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('.activity-panel').text()).toContain('已成')
    expect(wrapper.find('.btn-cancel').exists()).toBe(false)
    wrapper.unmount()
  })

  it('账户概览展示复算合计和券商未提供的可取资金状态', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const overview = wrapper.get('.account-overview')
    expect(overview.get('.daily-profit-amount').text()).toBe('-1,280.74')
    expect(overview.get('.daily-profit small').text()).toBe('-1.69%')
    expect(overview.get('.unavailable-amount').text()).toBe('—')
    wrapper.unmount()
  })

  it('只订阅并更新当前自选，列表变化时更新股票集合', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(mocks.subscribe).not.toHaveBeenCalled()

    watchlistCodes.value = ['600519.SH', '000001.SZ']
    await flushPromises()
    const owner = mocks.subscribe.mock.calls.slice(-1)[0]?.[2]
    expect(typeof owner).toBe('symbol')
    expect(mocks.subscribe).toHaveBeenLastCalledWith('quote', watchlistCodes.value, owner)
    const receive = mocks.wsOn.mock.calls[0]![1]
    receive({ code: '600519.SH', data: { last_price: 1402.3 } })
    receive({ code: '000001.SZ', data: { last_price: 12 } })
    receive({ code: '300750.SZ', data: { last_price: 999 } })
    await flushPromises()
    expect(wrapper.get('.watchlist-stub').text()).toBe('600519.SH,000001.SZ 1402.3')

    watchlistCodes.value = ['600519.SH', '510300.SH']
    await flushPromises()
    expect(mocks.subscribe).toHaveBeenLastCalledWith('quote', ['600519.SH', '510300.SH'], owner)
    expect(wrapper.get('.watchlist-stub').text()).toBe('600519.SH 1402.3')
    watchlistCodes.value = []
    await flushPromises()
    expect(mocks.unsubscribe).toHaveBeenLastCalledWith('quote', owner)
    expect(wrapper.get('.watchlist-stub').text()).toBe('')
    wrapper.unmount()
    expect(mocks.unsubscribe).toHaveBeenLastCalledWith('quote', owner)
    expect(mocks.wsOff).toHaveBeenCalledTimes(1)
  })

  it('离开缓存页时退订，返回时按最新列表订阅', async () => {
    const active = ref(true)
    watchlistCodes.value = ['600519.SH']
    const OtherPage = defineComponent({ render: () => h('div') })
    const wrapper = mount(defineComponent({
      render: () => h(KeepAlive, null, () => active.value ? h(HoldingsPage) : h(OtherPage)),
    }), { global: { stubs } })
    await flushPromises()
    const owner = mocks.subscribe.mock.calls[0]?.[2]
    expect(mocks.subscribe).toHaveBeenCalledTimes(1)

    active.value = false
    await flushPromises()
    expect(mocks.unsubscribe).toHaveBeenLastCalledWith('quote', owner)
    watchlistCodes.value = ['000001.SZ']
    await flushPromises()
    expect(mocks.subscribe).toHaveBeenCalledTimes(1)

    mocks.getQuoteSnapshot.mockImplementation(code => code === '000001.SZ' ? { last_price: 12 } : undefined)
    active.value = true
    await flushPromises()
    expect(mocks.subscribe).toHaveBeenLastCalledWith('quote', ['000001.SZ'], owner)
    expect(wrapper.get('.watchlist-stub').text()).toBe('000001.SZ')
    expect(mocks.store.loadHoldings).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('离开缓存页后，分时首轮延时和缺数重试都停止', async () => {
    vi.useFakeTimers()
    const { getBatchIntraday } = await import('@/api/market')
    const active = ref(true)
    watchlistCodes.value = ['600519.SH']
    const Other = defineComponent({ render: () => h('div') })
    const wrapper = mount(defineComponent({
      render: () => h(KeepAlive, null, () => active.value ? h(HoldingsPage) : h(Other)),
    }), { global: { stubs } })
    try {
      await flushPromises()
      active.value = false
      await flushPromises()
      await vi.advanceTimersByTimeAsync(2000)
      expect(getBatchIntraday).not.toHaveBeenCalled()
      active.value = true
      await flushPromises()
      await vi.advanceTimersByTimeAsync(2000)
      expect(getBatchIntraday).toHaveBeenCalledTimes(1)
      active.value = false
      await flushPromises()
      await vi.advanceTimersByTimeAsync(6000)
      expect(getBatchIntraday).toHaveBeenCalledTimes(1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('委托不可用不显示交易卡片，告警加载失败明确提示', async () => {
    mocks.store.ordersActivity = { status: 'unavailable', message: '今日委托未能核实' }
    vi.mocked(fetch).mockRejectedValueOnce(new Error('网络中断'))
    const wrapper = mount(HoldingsPage, { global: { stubs } })
    await flushPromises()
    expect(wrapper.find('.activity-panel').exists()).toBe(false)
    expect(wrapper.text()).toContain('今日委托未能核实')
    expect(wrapper.text()).toContain('告警加载失败')
    wrapper.unmount()
  })

  it('可见页面每 30 秒强制刷新摘要和交易记录，隐藏或离开时停止轮询', async () => {
    vi.useFakeTimers()
    const visible = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const store = reactive(mocks.store)
    const orders = store.ordersActivity
    store.ordersActivity = emptyOrders
    const active = ref(true)
    const OtherPage = defineComponent({ render: () => h('div') })
    const wrapper = mount(defineComponent({
      render: () => h(KeepAlive, null, () => active.value ? h(HoldingsPage) : h(OtherPage)),
    }), { global: { stubs } })
    try {
      await flushPromises()
      mocks.store.fetchPortfolio.mockClear()
      mocks.store.fetchTradeActivity.mockClear().mockImplementationOnce(async () => {
        store.ordersActivity = orders
      })
      expect(wrapper.find('.activity-panel').exists()).toBe(false)

      await vi.advanceTimersByTimeAsync(30000)
      await flushPromises()
      expect(mocks.store.fetchPortfolio).toHaveBeenCalledWith(true)
      expect(mocks.store.fetchTradeActivity).toHaveBeenCalledTimes(1)
      expect(wrapper.get('.activity-panel').text()).toContain('贵州茅台')

      visible.mockReturnValue('hidden')
      await vi.advanceTimersByTimeAsync(30000)
      expect(mocks.store.fetchPortfolio).toHaveBeenCalledTimes(1)
      visible.mockReturnValue('visible')
      active.value = false
      await flushPromises()
      await vi.advanceTimersByTimeAsync(30000)
      expect(mocks.store.fetchPortfolio).toHaveBeenCalledTimes(1)
    } finally {
      wrapper.unmount()
      visible.mockRestore()
      vi.useRealTimers()
    }
  })

  it('刷新未完成时跳过下一次定时触发', async () => {
    vi.useFakeTimers()
    const visible = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const wrapper = mount(defineComponent({
      render: () => h(KeepAlive, null, () => h(HoldingsPage)),
    }), { global: { stubs } })
    try {
      await flushPromises()
      mocks.store.fetchPortfolio.mockClear().mockImplementationOnce(() => new Promise<void>(resolve => {
        setTimeout(resolve, 45000)
      }))
      mocks.store.fetchTradeActivity.mockClear()

      await vi.advanceTimersByTimeAsync(30000)
      await vi.advanceTimersByTimeAsync(30000)

      expect(mocks.store.fetchPortfolio).toHaveBeenCalledTimes(1)
      expect(wrapper.get('.activity-refresh').attributes('disabled')).toBeDefined()
      await vi.advanceTimersByTimeAsync(15000)
      expect(wrapper.get('.activity-refresh').attributes('disabled')).toBeUndefined()
    } finally {
      wrapper.unmount()
      visible.mockRestore()
      vi.useRealTimers()
    }
  })
})
