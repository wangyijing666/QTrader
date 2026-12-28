import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useMarketStore } from '@/stores/market'

vi.mock('@/api/market', () => ({
  getQuote: vi.fn(),
  getIntraday: vi.fn(),
  get5DayIntraday: vi.fn(),
  getKline: vi.fn(),
  getNews: vi.fn(),
  getNewsRefreshStatus: vi.fn(),
  triggerFetchNews: vi.fn(() => Promise.resolve({ code: 200, data: {} })),
  getReportConsensus: vi.fn(),
  postReportCollect: vi.fn(),
}))

vi.mock('@/api/ws', () => ({
  marketWS: {
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
    on: vi.fn(() => vi.fn()),
  },
}))

describe('marketStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('初始状态正确', () => {
    const store = useMarketStore()
    expect(store.quote).toBeNull()
    expect(store.intraday).toBeNull()
    expect(store.kline).toBeNull()
    expect(store.code).toBe('')
    expect(store.indicator).toBe('ma')
  })

  it('fetchQuote 成功更新行情', async () => {
    const { getQuote } = await import('@/api/market')
    const mockQuote = { code: '600519.SH', name: '贵州茅台', last_price: 1520, change: 20, change_pct: 1.33 }
    ;(getQuote as any).mockResolvedValue({ code: 200, data: mockQuote })

    const store = useMarketStore()
    await store.fetchQuote('600519.SH')

    expect(store.code).toBe('600519.SH')
    expect(store.quote).toEqual(mockQuote)
    expect(store.error).toBe('')
  })

  it('fetchIntraday 成功更新分时数据', async () => {
    const { getIntraday } = await import('@/api/market')
    const mockData = { code: '600519.SH', pre_close: 1500, times: [93000], prices: [1520], avg_prices: [1510], volumes: [100], amounts: [152000], opens: [1500] }
    ;(getIntraday as any).mockResolvedValue({ code: 200, data: mockData })

    const store = useMarketStore()
    await store.fetchIntraday('600519.SH')

    expect(store.intraday).toEqual(mockData)
    expect(store.code).toBe('600519.SH')
  })

  it('分时推送用完整快照覆盖，换日不保留前一日的分时', async () => {
    const { marketWS } = await import('@/api/ws')
    const store = useMarketStore()
    const code = '600519.SH'
    store.initRealtime(code)
    const [, receive] = vi.mocked(marketWS.on).mock.calls[0]!
    const send = (day: string, prices: number[]) => {
      const times = prices.map((_, index) => `093${index + 1}`)
      receive({ code, data: {
        code, trade_date: day, pre_close: 10, times, prices, opens: prices,
        avg_prices: prices, volumes: prices.map(() => 100), amounts: prices.map(() => 1000),
      } })
    }

    send('20261110', [10, 11])
    send('20261110', [10, 11, 12])
    expect(store.intraday?.prices).toEqual([10, 11, 12])
    send('20261111', [12.1])
    expect(store.intraday?.trade_date).toBe('20261111')
    expect(store.intraday?.times).toEqual(['0931'])
  })

  it('fetchKline 成功更新 K 线数据', async () => {
    const { getKline } = await import('@/api/market')
    const mockKline = { code: '600519.SH', period: '1d', dates: ['20260701'], open: [1500], high: [1550], low: [1480], close: [1520], volume: [10000] }
    ;(getKline as any).mockResolvedValue({ code: 200, data: mockKline })

    const store = useMarketStore()
    await store.fetchKline('600519.SH', 240)

    expect(store.kline).toEqual(mockKline)
  })

  it('按最后选中的周期保留 K 线，旧错误和错误周期的回包都不覆盖图表', async () => {
    const { getKline } = await import('@/api/market')
    type Reply = Awaited<ReturnType<typeof getKline>>
    let finishOld!: (r: Reply) => void
    let rejectOld!: (e: Error) => void
    vi.mocked(getKline).mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectOld = reject }))
    const store = useMarketStore()
    const data = { code: '600519.SH', period: '1w', dates: ['20261218'],
      close: [12], open: [11], high: [12], low: [10], volume: [50] }
    const oldDaily = store.fetchKline(data.code, 240, '1d')
    const oldMonthly = store.fetchKline(data.code, 60, '1M')
    vi.mocked(getKline).mockResolvedValueOnce({ code: 200, data })
    await store.fetchKline(data.code, 104, '1w')
    finishOld({ code: 200, data: { ...data, period: '1d' } })
    rejectOld(new Error('旧月线已取消'))
    await Promise.all([oldDaily, oldMonthly])
    expect(store.kline?.period).toBe('1w')
    expect(store.klineIssue).toBe('')
    vi.mocked(getKline).mockResolvedValueOnce({ code: 200, data })
    await store.fetchKline(data.code, 20, '1Y')
    expect(store.kline).toBeNull()
    expect(store.klineIssue).toContain('周期')
  })

  it('五日分时的成功与失败都不能越过证券切换', async () => {
    const { get5DayIntraday, getQuote, getIntraday, getKline } = await import('@/api/market')
    vi.mocked(getQuote).mockResolvedValue({ code: 200, data: null as never })
    vi.mocked(getIntraday).mockResolvedValue({ code: 200, data: null as never })
    vi.mocked(getKline).mockResolvedValue({ code: 200, data: null as never })
    let finishOld!: () => void
    let failOld!: () => void
    vi.mocked(get5DayIntraday).mockImplementationOnce(() => new Promise(resolve => {
      finishOld = () => resolve({ code: 200, data: { code: '600519.SH', pre_close: 1500, days: [] } })
    })).mockImplementationOnce(() => new Promise((_resolve, reject) => {
      failOld = () => reject(new Error('过期分时错误'))
    }))
    const store = useMarketStore()
    await store.loadStockDetail('600519.SH')
    const read = store.fetchFiveDay('600519.SH')
    const failed = store.fetchFiveDay('600519.SH')
    await store.loadStockDetail('000001.SZ')
    finishOld()
    failOld()
    await Promise.all([read, failed])
    expect(store.code).toBe('000001.SZ')
    expect(store.fiveDay).toBeNull()
    expect(store.fiveDayIssue).toBe('')
  })

  it('切换证券时旧研报列表不得再触发采集；首次读取异常单独显示', async () => {
    const { getReportConsensus, postReportCollect, getQuote, getIntraday, getKline } = await import('@/api/market')
    vi.mocked(getQuote).mockResolvedValue({ code: 200, data: null as never })
    vi.mocked(getIntraday).mockResolvedValue({ code: 200, data: null as never })
    vi.mocked(getKline).mockResolvedValue({ code: 200, data: null as never })
    let finishOld!: () => void
    vi.mocked(getReportConsensus).mockImplementationOnce(() => new Promise(resolve => {
      finishOld = () => resolve({ code: 200, data: { items: [], total: 0, page: 1, page_size: 10,
        rating_dist: [] } })
    }))
    const store = useMarketStore()
    await store.loadStockDetail('600519.SH')
    const read = store.fetchReport('600519.SH')
    await store.loadStockDetail('000001.SZ')
    vi.useFakeTimers()
    try {
      finishOld()
      await vi.advanceTimersByTimeAsync(31000)
      await read
      expect(postReportCollect).not.toHaveBeenCalled()
      vi.mocked(getReportConsensus).mockRejectedValueOnce(new Error('研报查询失败'))
      const failure = store.fetchReport('000001.SZ')
      await vi.advanceTimersByTimeAsync(31000)
      await failure
      expect(store.reportError).toContain('研报查询失败')
      expect(postReportCollect).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('setIndicator 切换技术指标', () => {
    const store = useMarketStore()
    expect(store.indicator).toBe('ma')
    store.setIndicator('macd')
    expect(store.indicator).toBe('macd')
  })

  it('loadStockDetail 并行加载全部数据', async () => {
    const { getQuote, getIntraday, getKline } = await import('@/api/market')
    ;(getQuote as any).mockResolvedValue({ code: 200, data: { name: '茅台', price: 1520 } })
    ;(getIntraday as any).mockResolvedValue({ code: 200, data: { pre_close: 1500, times: [], prices: [], avg_prices: [], volumes: [], amounts: [], opens: [] } })
    ;(getKline as any).mockResolvedValue({ code: 200, data: { times: [], opens: [], highs: [], lows: [], closes: [], volumes: [] } })

    const store = useMarketStore()
    await store.loadStockDetail('600519.SH')

    expect(store.code).toBe('600519.SH')
    expect(getQuote).toHaveBeenCalledWith('600519.SH')
    expect(getIntraday).toHaveBeenCalledWith('600519.SH')
    expect(getKline).toHaveBeenCalledWith('600519.SH', 240, '1d')
  })

  it('切换到缺少当日分时的指数时清掉上一标的的曲线', async () => {
    const { getQuote, getIntraday, getKline } = await import('@/api/market')
    vi.mocked(getQuote).mockResolvedValue({ code: 500, data: undefined as never })
    vi.mocked(getKline).mockResolvedValue({ code: 500, data: undefined as never })
    vi.mocked(getIntraday).mockResolvedValueOnce({ code: 200, data: {
      code: '600519.SH', pre_close: 1500, times: ['0931'], prices: [1520],
      avg_prices: [1510], volumes: [100], amounts: [152000], opens: [1510], trade_date: '20261204',
    } })
    vi.mocked(getIntraday).mockResolvedValueOnce({
      code: 404, data: null, quality: { code: '000001.SH', trade_date: '2026-12-04', status: 'missing' },
    })

    const store = useMarketStore()
    await store.loadStockDetail('600519.SH')
    expect(store.intraday?.code).toBe('600519.SH')
    await store.loadStockDetail('000001.SH')
    expect(store.intraday).toBeNull()
    expect(store.intradayIssue).toContain('2026-12-04')
  })

  it('clear 重置状态', () => {
    const store = useMarketStore()
    store.setIndicator('boll')
    store.clear()
    expect(store.quote).toBeNull()
    expect(store.intraday).toBeNull()
    expect(store.kline).toBeNull()
    expect(store.code).toBe('')
    expect(store.indicator).toBe('ma')
  })

  it('fetchReport 有数据时不触发采集', async () => {
    const { getReportConsensus, postReportCollect } = await import('@/api/market')
    const mockReport = {
      total: 2,
      page: 1,
      page_size: 10,
      items: [
        { broker: '一致预期', report_date: '2026-12-31', rating: null, target_price: null,
          title: '', url: '', eps_forecast_current: 82.49, eps_forecast_next: 81.87,
          revenue_forecast: 859.89, source_file: 'ths_consensus', created_at: '2026-08-05 10:00:00' },
        { broker: '中邮证券', report_date: '2026-07-23', rating: '买入', target_price: null,
          title: '需求稳固，市场化定价持续兑现', url: 'https://pdf.dfcfw.com/H3.pdf',
          eps_forecast_current: null, eps_forecast_next: null, revenue_forecast: null,
          source_file: 'eastmoney', created_at: '2026-08-05 10:00:00' },
      ],
      rating_dist: [{ label: '买入', count: 1, pct: 100 },
                    { label: '增持', count: 0, pct: 0 },
                    { label: '中性', count: 0, pct: 0 },
                    { label: '减持', count: 0, pct: 0 },
                    { label: '卖出', count: 0, pct: 0 }],
    }
    ;(getReportConsensus as any).mockResolvedValue({ code: 200, data: mockReport })

    const store = useMarketStore()
    store.code = '600519.SH'
    await store.fetchReport('600519.SH')

    expect(store.reportTotal).toBe(2)
    expect(store.reportItems).toHaveLength(2)
    expect(store.reportItems[0].broker).toBe('一致预期')
    expect(store.reportRatingDist[0].count).toBe(1)
    expect(getReportConsensus).toHaveBeenCalledWith('600519.SH', 1, 10)
    // 已有数据不触发采集
    expect(postReportCollect).not.toHaveBeenCalled()
  })

  it('fetchReport 无数据触发采集但超时后复位采集状态（不死锁"采集中"）', async () => {
    const { getReportConsensus, postReportCollect } = await import('@/api/market')
    // 该股始终无数据（如次新股无研报）→ 查询恒为空
    ;(getReportConsensus as any).mockResolvedValue({
      code: 200,
      data: { total: 0, page: 1, page_size: 10, items: [], rating_dist: [] },
    })
    ;(postReportCollect as any).mockResolvedValue({ code: 200, data: { status: 'collecting' } })

    // 缩短轮询间隔：mock setTimeout 立即触发，让 15 次轮询快速跑完
    const realSetTimeout = globalThis.setTimeout
    vi.spyOn(globalThis, 'setTimeout').mockImplementation((fn: () => void) => {
      fn()
      return 0 as any
    })

    const store = useMarketStore()
    store.code = '603178.SH'
    await store.fetchReport('603178.SH')

    expect(postReportCollect).toHaveBeenCalledWith('603178.SH')
    expect(store.reportTotal).toBe(0)
    // 关键：轮询超时无数据后 reportCollecting 复位，UI 显示"暂无研报数据"而非一直"采集中"
    expect(store.reportCollecting).toBe(false)
    vi.restoreAllMocks()
    globalThis.setTimeout = realSetTimeout
  })

  it('switchReportPage 翻页查询并更新列表', async () => {
    const { getReportConsensus } = await import('@/api/market')
    const page2 = {
      total: 25,
      page: 2,
      page_size: 10,
      items: [
        { broker: '中信证券', report_date: '2026-01-01', rating: '买入', target_price: null,
          title: '第2页研报', url: '', eps_forecast_current: null, eps_forecast_next: null,
          revenue_forecast: null, source_file: 'eastmoney', created_at: '2026-08-05 10:00:00' },
      ],
      rating_dist: [],
    }
    ;(getReportConsensus as any).mockResolvedValue({ code: 200, data: page2 })

    const store = useMarketStore()
    store.code = '600519.SH'
    store.reportTotal = 25
    store.reportPage = 1
    await store.switchReportPage(2)

    expect(getReportConsensus).toHaveBeenCalledWith('600519.SH', 2, 10)
    expect(store.reportPage).toBe(2)
    expect(store.reportItems[0].title).toBe('第2页研报')
  })

  it('clear 使在途新闻轮询失效（旧数据不复活）', async () => {
    // 前端审查 H3：新闻轮询循环的唯一出口是 seq 变化，而 clear() 此前不递增
    // newsSeq → 离开详情页后循环仍会跑完并写回已清空的 store。
    const { getNews } = await import('@/api/market')
    let release: (v: any) => void = () => {}
    const gate = new Promise((res) => { release = res })
    ;(getNews as any).mockReturnValue(gate)

    const store = useMarketStore()
    const pending = store.fetchNews('600519.SH', 1)
    store.clear()
    release({
      code: 200,
      data: { total: 1, items: [{ title: '旧新闻' }], page: 1, page_size: 10 },
    })
    await pending

    expect(store.newsItems).toEqual([])
    expect(store.newsTotal).toBe(0)
  })

  it('首次空库继续等待采集，入库后立即显示，精析不阻塞', async () => {
    const { getNews, triggerFetchNews, getNewsRefreshStatus } = await import('@/api/market')
    vi.useFakeTimers()
    try {
      vi.mocked(getNews).mockResolvedValueOnce({ code: 200, data: { total: 0, items: [], page: 1, page_size: 10 } })
      const data = { total: 1, items: [{ title: '现查新闻' }], page: 1, page_size: 10 }
      vi.mocked(getNews).mockResolvedValue({ code: 200, data } as Awaited<ReturnType<typeof getNews>>)
      const state = { status: 'collecting' as const, checked_at: null, count: null, analyzing: false }
      const completed = { status: 'completed' as const, checked_at: '2026-11-12T14:05:00+08:00', count: 1 }
      vi.mocked(triggerFetchNews).mockResolvedValueOnce({ code: 200, data: state })
      vi.mocked(getNewsRefreshStatus).mockResolvedValueOnce({ code: 200, data: { ...completed, analyzing: true } })
        .mockResolvedValueOnce({ code: 200, data: { ...completed, analyzing: false } })
      const store = useMarketStore()
      const pending = store.fetchNews('601318.SH')
      await vi.advanceTimersByTimeAsync(0)
      expect(store.newsRefresh?.status).toBe('collecting')
      expect(store.newsItems).toEqual([])
      await vi.advanceTimersByTimeAsync(2000)
      expect(store.newsItems[0]?.title).toBe('现查新闻')
      expect(store.newsRefresh?.analyzing).toBe(true)
      await vi.advanceTimersByTimeAsync(2000)
      await pending
      expect(store.newsRefresh?.analyzing).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('clear 重置研报状态', () => {    const store = useMarketStore()
    store.reportTotal = 5
    store.reportCollecting = true
    store.clear()
    expect(store.reportTotal).toBe(0)
    expect(store.reportItems).toEqual([])
    expect(store.reportCollecting).toBe(false)
  })

  it('initRealtime 订阅分时/行情并 WS 推送更新', async () => {
    const { marketWS } = await import('@/api/ws')
    const store = useMarketStore()
    const intradayData = { code: '600519.SH', pre_close: 1500, times: [93000], prices: [1520], avg_prices: [1510], volumes: [100], amounts: [152000], opens: [1500] }

    store.initRealtime('600519.SH')
    expect(marketWS.subscribe).toHaveBeenCalledWith('intraday', ['600519.SH'], expect.any(Symbol))
    expect(marketWS.subscribe).toHaveBeenCalledWith('quote', ['600519.SH'], expect.any(Symbol))

    // 模拟 WS 推送分时
    const intradayHandler = (marketWS.on as any).mock.calls.find((c: any[]) => c[0] === 'intraday')![1]
    intradayHandler({ code: '600519.SH', data: intradayData })
    expect(store.intraday).toEqual(intradayData)

    // 其他股票推送不覆盖
    intradayHandler({ code: '000001.SZ', data: { times: [] } })
    expect(store.intraday).toEqual(intradayData)

    // WS 推送行情
    const quoteHandler = (marketWS.on as any).mock.calls.find((c: any[]) => c[0] === 'quote')![1]
    const quoteData = { last_price: 1700, change_pct: 1.5 }
    quoteHandler({ code: '600519.SH', data: quoteData })
    expect(store.quote).toEqual(quoteData)
  })

  it('同日分时失败保留旧图并标注，恢复时同值曲线清除提示，换日停牌撤下旧图', async () => {
    const { marketWS } = await import('@/api/ws')
    const store = useMarketStore()
    const code = '600519.SH'
    store.initRealtime(code)
    const receive = vi.mocked(marketWS.on).mock.calls.find(([name]) => name === 'intraday')![1]
    const data = { code, trade_date: '20261218', times: ['0931'], prices: [10],
      opens: [10], avg_prices: [10], volumes: [100], amounts: [1000] }
    receive({ code, data })
    receive({ code, data: { code, trade_date: '2026-12-18', status: 'source_unavailable',
      reason_code: 'source_timeout' } })
    expect(store.intraday?.prices).toEqual([10])
    expect(store.intradayIssue).toContain('超时')
    receive({ code, data })
    expect(store.intradayIssue).toBe('')
    receive({ code, data: { code, trade_date: '2026-12-17', status: 'missing' } })
    expect(store.intradayIssue).toBe('')
    receive({ code, data: { code, trade_date: '2026-12-21', status: 'suspended' } })
    expect(store.intraday).toBeNull()
    expect(store.intradayIssue).toContain('停牌')
  })

  it('stopRealtime 退订 WS', async () => {
    const { marketWS } = await import('@/api/ws')
    const store = useMarketStore()
    store.initRealtime('600519.SH')
    store.stopRealtime()
    expect(marketWS.unsubscribe).toHaveBeenCalledWith('intraday', expect.any(Symbol))
    expect(marketWS.unsubscribe).toHaveBeenCalledWith('quote', expect.any(Symbol))
  })

  it('WS 推送相同数据不重复更新（收盘后不重绘）', async () => {
    const { marketWS } = await import('@/api/ws')
    const store = useMarketStore()
    store.initRealtime('600519.SH')
    const intradayHandler = (marketWS.on as any).mock.calls.find((c: any[]) => c[0] === 'intraday')![1]
    const d = { code: '600519.SH', times: ['0931'], trade_date: '20261218', prices: [1520],
      opens: [1500], pre_close: 1490, volumes: [100], avg_prices: [1510], amounts: [151000] }
    intradayHandler({ code: '600519.SH', data: d })
    const ref = store.intraday
    expect(ref?.trade_date).toBe('20261218')
    intradayHandler({ code: '600519.SH', data: { ...d } })  // 同数据不同对象
    expect(store.intraday).toBe(ref)  // 引用不变 → 组件不重绘
  })

  it('clear 时退订 WS', async () => {
    const { marketWS } = await import('@/api/ws')
    const store = useMarketStore()
    store.initRealtime('600519.SH')
    store.clear()
    expect(marketWS.unsubscribe).toHaveBeenCalledWith('intraday', expect.any(Symbol))
    expect(marketWS.unsubscribe).toHaveBeenCalledWith('quote', expect.any(Symbol))
  })
})
