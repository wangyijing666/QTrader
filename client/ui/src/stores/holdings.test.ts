import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useHoldingsStore } from '@/stores/holdings'

// Mock API 模块
vi.mock('@/api/account', () => ({
  getAsset: vi.fn(),
  getPortfolioSummary: vi.fn(),
  getTodayOrders: vi.fn(),
  getTodayDeals: vi.fn(),
  getAccountHealth: vi.fn(),
}))

describe('holdingsStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('初始状态正确', () => {
    const store = useHoldingsStore()
    expect(store.asset).toBeNull()
    expect(store.summary).toBeNull()
    expect(store.positions).toEqual([])
    expect(store.loading).toBe(false)
    expect(store.error).toBe('')
  })

  it('fetchAsset 成功更新资产', async () => {
    const { getAsset } = await import('@/api/account')
    const mockAsset = { total_asset: 1000000, cash: 300000, market_value: 700000 }
    ;(getAsset as any).mockResolvedValue({ code: 200, account_revision: 'account-a', data: mockAsset })

    const store = useHoldingsStore()
    await store.fetchAsset()

    expect(store.asset).toEqual(mockAsset)
    expect(store.error).toBe('')
  })

  it('资产与成交的账户版本不一致时撤下所有旧数据并废弃剩余回包', async () => {
    const store = useHoldingsStore()
    const accountApi = await import('@/api/account')
    vi.mocked(accountApi.getPortfolioSummary).mockResolvedValueOnce({
      code: 200, account_revision: 'account-a', data: { positions: [{ stock_code: '600519.SH' }] },
    } as any)
    await store.fetchPortfolio()
    const generation = store.accountVersion
    let finishOrder!: () => void
    vi.mocked(accountApi.getTodayOrders).mockImplementationOnce(() => new Promise(resolve => {
      finishOrder = () => resolve({ code: 200, account_revision: 'account-a', data: [],
        source: 'qmt_shared', trade_date: '2026-12-21', read_at: '2026-12-21T10:31:00+08:00' } as any)
    }))
    vi.mocked(accountApi.getTodayDeals).mockResolvedValueOnce({
      code: 200, account_revision: 'account-b', data: [{ stock_code: '000001.SZ' }],
      source: 'qmt_shared', trade_date: '2026-12-21', read_at: '2026-12-21T10:31:00+08:00',
    } as any)
    const read = store.fetchTradeActivity()
    await Promise.resolve()
    finishOrder()
    await read
    expect(store.accountVersion).toBe(generation + 1)
    expect(store.summary).toBeNull()
    expect(store.positions).toEqual([])
    expect(store.dealsActivity.status).toBe('idle')
    expect(store.ordersActivity.status).toBe('idle')
  })

  it('没有账户版本时不展示返回的资产', async () => {
    const { getAsset } = await import('@/api/account')
    vi.mocked(getAsset).mockResolvedValueOnce({ code: 200, data: { cash: 25 } } as any)
    const store = useHoldingsStore()
    await store.fetchAsset()
    expect(store.asset).toBeNull()
    expect(store.error).toContain('账户归属')
  })

  it('fetchPortfolio 成功更新持仓', async () => {
    const { getPortfolioSummary } = await import('@/api/account')
    const mockSummary = {
      total_profit: 50000,
      total_profit_ratio: 8.5,
      holding_count: 3,
      profit_count: 2,
      loss_count: 1,
      position_ratio: 70,
      positions: [
        { stock_code: '600519.SH', stock_name: '贵州茅台', volume: 100, can_use_volume: 100,
          avg_price: 1500, last_price: 1600, market_value: 160000, profit: 10000,
          profit_ratio: 6.67, weight_pct: 22.8 },
        { stock_code: '300750.SZ', stock_name: '宁德时代', volume: 200, can_use_volume: 200,
          avg_price: 200, last_price: 180, market_value: 36000, profit: -4000,
          profit_ratio: -10, weight_pct: 5.1 },
      ],
    }
    ;(getPortfolioSummary as any).mockResolvedValue({ code: 200, account_revision: 'account-a', data: mockSummary })

    const store = useHoldingsStore()
    await store.fetchPortfolio()

    expect(store.summary).toEqual(mockSummary)
    expect(store.positions).toEqual(mockSummary.positions)
    expect(store.positions.length).toBe(2)
  })

  it('loadHoldings 并行加载资产和持仓', async () => {
    const { getAccountHealth, getAsset, getPortfolioSummary, getTodayOrders } = await import('@/api/account')
    ;(getAccountHealth as any).mockResolvedValue({ code: 200, account_revision: 'account-a', data: { connected: true, disabled: false } })
    ;(getTodayOrders as any).mockResolvedValue({ code: 200, account_revision: 'account-a', data: [] })
    ;(getAsset as any).mockResolvedValue({ code: 200, account_revision: 'account-a', data: { total_asset: 1000000, cash: 300000, market_value: 700000 } })
    ;(getPortfolioSummary as any).mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: { holding_count: 1, positions: [{ stock_code: '600519.SH', stock_name: '贵州茅台' }] },
    })

    const store = useHoldingsStore()
    await store.loadHoldings()

    expect(store.asset).not.toBeNull()
    expect(store.summary).not.toBeNull()
    expect(getAsset).toHaveBeenCalled()
    expect(getPortfolioSummary).toHaveBeenCalled()
  })

  it('QMT 未连接时明确提示需连接，不伪造空仓', async () => {
    const { getAccountHealth, getAsset, getPortfolioSummary } = await import('@/api/account')
    ;(getAccountHealth as any).mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: { connected: false, disabled: false },
    })

    const store = useHoldingsStore()
    await store.loadHoldings()

    expect(store.error).toBe('需连接 QMT 才能查看账户')
    expect(store.asset).toBeNull()
    expect(store.positions).toEqual([])
    expect(getAsset).not.toHaveBeenCalled()
    expect(getPortfolioSummary).not.toHaveBeenCalled()
  })

  it('资产接口返回业务失败时显示明确连接提示', async () => {
    const { getAsset } = await import('@/api/account')
    ;(getAsset as any).mockResolvedValue({
      code: 500,
      msg: '数据源未就绪（请检查连接状态）',
      data: null,
    })

    const store = useHoldingsStore()
    await store.fetchAsset()

    expect(store.error).toBe('需连接 QMT 才能查看账户')
    expect(store.asset).toBeNull()
  })

  it('连接状态接口失败时保留可读错误', async () => {
    const { getAccountHealth } = await import('@/api/account')
    ;(getAccountHealth as any).mockRejectedValue(new Error('健康接口不可达'))

    const store = useHoldingsStore()
    await store.loadHoldings()

    expect(store.loading).toBe(false)
    expect(store.error).toBe('健康接口不可达')
  })

  it('API 失败时设置 error', async () => {
    const { getAsset } = await import('@/api/account')
    ;(getAsset as any).mockRejectedValue(new Error('网络错误'))

    const store = useHoldingsStore()
    await store.fetchAsset()

    expect(store.asset).toBeNull()
    expect(store.error).toBeTruthy()
  })

  it('连接检查业务失败后撤下旧账户，且不再请求持仓', async () => {
    const api = await import('@/api/account')
    const store = useHoldingsStore()
    store.asset = { total_asset: 300, cash: 300, market_value: 0 }
    store.ordersActivity = { status: 'ready', rows: [], trade_date: '2026-11-17', read_at: '15:00' }
    vi.mocked(api.getAccountHealth).mockResolvedValueOnce({ code: 503, msg: '连接状态不可用', data: null } as any)

    await store.loadHoldings()

    expect(api.getAsset).not.toHaveBeenCalled()
    expect(store.error).toContain('连接状态不可用')
    expect(store.asset).toBeNull()
    expect(store.ordersActivity.status).toBe('unavailable')
  })

  it('切换账户后，旧资产、持仓及两种交易明细的迟到结果均不能回填', async () => {
    const api = await import('@/api/account')
    const store = useHoldingsStore()
    let release!: () => void
    const waiting = new Promise<void>(resolve => { release = resolve })
    const old = { source: 'qmt_shared' as const, code: 200, account_revision: 'account-a', data: [], trade_date: '2026-11-17', read_at: '15:00' }
    vi.mocked(api.getTodayOrders).mockImplementationOnce(async () => { await waiting; return old })
    vi.mocked(api.getTodayDeals).mockImplementationOnce(async () => { await waiting; return old })
    vi.mocked(api.getAsset).mockImplementationOnce(async () => {
      await waiting
      return { code: 200, account_revision: 'account-a', data: { total_asset: 300, cash: 300, market_value: 0 } }
    })
    vi.mocked(api.getPortfolioSummary).mockImplementationOnce(async () => {
      await waiting
      return { code: 200, account_revision: 'account-a', data: { positions: [{ stock_code: '600519.SH' }] } } as any
    })
    const pending = Promise.all([store.fetchAsset(), store.fetchPortfolio(), store.fetchTradeActivity()])
    store.resetAccount()
    release()
    await pending

    expect(store.positions).toEqual([])
    expect(store.asset).toBeNull()
    expect(store.summary).toBeNull()
    expect(store.ordersActivity.status).toBe('idle')
    expect(store.dealsActivity.status).toBe('idle')
    expect(store.loading).toBe(false)
  })

  it('刷新的组合摘要失败时不会回显过期资产，也不把无法核验的持仓行传给个股页', async () => {
    const { getPortfolioSummary } = await import('@/api/account')
    const store = useHoldingsStore()
    store.asset = { total_asset: 300, cash: 300, market_value: 0 }
    vi.mocked(getPortfolioSummary).mockResolvedValueOnce({
      code: 200, account_revision: 'account-a', data: { positions_ok: false, positions: [{ stock_code: '600519.SH' }] },
    } as any)
    await store.fetchPortfolio()
    expect(store.positions).toEqual([])
    vi.mocked(getPortfolioSummary).mockRejectedValueOnce(new Error('持仓读取超时'))
    await store.fetchPortfolio(true)
    expect(store.summary).toBeNull()
    expect(store.asset).toBeNull()
    expect(store.error).toBe('持仓读取超时')
  })

  it('旧连接检查迟到不能清空新账户，也不能启动旧账户的请求', async () => {
    const api = await import('@/api/account')
    const store = useHoldingsStore()
    let release!: () => void
    vi.mocked(api.getAccountHealth).mockImplementationOnce(() => new Promise(resolve => {
      release = () => resolve({ code: 200, account_revision: 'account-a', data: { connected: true, account_id: '', last_check: '', error: '' } })
    }))
    const pending = store.loadHoldings()
    store.resetAccount()
    release()
    await pending
    expect(api.getPortfolioSummary).not.toHaveBeenCalled()
    expect(store.error).toBe('')
    expect(store.loading).toBe(false)
  })

  it('空仓时 positions 为空数组', async () => {
    const { getPortfolioSummary } = await import('@/api/account')
    ;(getPortfolioSummary as any).mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: { holding_count: 0, positions: [] },
    })

    const store = useHoldingsStore()
    await store.fetchPortfolio()

    expect(store.summary?.holding_count).toBe(0)
    expect(store.positions).toEqual([])
  })

  it('委托与成交分别保存可核验的空结果和不可用状态', async () => {
    const { getTodayOrders, getTodayDeals } = await import('@/api/account')
    vi.mocked(getTodayOrders).mockResolvedValue({
      code: 200, account_revision: 'account-a', data: [], source: 'qmt_shared', trade_date: '2026-11-17', read_at: '2026-11-17T15:10:00+08:00',
    })
    vi.mocked(getTodayDeals).mockResolvedValue({ code: 503, data: null, msg: '今日成交记录不可用' })
    const store = useHoldingsStore()

    await store.fetchTradeActivity()

    expect(store.ordersActivity).toMatchObject({ status: 'ready', rows: [], trade_date: '2026-11-17' })
    expect(store.dealsActivity).toEqual({ status: 'unavailable', message: '今日成交记录不可用' })
    vi.mocked(getTodayOrders).mockRejectedValue(new Error('已断线'))
    await store.fetchTradeActivity()
    expect(store.ordersActivity.status).toBe('unavailable')
    expect(store.ordersActivity).not.toHaveProperty('rows')
  })

  it('交易记录未返回时账户和持仓仍能结束首屏加载', async () => {
    const { getTodayOrders, getTodayDeals, getAccountHealth, getAsset, getPortfolioSummary } = await import('@/api/account')
    vi.mocked(getAccountHealth).mockResolvedValue({
      code: 200, account_revision: 'account-a', data: { connected: true, account_id: '', last_check: '', error: '' },
    })
    vi.mocked(getAsset).mockResolvedValue({ code: 200, account_revision: 'account-a', data: { total_asset: 300, cash: 300, market_value: 0 } })
    vi.mocked(getPortfolioSummary).mockResolvedValue({ code: 200, account_revision: 'account-a', data: {
      total_profit: 0, total_profit_ratio: 0, today_profit: 0, today_profit_ratio: 0, holding_count: 0,
      profit_count: 0, loss_count: 0, today_profit_count: 0, today_loss_count: 0, position_ratio: 0, positions: [],
    } })
    vi.mocked(getTodayOrders).mockResolvedValue({ code: 503, data: null })
    vi.mocked(getTodayDeals).mockImplementation(() => new Promise(() => {}))
    const store = useHoldingsStore()

    await store.loadHoldings()
    expect(store.loading).toBe(false)
    expect(store.asset?.total_asset).toBe(300)
    expect(store.dealsActivity.status).toBe('loading')
  })
})
