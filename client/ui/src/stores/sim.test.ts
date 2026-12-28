import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

const mocks = vi.hoisted(() => ({
  getSimSnapshot: vi.fn(), updateSimRouteStrategy: vi.fn(),
  getSimAccount: vi.fn(), getSimPositions: vi.fn(), getSimTrades: vi.fn(),
  getSimNav: vi.fn(), getSimRoutes: vi.fn(),
  addSimRoute: vi.fn(), addSimCombo: vi.fn(),
  toggleSimRoute: vi.fn(), removeSimRoute: vi.fn(),
  toggleSimGroup: vi.fn(), removeSimGroup: vi.fn(),
  recommendStrategies: vi.fn(), getSimConditions: vi.fn(),
  triggerReplay: vi.fn(), getReplayStatus: vi.fn(),
  wsOn: vi.fn(() => () => {}),
}))
vi.mock('@/api/sim', () => ({
  getSimSnapshot: mocks.getSimSnapshot, updateSimRouteStrategy: mocks.updateSimRouteStrategy,
  getSimAccount: mocks.getSimAccount, getSimPositions: mocks.getSimPositions,
  getSimTrades: mocks.getSimTrades, getSimNav: mocks.getSimNav,
  getSimRoutes: mocks.getSimRoutes, addSimRoute: mocks.addSimRoute,
  addSimCombo: mocks.addSimCombo, toggleSimRoute: mocks.toggleSimRoute,
  removeSimRoute: mocks.removeSimRoute, toggleSimGroup: mocks.toggleSimGroup,
  removeSimGroup: mocks.removeSimGroup, recommendStrategies: mocks.recommendStrategies,
  getSimConditions: mocks.getSimConditions,
  triggerReplay: mocks.triggerReplay, getReplayStatus: mocks.getReplayStatus,
}))
vi.mock('@/api/ws', () => ({ marketWS: { on: mocks.wsOn } }))

import { useSimStore } from '@/stores/sim'

const EMPTY_ACCOUNT = {
  market_value: 0, cost: 0, unrealized_pnl: 0, realized_pnl: 0,
  total_pnl: 0, position_count: 0,
}

describe('simStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mocks.getSimSnapshot.mockResolvedValue({ code: 200, data: { account: EMPTY_ACCOUNT, positions: [], trades: [], nav: [] } })
    mocks.getSimAccount.mockResolvedValue({ code: 200, data: EMPTY_ACCOUNT })
    mocks.getSimPositions.mockResolvedValue({ code: 200, data: { positions: [] } })
    mocks.getSimTrades.mockResolvedValue({ code: 200, data: { trades: [] } })
    mocks.getSimNav.mockResolvedValue({ code: 200, data: { nav: [] } })
    mocks.getSimRoutes.mockResolvedValue({ code: 200, data: { routes: [] } })
  })

  it('初始状态正确', () => {
    const s = useSimStore()
    expect(s.account).toBeNull()
    expect(s.routes).toEqual([])
    expect(s.loading).toBe(false)
  })

  it('净值拒写提示跨读取失败保留，只有确认已保存的快照才能清除', async () => {
    const s = useSimStore()
    const issue = { trade_date: '2026-12-02', pending_prices: true }
    const snapshot = { account: EMPTY_ACCOUNT, positions: [], trades: [], nav: [] }
    mocks.getSimSnapshot.mockResolvedValueOnce({ code: 200, data: { ...snapshot, nav_save_error: issue } })
    await s.load()
    expect(s.navSaveError).toEqual(issue)
    expect(s.error).toBe('')
    mocks.getSimSnapshot.mockRejectedValueOnce(new Error('网络断开'))
    await s.loadLight()
    expect(s.navSaveError).toEqual(issue)
    expect(s.error).toContain('网络断开')
    await s.loadLight()
    expect(s.navSaveError).toBeNull()
    expect(s.error).toBe('')
  })

  it('load 填充各区块状态', async () => {
    mocks.getSimRoutes.mockResolvedValue({
      code: 200,
      data: { routes: [{
        id: 1, position_key: 'macd-cross', stock_code: '600519.SH', stock_name: '',
        group_key: '', combine: 'or', mode: 'single',
        strategies: [{ key: 'macd-cross', name: 'MACD金叉' }],
        timeframe: '1d', enabled: true,
      }] },
    })
    const s = useSimStore()
    await s.load()
    expect(s.routes.length).toBe(1)
    expect(s.account).toEqual(EMPTY_ACCOUNT)
  })

  it('addSingle 调 addSimRoute 并刷新', async () => {
    mocks.addSimRoute.mockResolvedValue({ code: 200, data: {} })
    const s = useSimStore()
    await s.addSingle('600519', 'macd-cross')
    expect(mocks.addSimRoute).toHaveBeenCalledWith({ stock_code: '600519', strategy_key: 'macd-cross' })
    expect(mocks.getSimRoutes).toHaveBeenCalled()
  })

  it('addCombo 调 addSimCombo', async () => {
    mocks.addSimCombo.mockResolvedValue({ code: 200, data: {} })
    const s = useSimStore()
    await s.addCombo('600519', ['macd-cross', 'rsi-14'], 'and')
    expect(mocks.addSimCombo).toHaveBeenCalledWith({
      stock_code: '600519', strategies: ['macd-cross', 'rsi-14'], combine: 'and',
    })
  })

  it('toggle 独立项走 routes、组合项走 groups', async () => {
    mocks.toggleSimRoute.mockResolvedValue({ code: 200, data: {} })
    mocks.toggleSimGroup.mockResolvedValue({ code: 200, data: {} })
    const s = useSimStore()
    await s.toggle({ id: 1, mode: 'single', group_key: '' } as any, false)
    expect(mocks.toggleSimRoute).toHaveBeenCalledWith(1, false)
    await s.toggle({ id: 2, mode: 'combo', group_key: 'g1' } as any, false)
    expect(mocks.toggleSimGroup).toHaveBeenCalledWith('g1', false)
  })

  it('remove 组合走 groups', async () => {
    mocks.removeSimRoute.mockResolvedValue({ code: 200, data: {} })
    mocks.removeSimGroup.mockResolvedValue({ code: 200, data: {} })
    const s = useSimStore()
    await s.remove({ id: 1, mode: 'single' } as any)
    expect(mocks.removeSimRoute).toHaveBeenCalledWith(1)
    await s.remove({ mode: 'combo', group_key: 'g1' } as any)
    expect(mocks.removeSimGroup).toHaveBeenCalledWith('g1')
  })

  it('轻量刷新只请求一份一致账本，净值与其他三项一起更新，不拉清单', async () => {
    const s = useSimStore()
    const row = { trade_date: '2026-12-17' }
    mocks.getSimSnapshot.mockResolvedValueOnce({ code: 200, data: {
      account: EMPTY_ACCOUNT, positions: [row], trades: [row], nav: [row],
    } })
    await s.loadLight()
    expect(mocks.getSimSnapshot).toHaveBeenCalledTimes(1)
    expect(mocks.getSimAccount).not.toHaveBeenCalled()
    expect(mocks.getSimPositions).not.toHaveBeenCalled()
    expect(mocks.getSimTrades).not.toHaveBeenCalled()
    expect(mocks.getSimNav).not.toHaveBeenCalled()
    expect(mocks.getSimRoutes).not.toHaveBeenCalled()
    expect(s.account).toEqual(EMPTY_ACCOUNT)
    expect(s.trades).toEqual([row])
    expect(s.nav).toEqual([row])
    expect(s.positions).toEqual([row])
  })

  it('挂载触发后台回放后暂停账本读取，失败结束也会取回原账本', async () => {
    mocks.addSimRoute.mockResolvedValueOnce({ code: 200, data: { replay_started: true } })
    mocks.getReplayStatus.mockResolvedValueOnce({ code: 200, data: { running: false, error: '资料不足' } })
    const s = useSimStore()
    await s.addSingle('600519.SH', 'macd-cross', '2026-12-10')
    await s.loadLight()
    expect(mocks.getSimSnapshot).not.toHaveBeenCalled()
    expect(mocks.getSimAccount).not.toHaveBeenCalled()
    await s.pollReplay()
    expect(s.replayMsg).toContain('资料不足')
    expect(mocks.getSimSnapshot).toHaveBeenCalledTimes(1)
    expect(s.account).toEqual(EMPTY_ACCOUNT)
  })

  it('启停、删除与更新收到业务错误时保留真实原因', async () => {
    const route = { mode: 'single', id: 11 } as any
    const failure = { code: 500, msg: '清单写入失败' }
    const s = useSimStore()
    mocks.toggleSimRoute.mockResolvedValueOnce(failure)
    mocks.removeSimRoute.mockResolvedValueOnce(failure)
    mocks.updateSimRouteStrategy.mockResolvedValueOnce(failure)
    await expect(s.toggle(route, false)).rejects.toThrow('清单写入失败')
    await expect(s.remove(route)).rejects.toThrow('清单写入失败')
    await expect(s.updateStrategy(route, { strategyKey: 'test' })).rejects.toThrow('清单写入失败')
    expect(mocks.getSimRoutes).not.toHaveBeenCalled()
  })

  it('推荐进行中阻止第二次请求', async () => {
    const s = useSimStore()
    mocks.recommendStrategies.mockResolvedValue({ code: 200, data: { stock_code: '600519.SH' } })
    await Promise.all([s.recommend('600519.SH'), s.recommend('000001.SZ')])
    expect(mocks.recommendStrategies).toHaveBeenCalledTimes(1)
    expect(s.recoResult?.stock_code).toBe('600519.SH')
  })

  it('回放有缺口必须披露，空数据失败保留后端原始原因', async () => {
    const s = useSimStore()
    mocks.triggerReplay.mockResolvedValueOnce({ code: 200, data: { days: 4, trades: 0, errors: ['缺分时'] } })
    await s.replay()
    expect(s.replayMsg).toContain('1 项异常')
    mocks.triggerReplay.mockRejectedValueOnce({ response: { data: { msg: '缺少日线，未重演' } } })
    await s.replay()
    expect(s.replayMsg).toContain('缺少日线，未重演')
    expect(s.replaying).toBe(false)
  })

  it('挂载保存但后台重演冲突时，明确提示手动重试', async () => {
    mocks.addSimRoute.mockResolvedValueOnce({ code: 200, data: { replay_started: false } })
    mocks.addSimCombo.mockResolvedValueOnce({ code: 200, data: { replay_started: true } })
    const s = useSimStore()
    await s.addSingle('600519.SH', 'macd-cross', '2026-10-12')
    expect(s.replaying).toBe(false)
    expect(s.replayMsg).toContain('挂载已保存')
    expect(s.replayMsg).toContain('重新回放')
    await s.addCombo('600519.SH', ['macd-cross'], 'or', '2026-10-12')
    expect(s.replaying).toBe(true)
    expect(s.replayMsg).not.toContain('挂载已保存')
  })

  it('回放轮询故障显示原因，恢复后同步进度和异常计数', async () => {
    const s = useSimStore()
    s.replaying = true
    mocks.getReplayStatus.mockRejectedValueOnce(new Error('网络中断'))
      .mockResolvedValueOnce({ code: 200, data: { running: true, done: 2, total: 4 } })
      .mockResolvedValueOnce({ code: 200, data: { running: false, result: { days: 4, trades: 2, errors: 2 } } })
    await s.pollReplay()
    expect(s.replayMsg).toContain('网络中断')
    expect(s.replaying).toBe(true)
    await s.pollReplay()
    expect(s.replayMsg).toContain('2 / 4')
    await s.pollReplay()
    expect(s.replaying).toBe(false)
    expect(s.replayMsg).toContain('2 项异常')
  })

  it('实时刷新失败和策略条件不可用均提示，成功后清除提示', async () => {
    const s = useSimStore()
    mocks.getSimSnapshot.mockRejectedValueOnce(new Error('账户查询超时'))
    mocks.getSimConditions.mockResolvedValueOnce({ code: 500, msg: '条件计算失败' })
    await s.loadLight()
    await s.loadConditions()
    expect(s.error).toContain('账户查询超时')
    expect(s.conditionsError).toContain('条件计算失败')
    mocks.getSimConditions.mockResolvedValueOnce({ code: 200, data: { items: [] } })
    await s.loadLight()
    await s.loadConditions()
    expect(s.error).toBe('')
    expect(s.conditionsError).toBe('')
  })

  it('recommend 调 API 并填充 recoResult', async () => {
    mocks.recommendStrategies.mockResolvedValue({
      code: 200,
      data: { stock_code: '600519.SH', market_view: '趋势向上',
              recommendations: [{ strategy_key: 'macd-cross', name: 'MACD金叉', score: 88, reason: '趋势共振' }] },
    })
    const s = useSimStore()
    await s.recommend('600519')
    expect(mocks.recommendStrategies).toHaveBeenCalledWith('600519')
    expect(s.recoResult?.recommendations[0].strategy_key).toBe('macd-cross')
    expect(s.recoError).toBe('')
    expect(s.recoLoading).toBe(false)
  })

  it('recommend 失败填充 recoError', async () => {
    mocks.recommendStrategies.mockRejectedValue(new Error('LLM 不可用'))
    const s = useSimStore()
    await s.recommend('600519')
    expect(s.recoResult).toBeNull()
    expect(s.recoError).toContain('LLM 不可用')
  })

  it('移除策略后允许立即复核，旧条件迟到不能覆盖新清单', async () => {
    const store = useSimStore()
    let finish!: () => void
    mocks.getSimConditions.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: { items: [{ stock_code: '600519.SH', position_key: 'old' }] } })
    })).mockResolvedValueOnce({ code: 200, data: { items: [] } })
    mocks.removeSimRoute.mockResolvedValueOnce({ code: 200, data: {} })
    const previous = store.loadConditions()
    await store.remove({ id: 1, mode: 'single' } as any)
    await store.loadConditions()
    finish()
    await previous
    expect(mocks.getSimConditions).toHaveBeenCalledTimes(2)
    expect(store.conditions).toEqual([])
    expect(store.conditionsLoading).toBe(false)
  })

  it('收到格式不完整的条件响应时不把它当成空清单', async () => {
    const store = useSimStore()
    mocks.getSimConditions.mockResolvedValueOnce({ code: 200, data: {} })
    await store.loadConditions()
    expect(store.conditions).toEqual([])
    expect(store.conditionsError).toContain('不完整')
  })

  it('静默读取跨标签页挂载，撤下旧条件且不强制重画未变化的成交', async () => {
    const store = useSimStore()
    await store.load()
    const initial = store.chartVersion
    const conditionRead = { stock_code: '600519.SH' }
    mocks.getSimConditions.mockResolvedValueOnce({ code: 200, data: { items: [conditionRead] } })
    await store.loadConditions()
    const routes = [{ id: 5, stock_code: '600519.SH', enabled: true }]
    mocks.getSimRoutes.mockResolvedValueOnce({ code: 200, data: { routes } })
    await store.loadLight(true)
    expect(store.routes).toEqual(routes)
    expect(store.conditions).toEqual([])
    expect(store.chartVersion).toBe(initial)
    expect(store.loading).toBe(false)
  })

  it('后台回放刚开始时忽略在挂载提交前发出的状态查询', async () => {
    const store = useSimStore()
    let finish!: () => void
    mocks.getReplayStatus.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: { running: false, result: null } })
    }))
    const obsolete = store.pollReplay()
    mocks.addSimRoute.mockResolvedValueOnce({ code: 200, data: { replay_started: true } })
    await store.addSingle('600519.SH', 'macd-cross', '2026-12-10')
    finish()
    await obsolete
    expect(store.replaying).toBe(true)
    expect(store.replayMsg).toContain('正在回放')
    expect(mocks.getSimSnapshot).not.toHaveBeenCalled()
  })

  it('后台回放开始时作废早先的账本回包', async () => {
    const store = useSimStore()
    let finish!: () => void
    mocks.getSimSnapshot.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: {
        account: { ...EMPTY_ACCOUNT, cost: 500 }, positions: [], trades: [], nav: [],
      } })
    }))
    const obsolete = store.loadLight()
    mocks.getReplayStatus.mockResolvedValueOnce({ code: 200, data: { running: true, done: 1, total: 2 } })
    await store.pollReplay()
    finish()
    await obsolete
    expect(store.replaying).toBe(true)
    expect(store.account).toBeNull()
  })

  it('轻量轮询无新成交不重复重画，成交变化和完整回放会通知图表', async () => {
    const store = useSimStore()
    await store.load()
    const initial = store.chartVersion
    await store.loadLight()
    expect(store.chartVersion).toBe(initial)
    mocks.getSimSnapshot.mockResolvedValue({ code: 200, data: { account: EMPTY_ACCOUNT,
      positions: [], trades: [{ stock_code: '600519.SH', price: 20 }], nav: [] } })
    await store.loadLight()
    expect(store.chartVersion).toBe(initial + 1)
    await store.loadLight()
    expect(store.chartVersion).toBe(initial + 1)
    await store.load()
    expect(store.chartVersion).toBe(initial + 2)
  })

  it('loadConditions 拉取条件清单', async () => {
    mocks.getSimConditions.mockResolvedValue({
      code: 200,
      data: { items: [{ position_key: 'macd-cross', stock_code: '600519.SH',
                        stock_name: '', strategies: [] }] },
    })
    const s = useSimStore()
    await s.loadConditions()
    expect(mocks.getSimConditions).toHaveBeenCalled()
    expect(s.conditions.length).toBe(1)
  })
})
