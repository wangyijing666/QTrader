import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import type { KlineData, SimTrade } from '@/types'

const mocks = vi.hoisted(() => ({
  getKline: vi.fn(),
  getSimTrades: vi.fn(),
  getIntradayByDate: vi.fn(),
}))

vi.mock('@/api/market', () => ({
  getKline: mocks.getKline,
  getIntradayByDate: mocks.getIntradayByDate,
}))
vi.mock('@/api/sim', () => ({ getSimTrades: mocks.getSimTrades }))

import TradesChart from '../TradesChart.vue'

const KLINE: KlineData = {
  code: '600519.SH', period: '1d',
  dates: ['20260925', '20260928', '20260929', '20261008'],
  close: [10, 11, 12, 13],
  open: [10, 10, 11, 12],
  high: [11, 12, 13, 14],
  low: [9, 10, 10.5, 11.5],
  volume: [100, 200, 300, 400],
}

const INTRADAY = {
  code: '600519.SH', trade_date: '20261009', pre_close: 10,
  times: ['0931', '1030', '1405'], prices: [10, 10.5, 12],
  avg_prices: [10, 10.2, 11], volumes: [100, 200, 300],
  amounts: [1000, 2100, 3600], opens: [10, 10.4, 11.8],
}

function trade(date: string, side: 'buy' | 'sell', price: number, qty = 100): SimTrade {
  return {
    trade_date: date, traded_at: `${date} 10:00:00`, strategy_key: 'intraday-t',
    stock_code: '600519.SH', stock_name: '贵州茅台', side, price, qty,
    amount: price * qty, fees: 5, reason: '',
  }
}

function mountChart(codes: Array<{ code: string; label: string }>) {
  return mount(TradesChart, {
    props: { codes },
    global: {
      stubs: {
        KlineChart: {
          name: 'KlineChart',
          props: ['data', 'indicator', 'tradeMarks'],
          template: '<div class="kline-stub" />',
        },
        IntradayChart: {
          name: 'IntradayChart',
          props: ['data', 'tradeMarks'],
          template: '<div class="intraday-stub" />',
        },
      },
    },
  })
}

function marksOf(w: ReturnType<typeof mountChart>) {
  return w.findComponent({ name: 'KlineChart' }).props('tradeMarks')
}

describe('TradesChart', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getKline.mockResolvedValue({ code: 200, data: KLINE })
    mocks.getSimTrades.mockResolvedValue({ code: 200, data: { trades: [] } })
  })

  it('无成交股票时不请求并给出空态', async () => {
    const w = mountChart([])
    await flushPromises()
    expect(mocks.getKline).not.toHaveBeenCalled()
    expect(mocks.getSimTrades).not.toHaveBeenCalled()
    expect(w.text()).toContain('暂无成交股票')
    w.unmount()
  })

  it('默认选中第一只股票并拉该股日K与该股成交', async () => {
    const w = mountChart([
      { code: '600519.SH', label: '贵州茅台' },
      { code: '000850.SZ', label: '华茂股份' },
    ])
    await flushPromises()
    expect(mocks.getKline).toHaveBeenCalledWith('600519.SH', 1000, '1d')
    expect(mocks.getSimTrades).toHaveBeenCalledWith(500, '600519.SH')
    expect((w.find('select').element as HTMLSelectElement).value).toBe('600519.SH')
    w.unmount()
  })

  it('同日同向多笔聚合为一个标记，纵坐标取成交均价', async () => {
    // Arrange：同日两笔买入，均价 (10*100 + 12*300) / 400 = 11.5
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [trade('2026-09-28', 'buy', 10, 100),
                       trade('2026-09-28', 'buy', 12, 300)] },
    })

    // Act
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()

    // Assert
    expect(marksOf(w)).toEqual([{ date: '20260928', signal: 'buy', price: 11.5 }])
    w.unmount()
  })

  it('同日买卖各聚为一个标记', async () => {
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [trade('2026-09-28', 'buy', 10),
                       trade('2026-09-28', 'sell', 12)] },
    })
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    expect(w.text()).toContain('1 个成交日')
    expect(marksOf(w)).toEqual([
      { date: '20260928', signal: 'buy', price: 10 },
      { date: '20260928', signal: 'sell', price: 12 },
    ])
    w.unmount()
  })

  it('K 线范围外的成交显式提示笔数', async () => {
    // Arrange：2026-01-05 不在 KLINE.dates 内
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [trade('2026-01-05', 'buy', 10),
                       trade('2026-09-28', 'buy', 10)] },
    })

    // Act
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()

    // Assert
    expect(w.text()).toContain('另有 1 笔')
    w.unmount()
  })

  it('切换股票后重新拉取该股数据', async () => {
    const w = mountChart([
      { code: '600519.SH', label: '贵州茅台' },
      { code: '000850.SZ', label: '华茂股份' },
    ])
    await flushPromises()

    await w.find('select').setValue('000850.SZ')
    await flushPromises()

    expect(mocks.getKline).toHaveBeenLastCalledWith('000850.SZ', 1000, '1d')
    expect(mocks.getSimTrades).toHaveBeenLastCalledWith(500, '000850.SZ')
    w.unmount()
  })

  it('同股账本更新后刷新成交图，拒收上一只股票的迟到数据', async () => {
    let finish!: () => void
    mocks.getKline.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: KLINE })
    })).mockResolvedValue({ code: 200, data: { ...KLINE, code: '000850.SZ' } })
    mocks.getSimTrades.mockResolvedValueOnce({ code: 200, data: { trades: [trade('2026-09-28', 'sell', 11)] } })
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }, { code: '000850.SZ', label: '华茂股份' }])
    await w.get('.tc-select').setValue('000850.SZ')
    await flushPromises()
    finish()
    await flushPromises()
    expect(w.findComponent({ name: 'KlineChart' }).props('data').code).toBe('000850.SZ')
    expect(marksOf(w)).toEqual([])
    mocks.getSimTrades.mockResolvedValueOnce({ code: 200, data: {
      trades: [{ ...trade('2026-09-28', 'buy', 9), stock_code: '000850.SZ' }],
    } })
    await w.setProps({ revision: 1 })
    await flushPromises()
    expect(marksOf(w)).toEqual([{ date: '20260928', signal: 'buy', price: 9 }])
    w.unmount()
  })

  it('成交流水读取失败不误报无成交，保留已成功读取的日线', async () => {
    mocks.getSimTrades.mockResolvedValueOnce({ code: 503, msg: '账本暂不可读' })
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    expect(w.find('.kline-stub').exists()).toBe(true)
    expect(w.text()).toContain('账本暂不可读')
    expect(w.text()).not.toContain('0 个成交日')
    w.unmount()
  })

  it('切换分时日期后迟到的响应不能覆盖已选交易日', async () => {
    mocks.getSimTrades.mockResolvedValueOnce({ code: 200, data: { trades: [
      { ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' },
      { ...trade('2026-10-08', 'sell', 11), trade_time: '14:05' },
    ] } })
    let finish!: () => void
    mocks.getIntradayByDate.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: INTRADAY })
    })).mockResolvedValueOnce({ code: 200, data: { ...INTRADAY, trade_date: '2026-10-08' } })
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await w.get('.tc-day').setValue('2026-10-08')
    await flushPromises()
    finish()
    await flushPromises()
    const chart = w.findComponent({ name: 'IntradayChart' })
    expect(chart.props('data').trade_date).toBe('2026-10-08')
    expect(chart.props('tradeMarks')).toEqual([{ time: '14:05', signal: 'sell', reason: '', price: 11 }])
    w.unmount()
  })

  it.each([{ trade_date: '20261008' }, { trade_date: undefined }, { code: '000850.SZ' }])(
    '拒收代码或日期不符的曲线 %j，保留选定日的真实成交表格', async (bad) => {
      mocks.getSimTrades.mockResolvedValueOnce({ code: 200, data: {
        trades: [{ ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' }],
      } })
      mocks.getIntradayByDate.mockResolvedValueOnce({ code: 200, data: { ...INTRADAY, ...bad } })
      const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
      await flushPromises()
      await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
      await flushPromises()
      expect(w.findComponent({ name: 'IntradayChart' }).props('data')).toBeNull()
      expect(w.text()).toContain('无法核实')
      expect(w.get('.tc-list').text()).toContain('10:30')
      w.unmount()
    },
  )

  it('K 线加载失败时给出错误提示', async () => {
    mocks.getKline.mockRejectedValue(new Error('boom'))
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    expect(w.text()).toContain('K 线加载失败')
    w.unmount()
  })

  // ── 分时视图（同日买卖在日K上重合，靠日内时刻定位）──

  it('切到「分时」视图：拉当日分时并按时刻标注买卖点', async () => {
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [
        { ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' },
        { ...trade('2026-10-09', 'sell', 12), trade_time: '14:05' },
        trade('2026-10-08', 'buy', 9),                    // 另一天，不参与
      ] },
    })
    mocks.getIntradayByDate.mockResolvedValue({ code: 200, data: INTRADAY })

    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()

    // 默认选最近成交日
    expect(mocks.getIntradayByDate).toHaveBeenCalledWith('600519.SH', '2026-10-09')
    const marks = w.findComponent({ name: 'IntradayChart' }).props('tradeMarks')
    expect(marks).toEqual([
      { time: '10:30', signal: 'buy', reason: '', price: 10 },
      { time: '14:05', signal: 'sell', reason: '', price: 12 },
    ])
    w.unmount()
  })

  it('分时视图可切换到别的成交日', async () => {
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [
        { ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' },
        { ...trade('2026-10-08', 'buy', 9), trade_time: '09:31' },
      ] },
    })
    mocks.getIntradayByDate.mockImplementation(async (_code: string, date: string) => ({
      code: 200, data: { ...INTRADAY, trade_date: date.replace(/-/g, '') },
    }))

    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()

    await w.find('.tc-day').setValue('2026-10-08')
    await flushPromises()

    expect(mocks.getIntradayByDate).toHaveBeenLastCalledWith('600519.SH', '2026-10-08')
    expect(w.findComponent({ name: 'IntradayChart' }).props('tradeMarks'))
      .toEqual([{ time: '09:31', signal: 'buy', reason: '', price: 9 }])
    w.unmount()
  })

  it('开盘成交和分钟行情缺口单独披露，不平移到相邻价格，同分钟买卖保留实际成交价', async () => {
    mocks.getSimTrades.mockResolvedValue({ code: 200, data: { trades: [
      { ...trade('2026-10-09', 'buy', 9.91), trade_time: '09:30' },
      { ...trade('2026-10-09', 'buy', 10.011), trade_time: '10:30:18' },
      { ...trade('2026-10-09', 'sell', 10.31), trade_time: '10:30:45' },
      { ...trade('2026-10-09', 'sell', 11.32), trade_time: '10:31' },
    ] } })
    mocks.getIntradayByDate.mockResolvedValue({ code: 200, data: INTRADAY })
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()
    expect(w.findComponent({ name: 'IntradayChart' }).props('tradeMarks')).toEqual([
      { time: '10:30', signal: 'buy', price: 10.011, reason: '' },
      { time: '10:30', signal: 'sell', price: 10.31, reason: '' },
    ])
    const note = w.get('.tc-unmatched').text()
    expect(note).toContain('2 笔')
    expect(note).toContain('09:30')
    expect(note).toContain('10:31')
    expect(w.findAll('.tc-list tbody tr')).toHaveLength(4)
    w.unmount()
  })

  it('旧数据无日内时刻：不标注并提示重新回放', async () => {
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [trade('2026-10-09', 'buy', 10)] },   // 无 trade_time
    })
    mocks.getIntradayByDate.mockResolvedValue({ code: 200, data: INTRADAY })

    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()

    expect(w.findComponent({ name: 'IntradayChart' }).props('tradeMarks')).toEqual([])
    expect(w.text()).toContain('无日内时刻')
    w.unmount()
  })

  it('分时视图容器常驻：数据未到时也保留图表框架', async () => {
    // 回归背景（2026-10-09）：原实现用 v-if 挂图表，数据到达前组件不存在，
    // 进入分时视图会先空一块再整块出现（观感像"整个 UI 重新加载"）
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [{ ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' }] },
    })
    mocks.getIntradayByDate.mockReturnValue(new Promise(() => {}))   // 一直挂起=加载中

    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()

    const chart = w.findComponent({ name: 'IntradayChart' })
    expect(chart.exists()).toBe(true)          // 框架已在
    expect(chart.props('data')).toBeNull()     // 只是还没数据
    expect(w.text()).toContain('分时加载中')
    w.unmount()
  })

  it('切换日期时买卖点不早于曲线更新（否则会重画两遍且中途错配）', async () => {
    // 回归背景（2026-10-09）：marks 由本地成交同步算出、曲线要等 QMT 请求，
    // 若 marks 跟着下拉框先变，IntradayChart 会先重绘一次「旧曲线 + 新标记」，
    // 数据回来再绘一次 —— 用户看到"刷了两遍"
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [
        { ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' },
        { ...trade('2026-10-08', 'sell', 11), trade_time: '14:00' },
      ] },
    })
    mocks.getIntradayByDate.mockResolvedValueOnce({ code: 200, data: INTRADAY })

    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()

    const chart = w.findComponent({ name: 'IntradayChart' })
    expect(chart.props('tradeMarks')).toEqual([{ time: '10:30', signal: 'buy', reason: '', price: 10 }])

    // 切到另一天：请求挂起（新数据未到）
    mocks.getIntradayByDate.mockReturnValue(new Promise(() => {}))
    await w.find('.tc-day').setValue('2026-10-08')
    await flushPromises()

    // 曲线还是旧的那条 → 标记也必须还是旧的（不能先跳到新日期的标记）
    expect(chart.props('data')).toEqual(INTRADAY)
    expect(chart.props('tradeMarks')).toEqual([{ time: '10:30', signal: 'buy', reason: '', price: 10 }])
    w.unmount()
  })

  it('分时数据加载失败时给出提示', async () => {
    mocks.getSimTrades.mockResolvedValue({
      code: 200,
      data: { trades: [{ ...trade('2026-10-09', 'buy', 10), trade_time: '10:30' }] },
    })
    mocks.getIntradayByDate.mockRejectedValue(new Error('boom'))
    const w = mountChart([{ code: '600519.SH', label: '贵州茅台' }])
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '分时')!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('分时数据加载失败')
    w.unmount()
  })
})
