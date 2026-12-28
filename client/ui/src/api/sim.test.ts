import { describe, it, expect, vi, beforeEach } from 'vitest'

const mocks = vi.hoisted(() => ({
  get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn(),
}))
vi.mock('./client', () => ({ get: mocks.get, post: mocks.post, put: mocks.put, del: mocks.del }))

import {
  getSimAccount, getSimSnapshot, getSimTrades, getSimRoutes, addSimRoute, addSimCombo,
  toggleSimRoute, removeSimRoute, toggleSimGroup, removeSimGroup, triggerSimTick,
} from './sim'

describe('sim api', () => {
  beforeEach(() => vi.clearAllMocks())

  it('整份账本通过同一只读请求获取', async () => {
    await getSimSnapshot()
    expect(mocks.get).toHaveBeenCalledWith('/api/local/sim/snapshot')
  })

  it('getSimAccount 调用正确路径', async () => {
    mocks.get.mockResolvedValue({ code: 200, data: {} })
    await getSimAccount()
    expect(mocks.get).toHaveBeenCalledWith('/api/local/sim/account')
  })

  it('getSimTrades 传 limit', async () => {
    mocks.get.mockResolvedValue({ code: 200, data: {} })
    await getSimTrades(30)
    expect(mocks.get).toHaveBeenCalledWith('/api/local/sim/trades', { limit: 30 })
  })

  it('getSimRoutes 调用清单路径', async () => {
    mocks.get.mockResolvedValue({ code: 200, data: {} })
    await getSimRoutes()
    expect(mocks.get).toHaveBeenCalledWith('/api/local/sim/routes')
  })

  it('addSimRoute post 到 /routes', async () => {
    mocks.post.mockResolvedValue({ code: 200, data: {} })
    await addSimRoute({ stock_code: '600519', strategy_key: 'macd-cross' })
    expect(mocks.post).toHaveBeenCalledWith('/api/local/sim/routes',
      { stock_code: '600519', strategy_key: 'macd-cross' })
  })

  it('toggleSimRoute put 到 /routes/:id', async () => {
    mocks.put.mockResolvedValue({ code: 200, data: {} })
    await toggleSimRoute(5, false)
    expect(mocks.put).toHaveBeenCalledWith('/api/local/sim/routes/5', { enabled: false })
  })

  it('removeSimRoute del 到 /routes/:id', async () => {
    mocks.del.mockResolvedValue({ code: 200, data: {} })
    await removeSimRoute(5)
    expect(mocks.del).toHaveBeenCalledWith('/api/local/sim/routes/5')
  })

  it('triggerSimTick 传 timeframe', async () => {
    mocks.post.mockResolvedValue({ code: 200, data: {} })
    await triggerSimTick('1d')
    expect(mocks.post).toHaveBeenCalledWith('/api/local/sim/tick', { timeframe: '1d' })
  })

  it('addSimCombo post 带 strategies/combine', async () => {
    mocks.post.mockResolvedValue({ code: 200, data: {} })
    await addSimCombo({ stock_code: '600519', strategies: ['macd-cross', 'rsi-14'], combine: 'and' })
    expect(mocks.post).toHaveBeenCalledWith('/api/local/sim/routes',
      { stock_code: '600519', strategies: ['macd-cross', 'rsi-14'], combine: 'and' })
  })

  it('toggleSimGroup put 到 /groups/:key', async () => {
    mocks.put.mockResolvedValue({ code: 200, data: {} })
    await toggleSimGroup('g1', false)
    expect(mocks.put).toHaveBeenCalledWith('/api/local/sim/groups/g1', { enabled: false })
  })

  it('removeSimGroup del 到 /groups/:key', async () => {
    mocks.del.mockResolvedValue({ code: 200, data: {} })
    await removeSimGroup('g1')
    expect(mocks.del).toHaveBeenCalledWith('/api/local/sim/groups/g1')
  })
})
