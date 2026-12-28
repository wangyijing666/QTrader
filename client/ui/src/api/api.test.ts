import { describe, it, expect, vi, beforeEach } from 'vitest'
import axios from 'axios'

// Mock axios
const axiosMocks = vi.hoisted(() => ({
  get: vi.fn(),
  isCancel: vi.fn(() => false),
}))

vi.mock('axios', () => ({
  default: {
    create: vi.fn(() => ({
      interceptors: {
        response: { use: vi.fn() },
      },
      post: vi.fn(),
      get: axiosMocks.get,
      put: vi.fn(),
      delete: vi.fn(),
    })),
    isCancel: axiosMocks.isCancel,
  },
}))

describe('API Client', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('创建 axios 实例', async () => {
    const { default: client } = await import('@/api/client')
    expect(axios.create).toHaveBeenCalled()
    expect(client).toBeDefined()
  })

  it('路由切换时取消未完成的只读 GET 请求', async () => {
    axiosMocks.get.mockImplementation(() => new Promise(() => {}))
    const { get, abortPendingReads } = await import('@/api/client')

    void get('/api/local/market/slow')
    await Promise.resolve()

    const calls = axiosMocks.get.mock.calls
    const config = calls[calls.length - 1]?.[1]
    expect(config?.signal).toBeInstanceOf(AbortSignal)
    expect(config.signal.aborted).toBe(false)

    abortPendingReads()
    expect(config.signal.aborted).toBe(true)
  })

  it('导航不取消全局通知和只在启动检查一次的漏采提醒', async () => {
    const { getUnreadCount, getNotifications } = await import('@/api/notifications')
    const { getDataGaps } = await import('@/api/tasks')
    const { abortPendingReads } = await import('@/api/client')
    axiosMocks.get.mockResolvedValue({ data: { code: 200, data: {} } })
    const pending = [getUnreadCount(), getNotifications(), getDataGaps()]
    abortPendingReads()
    expect(axiosMocks.get.mock.calls.map(([url]) => url)).toEqual([
      '/api/local/notifications/unread-count', '/api/local/notifications', '/api/local/tasks/gaps',
    ])
    for (const [, config] of axiosMocks.get.mock.calls) expect(config?.signal?.aborted).not.toBe(true)
    await Promise.all(pending)
  })
})

describe('Account API', () => {
  it('导出 getAsset / getPortfolioSummary / getAccountHealth / connectAccount', async () => {
    const api = await import('@/api/account')
    expect(typeof api.getAsset).toBe('function')
    expect(typeof api.getPortfolioSummary).toBe('function')
    expect(typeof api.getAccountHealth).toBe('function')
    expect(typeof api.connectAccount).toBe('function')
  })
})

describe('Market API', () => {
  it('导出 getQuote / getQuotes / getKline / getIntraday / getMarketHealth', async () => {
    const api = await import('@/api/market')
    expect(typeof api.getQuote).toBe('function')
    expect(typeof api.getQuotes).toBe('function')
    expect(typeof api.getKline).toBe('function')
    expect(typeof api.getIntraday).toBe('function')
    expect(typeof api.getMarketHealth).toBe('function')
  })
})

describe('行情 WebSocket', () => {
  it('合并多个页面的订阅，退订和重连只保留仍在使用的股票', async () => {
    const sockets: TestSocket[] = []
    class TestSocket {
      static readonly OPEN = 1
      readyState = 0
      frames: unknown[] = []
      onopen?: () => void
      onclose?: () => void
      onmessage?: (event: { data: string }) => void

      constructor() { sockets.push(this) }
      send(raw: string): void { this.frames.push(JSON.parse(raw)) }
      open(): void { this.readyState = TestSocket.OPEN; this.onopen?.() }
      close(): void { this.readyState = 3; this.onclose?.() }
      receive(message: unknown): void { this.onmessage?.({ data: JSON.stringify(message) }) }
    }
    vi.stubGlobal('WebSocket', TestSocket)
    vi.useFakeTimers()
    try {
      const { marketWS } = await import('@/api/ws')
      const owner = Symbol('自选股')
      marketWS.subscribe('quote', ['600519.SH', '000001.SZ'], owner)
      marketWS.subscribe('quote', ['600519.SH', '510300.SH'])
      const stop = marketWS.on('quote', vi.fn())
      sockets[0]!.open()
      expect(sockets[0]!.frames).toEqual([
        { action: 'subscribe', topic: 'quote', codes: ['000001.SZ', '510300.SH', '600519.SH'] },
      ])
      sockets[0]!.receive({ topic: 'quote', code: '000001.SZ', data: { last_price: 12 } })
      sockets[0]!.receive({ topic: 'quote', code: '600519.SH', data: { last_price: 1402.3 } })
      expect(marketWS.getQuoteSnapshot('000001.SZ')?.last_price).toBe(12)

      marketWS.unsubscribe('quote', owner)
      expect(sockets[0]!.frames.slice(-1)[0]).toEqual({ action: 'subscribe', topic: 'quote', codes: ['510300.SH', '600519.SH'] })
      expect(marketWS.getQuoteSnapshot('000001.SZ')).toBeUndefined()
      expect(marketWS.getQuoteSnapshot('600519.SH')?.last_price).toBe(1402.3)
      sockets[0]!.close()
      expect(marketWS.getQuoteSnapshot('600519.SH')).toBeUndefined()
      vi.advanceTimersByTime(1000)
      sockets[1]!.open()
      expect(sockets[1]!.frames).toEqual([
        { action: 'subscribe', topic: 'quote', codes: ['510300.SH', '600519.SH'] },
      ])
      marketWS.unsubscribe('quote')
      expect(sockets[1]!.frames.slice(-1)[0]).toEqual({ action: 'unsubscribe', topic: 'quote' })
      stop()
    } finally {
      vi.useRealTimers()
      vi.unstubAllGlobals()
    }
  })
})

describe('Strategies API', () => {
  it('导出 getStrategyList / getStrategyDetail / getStrategyCounts', async () => {
    const api = await import('@/api/strategies')
    expect(typeof api.getStrategyList).toBe('function')
    expect(typeof api.getStrategyDetail).toBe('function')
    expect(typeof api.getStrategyCounts).toBe('function')
  })

  it('导出 runBacktest（回测）', async () => {
    const api = await import('@/api/strategies')
    expect(typeof api.runBacktest).toBe('function')
  })
})

describe('Settings API', () => {
  it('导出 getDataSourceSettings / updateDataSource', async () => {
    const api = await import('@/api/settings')
    expect(typeof api.getDataSourceSettings).toBe('function')
    expect(typeof api.updateDataSource).toBe('function')
  })
})

describe('Chat API', () => {
  it('chatStream 使用原生 fetch', async () => {
    const api = await import('@/api/chat')
    expect(typeof api.chatStream).toBe('function')
  })
})
