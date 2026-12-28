import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { get5DayIntraday, getIntradayByDate, getKline } from '@/api/market'
import type { FiveDayData, HoldingRow, IntradayData, KlineData } from '@/types'
import PositionTable from '../PositionTable.vue'

vi.mock('@/api/market', () => ({ getIntradayByDate: vi.fn(), get5DayIntraday: vi.fn(), getKline: vi.fn() }))

const day = '2026-11-17'
const holding: HoldingRow = {
  stock_code: '603178.SH', stock_name: '圣龙股份', volume: 700, can_use_volume: 700,
  avg_price: 17.488, last_price: 14.54, pre_close: 15.1, market_value: 10178,
  profit: -2063.81, profit_ratio: -16.86, weight_pct: 36.7, position_ratio: 13.7,
  today_profit: -392, today_profit_ratio: -3.709, is_closed: false, today_deals: [],
  cumulative_profit: -2063.81, cumulative_profit_ratio: -16.859,
  today_net_profit: -392, today_net_profit_ratio: -3.709,
  cumulative_net_profit: -2063.81, cumulative_net_profit_ratio: -16.859,
}
const closed: HoldingRow = {
  stock_code: '603533.SH', stock_name: '掌阅科技', volume: 0, can_use_volume: 0,
  avg_price: null, last_price: 26.1, pre_close: 28.2, market_value: 0,
  profit: null, profit_ratio: null, weight_pct: 0, position_ratio: 0,
  today_profit: -800, today_profit_ratio: -7.092, is_closed: true,
  cumulative_profit: -1135.46, cumulative_profit_ratio: -9.782,
  today_net_profit: -810.34, today_net_profit_ratio: -7.184,
  cumulative_net_profit: -1135.46, cumulative_net_profit_ratio: -9.784,
  today_settlement_fees: { total: 10.34, commission: 5, stamp_tax: 5.24, transfer_fee: 0.1 },
  today_deals: [{ stock_code: '603533.SH', stock_name: '掌阅科技', side: '卖出',
    price: 26.2, volume: 400, time: '13:56:57' }],
}
const chart: IntradayData = {
  code: closed.stock_code, trade_date: '20261117', pre_close: 28.2,
  times: ['1356', '1500'], prices: [26.16, 26.1], avg_prices: [26.8, 26.6],
  volumes: [100, 100], amounts: [2616, 2610], opens: [26.15, 26.09],
}
const kline: KlineData = {
  code: closed.stock_code, period: '1d', dates: ['20261116', '20261117'],
  open: [29, 28.2], close: [28.2, 26.1], high: [29.1, 28.3], low: [28, 25.4], volume: [400, 500],
}
const fiveDay: FiveDayData = {
  code: closed.stock_code, pre_close: 28.2,
  days: [{ date: '1117', weekday: '周二', prices: chart.prices, avg_prices: chart.avg_prices, volumes: chart.volumes }],
}

function mountTable(positions: HoldingRow[], positionsOk = true) {
  return mount(PositionTable, {
    props: {
      positions, positionsOk, tradeDate: day,
      holdingCount: positions.filter(row => !row.is_closed).length,
      closedCount: positions.filter(row => row.is_closed).length,
    },
    global: {
      stubs: {
        Card: { template: '<section><slot name="header"/><slot name="extra"/><slot/></section>' },
        IntradayChart: { name: 'IntradayChart', props: ['data', 'tradeMarks', 'compact'], template: '<div class="chart-stub"/>' },
        OpeningAuctionChart: { name: 'OpeningAuctionChart', props: ['code'], template: '<div class="auction-stub"/>' },
        KlineChart: { name: 'KlineChart', props: { data: Object, indicator: String, costPrice: Number, compact: Boolean }, template: '<div class="kline-stub"/>' },
        FiveDayChart: { name: 'FiveDayChart', props: { data: Object, compact: Boolean }, template: '<div class="five-day-stub"/>' },
      },
    },
  })
}

describe('持仓明细', () => {
  it('跨自然日读取时分别展示收益日期和读取日期，分时沿用收益日期', async () => {
    const wrapper = mountTable([closed])

    await wrapper.setProps({ readAt: '2026-11-18T00:06:48+08:00' })
    await flushPromises()

    expect(wrapper.text()).toContain('收益日期 2026-11-17')
    expect(wrapper.text()).toContain('2026-11-18 00:06:48 读取')
    expect(wrapper.get('.row-daily-profit').text()).toContain('-810.34')
    expect(getIntradayByDate).toHaveBeenCalledWith('603533.SH', day)
  })

  beforeEach(() => {
    vi.mocked(getIntradayByDate).mockReset().mockResolvedValue({ code: 200, data: chart })
    vi.mocked(get5DayIntraday).mockReset().mockResolvedValue({ code: 200, data: fiveDay })
    vi.mocked(getKline).mockReset().mockImplementation(async (code, _count, period) => ({
      code: 200, data: { ...kline, code, period: period ?? '1d' },
    }))
  })

  it('默认仅加载分时，展示七种行情周期', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()

    expect(wrapper.findAll('.chart-tabs [role="tab"]').map(tab => tab.text())).toEqual([
      '分时', '5日', '日线', '周线', '月线', '季线', '年线',
    ])
    expect(wrapper.get('[data-chart-mode="intraday"]').attributes('aria-selected')).toBe('true')
    expect(getKline).not.toHaveBeenCalled()
    expect(get5DayIntraday).not.toHaveBeenCalled()
    expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(true)
    expect(wrapper.getComponent({ name: 'OpeningAuctionChart' }).props('code')).toBe(closed.stock_code)
    wrapper.unmount()
  })

  it('当日连续竞价分时缺失时仍显示该证券的竞价分区', async () => {
    vi.mocked(getIntradayByDate).mockResolvedValueOnce({ code: 404, data: { ...chart, prices: [] } })
    const wrapper = mountTable([closed])
    await flushPromises()
    expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(false)
    expect(wrapper.getComponent({ name: 'OpeningAuctionChart' }).props('code')).toBe(closed.stock_code)
    await wrapper.get('[data-chart-mode="5day"]').trigger('click')
    expect(wrapper.findComponent({ name: 'OpeningAuctionChart' }).exists()).toBe(false)
    wrapper.unmount()
  })

  it.each([
    ['kline', '1d', 240], ['week', '1w', 104], ['month', '1M', 60], ['quarter', '1Q', 40], ['year', '1Y', 20],
  ])('在持仓页加载 %s 周期并复用 K 线图', async (mode, period, count) => {
    const wrapper = mountTable([closed])
    await flushPromises()

    await wrapper.get(`[data-chart-mode="${mode}"]`).trigger('click')
    await flushPromises()

    expect(getKline).toHaveBeenCalledTimes(1)
    expect(getKline).toHaveBeenCalledWith(closed.stock_code, count, period)
    expect(wrapper.getComponent({ name: 'KlineChart' }).props('data').period).toBe(period)
    expect(wrapper.getComponent({ name: 'KlineChart' }).props('compact')).toBe(true)
    expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(false)
    expect(wrapper.emitted('go-to-stock')).toBeUndefined()
    wrapper.unmount()
  })

  it('仅在选中 5 日时读取并显示拼接分时', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    await wrapper.get('[data-chart-mode="5day"]').trigger('click')
    await flushPromises()

    expect(get5DayIntraday).toHaveBeenCalledWith(closed.stock_code)
    expect(wrapper.getComponent({ name: 'FiveDayChart' }).props('data')).toEqual(fiveDay)
    expect(getKline).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('切换证券保留所选周期，并使用在持证券的成本线', async () => {
    const wrapper = mountTable([closed, holding])
    await flushPromises()
    await wrapper.get('[data-chart-mode="week"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('.stock-toggle')[1].trigger('click')
    await flushPromises()

    expect(getKline).toHaveBeenLastCalledWith(holding.stock_code, 104, '1w')
    expect(wrapper.get('[data-chart-mode="week"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.getComponent({ name: 'KlineChart' }).props('costPrice')).toBe(holding.avg_price)
    wrapper.unmount()
  })

  it('同周期刷新保留 K 线实例并显示进度，期间不请求分时', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    await wrapper.get('[data-chart-mode="week"]').trigger('click')
    await flushPromises()
    const instance = wrapper.getComponent({ name: 'KlineChart' }).vm
    let complete!: (response: Awaited<ReturnType<typeof getKline>>) => void
    vi.mocked(getKline).mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
    await wrapper.setProps({ positions: [{ ...closed }] })

    expect(wrapper.getComponent({ name: 'KlineChart' }).vm).toBe(instance)
    expect(wrapper.get('progress').attributes('aria-label')).toBe('周线图刷新中')
    expect(getIntradayByDate).toHaveBeenCalledTimes(1)
    complete({ code: 200, data: { ...kline, period: '1w', close: [28.2, 26.2] } })
    await flushPromises()
    expect(wrapper.getComponent({ name: 'KlineChart' }).vm).toBe(instance)
    expect(wrapper.getComponent({ name: 'KlineChart' }).props('data').close).toEqual([28.2, 26.2])
    expect(wrapper.find('progress').exists()).toBe(false)
    wrapper.unmount()
  })

  it('快速切换周期时忽略上一周期迟到的结果', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    let complete!: (response: Awaited<ReturnType<typeof getKline>>) => void
    vi.mocked(getKline).mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
    await wrapper.get('[data-chart-mode="kline"]').trigger('click')
    await wrapper.get('[data-chart-mode="month"]').trigger('click')
    await flushPromises()
    expect(wrapper.getComponent({ name: 'KlineChart' }).props('data').period).toBe('1M')

    complete({ code: 200, data: kline })
    await flushPromises()
    expect(wrapper.getComponent({ name: 'KlineChart' }).props('data').period).toBe('1M')
    wrapper.unmount()
  })

  it.each(['空数据', '错证券', '错周期', '读取失败'])('K 线%s时提示不可用并保留收益详情', async failure => {
    const wrapper = mountTable([closed])
    await flushPromises()
    if (failure === '读取失败') vi.mocked(getKline).mockRejectedValueOnce(new Error('读取失败'))
    else vi.mocked(getKline).mockResolvedValueOnce({ code: 200, data: {
      ...kline, ...(failure === '空数据' ? { close: [] } : failure === '错证券' ? { code: '600519.SH' } : { period: '1w' }),
    } })
    await wrapper.get('[data-chart-mode="kline"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('.chart-state').text()).toBe('日线数据不可用')
    expect(wrapper.findComponent({ name: 'KlineChart' }).exists()).toBe(false)
    expect(wrapper.get('.row-daily-profit strong').text()).toBe('-810.34')
    expect(wrapper.find('progress').exists()).toBe(false)
    wrapper.unmount()
  })

  it('方向键只移动标签焦点，确认后才加载所选行情', async () => {
    const wrapper = mount(PositionTable, {
      props: { positions: [closed], positionsOk: true, tradeDate: day, holdingCount: 0, closedCount: 1 },
      attachTo: document.body,
      global: { stubs: { IntradayChart: true, KlineChart: true, FiveDayChart: true } },
    })
    await flushPromises()
    await wrapper.get('[data-chart-mode="intraday"]').trigger('keydown', { key: 'End' })
    expect(document.activeElement).toBe(wrapper.get('[data-chart-mode="year"]').element)
    expect(getKline).not.toHaveBeenCalled()
    await wrapper.get('[data-chart-mode="year"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-chart-mode="year"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('[role="tabpanel"]').attributes('aria-labelledby')).toBe(wrapper.get('[data-chart-mode="year"]').attributes('id'))
    wrapper.unmount()
  })

  it('展示证券、当日盈亏、个股仓位及成对的持仓数据', () => {
    const wrapper = mountTable([holding])
    const cells = wrapper.findAll('.stock-row td')
    expect(wrapper.text()).toContain('1 只在持')
    expect(wrapper.findAll('thead th').map(th => th.text())).toEqual([
      '证券', '当日净盈亏', '累计净盈亏', '市值 / 个股仓位', '持仓 / 可用', '成本 / 现价', '持仓盈亏',
    ])
    expect(cells[0].text()).toContain('-392.00')
    expect(cells[1].get('strong').text()).toBe('-2,063.81')
    expect(cells[1].get('small').text()).toBe('-16.859%')
    expect(cells[2].text()).toContain('13.7%')
    expect(cells[3].find('small').text()).toBe('700')
    expect(cells[4].find('small').text()).toBe('14.540')
  })

  it('全部清仓后仍显示收益与成交，并按成交价绘制卖出标记', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    expect(wrapper.text()).toContain('0 只在持 · 1 只当日清仓')
    expect(wrapper.get('.stock-toggle').attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('.row-daily-profit').text()).toContain('-810.34')
    expect(wrapper.get('.row-daily-profit').text()).toContain('-7.184%')
    expect(wrapper.get('.row-cumulative-profit strong').text()).toBe('-1,135.46')
    expect(wrapper.get('.row-cumulative-profit small').text()).toBe('-9.784%')
    expect(wrapper.get('.fills-list').text()).toContain('卖出 400 股 · 26.200 元')
    expect(wrapper.get('.fills-list').text()).toContain('13:56:57')
    expect(wrapper.get('.closing-formula').text()).toMatch(/（26.20 − 28.20）× 400\s+− 10.34/)
    expect(wrapper.get('.stock-totals').text()).toContain('印花税5.24')
    expect(wrapper.find('.btn-sell').exists()).toBe(false)
    expect(getIntradayByDate).toHaveBeenCalledWith('603533.SH', day)
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('tradeMarks')).toEqual([
      expect.objectContaining({ time: '13:56', signal: 'sell', price: 26.2 }),
    ])
  })

  it('展开在持证券后可查看行情和卖出提示', async () => {
    const wrapper = mountTable([holding])
    await wrapper.get('.stock-toggle').trigger('click')
    expect(wrapper.get('.stock-toggle').attributes('aria-expanded')).toBe('true')
    await wrapper.get('.stock-actions button').trigger('click')
    expect(wrapper.emitted('go-to-stock')).toEqual([['603178.SH']])
    await wrapper.get('.btn-sell').trigger('click')
    expect(wrapper.emitted('quick-sell')).toEqual([['603178.SH', '圣龙股份']])
    await wrapper.get('.stock-toggle').trigger('click')
    expect(wrapper.get('.stock-toggle').attributes('aria-expanded')).toBe('false')
  })

  it('行情日期不一致时提示不可用，成交明细仍保留', async () => {
    vi.mocked(getIntradayByDate).mockResolvedValueOnce({ code: 200, data: { ...chart, trade_date: '20261116' } })
    const wrapper = mountTable([closed])
    await flushPromises()
    expect(wrapper.get('.chart-state').text()).toContain('当日分时数据不可用')
    expect(wrapper.get('.fills-list').text()).toContain('13:56:57')
  })

  it('同一证券同一交易日收到新摘要后重新获取并更新分时', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    const updated = { ...chart, prices: [26.16, 26.18] }
    vi.mocked(getIntradayByDate).mockResolvedValueOnce({ code: 200, data: updated })

    await wrapper.setProps({ positions: [{ ...closed }], readAt: '2026-11-17T15:01:00+08:00' })
    await flushPromises()

    expect(getIntradayByDate).toHaveBeenCalledTimes(2)
    expect(getIntradayByDate).toHaveBeenLastCalledWith(closed.stock_code, day)
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('data')).toEqual(updated)
    wrapper.unmount()
  })

  it('分时刷新后忽略上一请求迟到的结果', async () => {
    vi.useFakeTimers()
    const updated = { ...chart, prices: [26.16, 26.18] }
    vi.mocked(getIntradayByDate)
      .mockImplementationOnce(() => new Promise(resolve => {
        setTimeout(() => resolve({ code: 200, data: chart }), 100)
      }))
      .mockResolvedValueOnce({ code: 200, data: updated })
    const wrapper = mountTable([closed])
    try {
      await wrapper.setProps({ positions: [{ ...closed }], readAt: '2026-11-17T15:01:00+08:00' })
      await flushPromises()
      expect(wrapper.getComponent({ name: 'IntradayChart' }).props('data')).toEqual(updated)

      await vi.advanceTimersByTimeAsync(100)
      await flushPromises()

      expect(wrapper.getComponent({ name: 'IntradayChart' }).props('data')).toEqual(updated)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('同股刷新期间保留图表实例并显示进度，成功后原位更新', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    const instance = wrapper.getComponent({ name: 'IntradayChart' }).vm
    let complete!: (response: Awaited<ReturnType<typeof getIntradayByDate>>) => void
    vi.mocked(getIntradayByDate).mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
    try {
      await wrapper.setProps({ positions: [{ ...closed }], readAt: '2026-11-17T15:01:00+08:00' })

      expect(wrapper.getComponent({ name: 'IntradayChart' }).vm).toBe(instance)
      expect(wrapper.getComponent({ name: 'IntradayChart' }).props('data')).toEqual(chart)
      expect(wrapper.get('progress[aria-label="分时图刷新中"]').attributes('value')).toBeUndefined()
      expect(wrapper.get('.chart-refresh').text()).toContain('刷新中')
      expect(wrapper.get('.stock-chart').attributes('aria-busy')).toBe('true')
      expect(wrapper.find('.chart-state').exists()).toBe(false)

      const updated = { ...chart, prices: [26.16, 26.18] }
      complete({ code: 200, data: updated })
      await flushPromises()

      expect(wrapper.getComponent({ name: 'IntradayChart' }).vm).toBe(instance)
      expect(wrapper.getComponent({ name: 'IntradayChart' }).props('data')).toEqual(updated)
      expect(wrapper.find('progress').exists()).toBe(false)
      expect(wrapper.get('.stock-chart').attributes('aria-busy')).toBe('false')
    } finally {
      wrapper.unmount()
    }
  })

  it.each(['断线', '空数据', '日期不符'])('同股刷新遇到%s时结束进度并明确提示不可用', async failure => {
    const wrapper = mountTable([closed])
    await flushPromises()
    if (failure === '断线') {
      vi.mocked(getIntradayByDate).mockRejectedValueOnce(new Error('连接中断'))
    } else {
      vi.mocked(getIntradayByDate).mockResolvedValueOnce({ code: 200, data: {
        ...chart, ...(failure === '空数据' ? { prices: [] } : { trade_date: '20261116' }),
      } })
    }
    await wrapper.setProps({ positions: [{ ...closed }] })
    await flushPromises()

    expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(false)
    expect(wrapper.get('.chart-state').text()).toBe('当日分时数据不可用')
    expect(wrapper.find('progress').exists()).toBe(false)
    expect(wrapper.get('.stock-chart').attributes('aria-busy')).toBe('false')
    wrapper.unmount()
  })

  it('切换证券时立即移除原图，并忽略原证券迟到的刷新结果', async () => {
    const wrapper = mountTable([closed, holding])
    await flushPromises()
    let complete!: (response: Awaited<ReturnType<typeof getIntradayByDate>>) => void
    vi.mocked(getIntradayByDate).mockImplementation(() => new Promise(resolve => { complete = resolve }))
    try {
      await wrapper.setProps({ positions: [{ ...closed }, { ...holding }] })
      const completeClosed = complete
      await wrapper.findAll('.stock-toggle')[1].trigger('click')
      expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(false)
      expect(wrapper.get('.chart-state').text()).toContain('正在读取')

      completeClosed({ code: 200, data: chart })
      await flushPromises()
      expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(false)

      complete({ code: 200, data: { ...chart, code: holding.stock_code } })
      await flushPromises()
      expect(wrapper.getComponent({ name: 'IntradayChart' }).props('data').code).toBe(holding.stock_code)
    } finally {
      wrapper.unmount()
    }
  })

  it('切换交易日时清除原图并读取新交易日', async () => {
    const wrapper = mountTable([closed])
    await flushPromises()
    vi.mocked(getIntradayByDate).mockImplementationOnce(() => new Promise(() => {}))

    await wrapper.setProps({ tradeDate: '2026-11-18' })

    expect(wrapper.findComponent({ name: 'IntradayChart' }).exists()).toBe(false)
    expect(getIntradayByDate).toHaveBeenLastCalledWith(closed.stock_code, '2026-11-18')
    expect(wrapper.get('.chart-state').text()).toContain('正在读取')
    wrapper.unmount()
  })

  it('区分无法读取和真实空仓', () => {
    expect(mountTable([]).get('.table-state').text()).toContain('暂无持仓')
    expect(mountTable([], false).get('.table-state').text()).toContain('持仓数据不可用')
  })

  it('交割单缺失时标记待核对，真实零值正常显示', async () => {
    const wrapper = mountTable([{ ...holding, cumulative_net_profit: null, cumulative_net_profit_ratio: null,
      cumulative_net_profit_reason: '待核对本轮买卖实收记录' }])
    expect(wrapper.get('.row-cumulative-profit strong').text()).toBe('—')
    expect(wrapper.get('.row-cumulative-profit small').text()).toBe('待核对本轮买卖实收记录')
    await wrapper.setProps({ positions: [{ ...holding, cumulative_net_profit: 0, cumulative_net_profit_ratio: 0 }] })
    expect(wrapper.get('.row-cumulative-profit strong').text()).toBe('0.00')
    expect(wrapper.get('.row-cumulative-profit small').text()).toBe('0.000%')
  })
})
