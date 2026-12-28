import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const mocks = vi.hoisted(() => ({
  load: vi.fn(), loadLight: vi.fn(),
  addSingle: vi.fn(), addCombo: vi.fn(), toggle: vi.fn(), remove: vi.fn(),
  updateStrategy: vi.fn(),
  recommend: vi.fn(), loadConditions: vi.fn(),
  initRealtime: vi.fn(), stopRealtime: vi.fn(),
  replay: vi.fn(), pollReplay: vi.fn(),
  getStrategyList: vi.fn(), triggerSimTick: vi.fn(),
  searchStocks: vi.fn(),
  state: {
    account: {
      market_value: 11000, cost: 10005, unrealized_pnl: 995,
      realized_pnl: 0, total_pnl: 995, position_count: 1,
    },
    positions: [{
      strategy_key: 'macd-cross', stock_code: '600519.SH', stock_name: '贵州茅台',
      qty: 1000, can_use_qty: 0, avg_price: 10.005, last_price: 11,
      market_value: 11000, cost: 10005, pnl: 995, pnl_pct: 9.9,
    }],
    trades: [{
      // 重演场景：成交归属日与批量写入时间不同日（写入时间仅作悬浮提示）
      trade_date: '2026-09-28', traded_at: '2026-10-07 23:06:40',
      strategy_key: 'macd-cross', stock_code: '600519.SH', stock_name: '贵州茅台',
      side: 'buy', price: 10, qty: 1000, amount: 10000, fees: 5, reason: '金叉',
    }],
    nav: [],
    routes: [
      {
        id: 1, position_key: 'macd-cross', stock_code: '600519.SH',
        stock_name: '贵州茅台', group_key: '', combine: 'or', mode: 'single',
        strategies: [{ key: 'macd-cross', name: 'MACD金叉', timeframe: '1d' }],
        timeframe: '1d', enabled: true,
      },
      {
        id: 2, position_key: 'g:abc', stock_code: '000001.SZ',
        stock_name: '平安银行', group_key: 'abc', combine: 'or', mode: 'combo',
        strategies: [
          { key: 'macd-cross', name: 'MACD金叉', timeframe: '1d' },
          { key: 'rsi-14', name: 'RSI超买超卖', timeframe: '1d' },
        ],
        timeframe: '1d', enabled: true,
      },
      {
        // 混合周期组合：日线 + 分时 策略各归其列
        id: 3, position_key: 'g:mix', stock_code: '600513.SH',
        stock_name: '石头的财富', group_key: 'mix', combine: 'and', mode: 'combo',
        strategies: [
          { key: 'macd-cross', name: 'MACD金叉', timeframe: '1d' },
          { key: 'intraday-t', name: '分时做T', timeframe: '1m' },
        ],
        timeframe: '1d', enabled: true,
      },
    ],
    loading: false, error: '',
    recoLoading: false, recoResult: null, recoError: '',
    conditions: [],
    replaying: false, replayMsg: '',
  } as Record<string, any>,
}))

vi.mock('@/stores/sim', async () => {
  const { reactive } = await import('vue')
  return { useSimStore: () => Object.assign(reactive(mocks.state), {
    load: mocks.load, loadLight: mocks.loadLight,
    addSingle: mocks.addSingle, addCombo: mocks.addCombo,
    toggle: mocks.toggle, remove: mocks.remove,
    updateStrategy: mocks.updateStrategy,
    recommend: mocks.recommend, loadConditions: mocks.loadConditions,
    initRealtime: mocks.initRealtime, stopRealtime: mocks.stopRealtime,
    replay: mocks.replay, pollReplay: mocks.pollReplay,
  }) }
})
vi.mock('@/api/strategies', () => ({ getStrategyList: mocks.getStrategyList }))
vi.mock('@/api/sim', () => ({ triggerSimTick: mocks.triggerSimTick }))
vi.mock('@/api/market', () => ({ searchStocks: mocks.searchStocks }))

import SimPage from '../SimPage.vue'
import { useSimStore } from '@/stores/sim'

/** 原始挂载清单 mock（个别用例临时替换后需还原） */
const originalRoutes = mocks.state.routes

describe('SimPage', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    // jsdom 未实现 window.confirm；默认用户点「确定」
    vi.stubGlobal('confirm', vi.fn(() => true))
    mocks.getStrategyList.mockResolvedValue({
      code: 200,
      data: [
        { key: 'macd-cross', name: 'MACD金叉', timeframe: '1d', enabled: true, description: '' },
        { key: 'rsi-14', name: 'RSI超买超卖', timeframe: '1d', enabled: true, description: '' },
        { key: 'intraday-t', name: '分时做T', timeframe: '1m', enabled: true, description: '' },
        { key: 'nine-turn', name: '神奇九转', timeframe: '5m', enabled: true, description: '' },
      ],
    })
    // 默认无联想结果（个别用例自设）
    mocks.searchStocks.mockResolvedValue({ code: 200, data: [] })
  })

  function mountPage() {
    return mount(SimPage, {
      global: {
        plugins: [createPinia()],
        // 成交图自身的数据拉取由 TradesChart.test.ts 覆盖，这里只验证接线
        stubs: {
          TradesChart: {
            name: 'TradesChart',
            props: ['codes'],
            template: '<div class="trades-chart-stub" />',
          },
        },
      },
    })
  }

  it('渲染账户指标、独立项与组合项', async () => {
    const w = mountPage()
    await flushPromises()
    expect(w.text()).toContain('贵州茅台')
    expect(w.text()).toContain('MACD金叉')                 // 策略名
    expect(w.text()).toContain('RSI超买超卖')              // 组合项内多策略
    expect(w.text()).toContain('995')                     // 总盈亏
    w.unmount()
  })

  it.each([true, false])('净值拒写明确区分已保存成交和未保存估值 %s', async pending => {
    const store = useSimStore()
    store.navSaveError = { trade_date: '2026-12-02', pending_prices: pending }
    const w = mountPage()
    try {
      await flushPromises()
      const message = w.get('[role="alert"]').text()
      expect(message).toContain('2026-12-02 的净值未保存')
      expect(message).toContain('已成交的记录仍有效')
      expect(message.includes('临时估值')).toBe(pending)
      expect(w.text()).toContain('贵州茅台')
      store.navSaveError = null
      await flushPromises()
      expect(w.text()).not.toContain('净值未保存')
    } finally {
      store.navSaveError = null
      w.unmount()
    }
  })

  it('策略列拆为「日线策略/分时策略」两个表头', async () => {
    const w = mountPage()
    await flushPromises()
    const heads = w.findAll('table thead th').map(t => t.text())
    expect(heads).toContain('日线策略')
    expect(heads).toContain('分时策略')
    w.unmount()
  })

  it('策略按周期分列纵向排列，无该周期策略则为空', async () => {
    // 回归背景（2026-10-08 页面调试）：策略横向长串拼接挤占操作按钮宽度，
    // 改为 日线/分时 两列，同日线多策略纵向排列
    const w = mountPage()
    await flushPromises()
    const rows = w.findAll('table tbody tr')
    const dayCells = rows.map(r => r.findAll('td')[1]?.text() ?? '')
    const minCells = rows.map(r => r.findAll('td')[2]?.text() ?? '')

    // 第 1 行独立项（1d 策略）：日线列有名，分时列为空
    expect(dayCells[0]).toContain('MACD金叉')
    expect(minCells[0]).toBe('')
    // 第 3 行混合周期组合：日线列只有 MACD金叉（无分时策略混入）
    expect(dayCells[2]).toContain('MACD金叉')
    expect(dayCells[2]).not.toContain('分时做T')
    expect(minCells[2]).toContain('分时做T')
    w.unmount()
  })

  it('股票列中文名与代码上下两行显示（不复用代码当名称）', async () => {
    const w = mountPage()
    await flushPromises()
    const cell = w.findAll('table tbody tr')[0].find('.stock-cell')
    expect(cell.find('.stock-name').text()).toBe('贵州茅台')
    expect(cell.find('.stock-code').text()).toBe('600519.SH')
    w.unmount()
  })

  it('股票名为空时只显示代码一次（不重复渲染）', async () => {
    mocks.state.routes = [{
      id: 9, position_key: 'boll-band', stock_code: '600513.SH',
      stock_name: '', group_key: '', combine: 'or', mode: 'single',
      strategies: [{ key: 'boll-band', name: '布林带', timeframe: '1d' }],
      timeframe: '1d', enabled: true,
    }]
    const w = mountPage()
    await flushPromises()
    const cell = w.find('table tbody .stock-cell')
    expect(cell.text()).toBe('600513.SH')     // 仅一次，不出现 "600513.SH600513.SH"
    w.unmount()
    mocks.state.routes = originalRoutes
  })

  it('选股框位于挂载清单表格上方', async () => {
    const w = mountPage()
    await flushPromises()
    const card = w.findAll('section.card').find(s => s.text().includes('挂载清单'))!
    const html = card.element.innerHTML
    expect(html.indexOf('add-row')).toBeLessThan(html.indexOf('<table'))
    w.unmount()
  })

  it('股票代码输入框给联想提示，选中回填带后缀代码', async () => {
    // 需求（2026-10-09）：挂载清单的代码输入框与顶栏搜索同源给出代码+名称提示，
    // 选中即回填（顶栏是跳详情页，这里只填值，不跳转）
    mocks.searchStocks.mockResolvedValue({
      code: 200,
      data: [{ code: '600519.SH', name: '贵州茅台' }],
    })
    const w = mountPage()
    await flushPromises()
    const input = w.find('input[placeholder="股票代码 如 600519"]')
    await input.setValue('600519')
    await input.trigger('input')
    await new Promise(r => setTimeout(r, 260))       // 跨过 200ms 防抖
    await flushPromises()

    const items = w.findAll('.suggest-dropdown li')
    expect(items.length).toBe(1)
    expect(items[0].text()).toContain('600519.SH')
    expect(items[0].text()).toContain('贵州茅台')

    await items[0].trigger('mousedown')
    expect((input.element as HTMLInputElement).value).toBe('600519.SH')
    expect(w.find('.suggest-dropdown').exists()).toBe(false)   // 选中后收起
    w.unmount()
  })

  it('无联想结果时不显示下拉', async () => {
    const w = mountPage()
    await flushPromises()
    const input = w.find('input[placeholder="股票代码 如 600519"]')
    await input.setValue('zzzz')
    await input.trigger('input')
    await new Promise(r => setTimeout(r, 260))
    await flushPromises()
    expect(w.find('.suggest-dropdown').exists()).toBe(false)
    w.unmount()
  })

  it('策略下拉只含 1d/1m（排除 5m）', async () => {
    const w = mountPage()
    await flushPromises()
    const opts = w.findAll('select option').map(o => o.text())
    expect(opts.some(t => t.includes('MACD金叉'))).toBe(true)
    expect(opts.some(t => t.includes('神奇九转'))).toBe(false)
    w.unmount()
  })

  it('策略下拉按「日线策略/分时策略」分组', async () => {
    const w = mountPage()
    await flushPromises()
    const groups = w.findAll('select optgroup').map(g => g.attributes('label'))
    expect(groups).toContain('日线策略')
    expect(groups).toContain('分时策略')
    // 1d 归日线组、1m 归分时组
    const dayGroup = w.findAll('select optgroup').find(g => g.attributes('label') === '日线策略')!
    expect(dayGroup.findAll('option').map(o => o.text())).toContain('MACD金叉')
    const minGroup = w.findAll('select optgroup').find(g => g.attributes('label') === '分时策略')!
    expect(minGroup.findAll('option').map(o => o.text())).toContain('分时做T')
    w.unmount()
  })

  it('成交流水显示成交日而非写入时间', async () => {
    // 回归背景（2026-10-08）：列里渲染的是 traded_at，历史重演批量写入
    // 让 2023~2026 的成交全部显示成重演当晚（10-07 假期），被误读为"假期成交"
    const w = mountPage()
    await flushPromises()
    expect(w.text()).toContain('成交日')
    expect(w.text()).toContain('2026-09-28')
    expect(w.text()).not.toContain('2026-10-07')
    w.unmount()
  })

  it('成交图可选股票为流水 ∪ 持仓 ∪ 挂载清单（去重）', async () => {
    const w = mountPage()
    await flushPromises()
    const codes = w.findComponent({ name: 'TradesChart' }).props('codes') as Array<{ code: string }>
    // mock 里流水/持仓均为 600519.SH，挂载清单含 600519.SH / 000001.SZ / 600513.SH
    expect(codes.map(c => c.code)).toEqual(['600519.SH', '000001.SZ', '600513.SH'])
    w.unmount()
  })

  it('切到组合模式显示策略多选', async () => {
    const w = mountPage()
    await flushPromises()
    const comboBtn = w.findAll('button').find(b => b.text() === '组合')!
    await comboBtn.trigger('click')
    expect(w.find('.combo-picker').exists()).toBe(true)
    w.unmount()
  })

  it('组合多选按日线/分时分组', async () => {
    const w = mountPage()
    await flushPromises()
    const comboBtn = w.findAll('button').find(b => b.text() === '组合')!
    await comboBtn.trigger('click')
    const titles = w.findAll('.pick-group-title').map(t => t.text())
    expect(titles).toContain('日线策略')
    expect(titles).toContain('分时策略')
    w.unmount()
  })

  it('空代码提交不调 add 且提示错误', async () => {
    const w = mountPage()
    await flushPromises()
    const addBtn = w.findAll('button').find(b => b.text() === '添加')!
    await addBtn.trigger('click')
    expect(mocks.addSingle).not.toHaveBeenCalled()
    expect(w.text()).toContain('请填写股票代码')
    w.unmount()
  })

  it('勾选启用开关调 toggle（传挂载项）', async () => {
    const w = mountPage()
    await flushPromises()
    const cb = w.find('table input[type="checkbox"]')
    await cb.setValue(false)
    expect(mocks.toggle).toHaveBeenCalled()
    expect(mocks.toggle.mock.calls[0][0]).toMatchObject({ id: 1 })
    w.unmount()
  })

  it('AI 推荐卡片：输入代码点按钮调 recommend', async () => {
    const w = mountPage()
    await flushPromises()
    expect(w.text()).toContain('AI 策略推荐')
    const input = w.find('input[placeholder="股票代码（AI 判别）"]')
    expect(input.exists()).toBe(true)
    await input.setValue('600519.SH')
    const btn = w.findAll('button').find(b => b.text().includes('AI 推荐'))!
    await btn.trigger('click')
    expect(mocks.recommend).toHaveBeenCalledWith('600519.SH')
    w.unmount()
  })

  it('渲染 AI 推荐结果（定性 + 策略列表）', async () => {
    mocks.state.recoResult = {
      stock_code: '600519.SH', market_view: '趋势向上，量能配合',
      recommendations: [
        { strategy_key: 'macd-cross', name: 'MACD金叉死叉', score: 88, reason: '趋势共振' },
      ],
    }
    const w = mountPage()
    await flushPromises()
    expect(w.text()).toContain('趋势向上，量能配合')
    expect(w.text()).toContain('MACD金叉死叉')
    expect(w.text()).toContain('趋势共振')
    mocks.state.recoResult = null
    w.unmount()
  })

  it('点「条件」展开按买/卖/其他分组显示', async () => {
    mocks.state.conditions = [{
      position_key: 'macd-cross', stock_code: '600519.SH', stock_name: '贵州茅台',
      strategies: [{
        strategy_key: 'macd-cross', name: 'MACD 金叉死叉',
        conditions: [
          { label: 'DIF 上穿 DEA（金叉）', side: 'buy', satisfied: false, detail: 'DIF=1.2 上穿 DEA=1.1' },
          { label: 'DIF 下穿 DEA（死叉）', side: 'sell', satisfied: false, detail: '—' },
          { label: '数据充足', side: 'other', satisfied: true, detail: '≥35 根' },
        ],
        buy_ready: false, sell_ready: false,
      }],
    }]
    const w = mountPage()
    await flushPromises()
    const btn = w.findAll('button').find(b => b.text() === '条件')!
    await btn.trigger('click')
    expect(w.text()).toContain('买入条件')
    expect(w.text()).toContain('卖出条件')
    expect(w.text()).toContain('其他条件')
    expect(w.text()).toContain('DIF 上穿 DEA（金叉）')
    expect(w.text()).toContain('DIF=1.2 上穿 DEA=1.1')
    mocks.state.conditions = []
    w.unmount()
  })

  it('点「编辑」独立项显示策略下拉，保存调 updateStrategy 带新策略', async () => {
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    const sel = w.find('table select')
    expect(sel.exists()).toBe(true)
    await sel.setValue('rsi-14')
    await w.findAll('button').find(b => b.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(mocks.updateStrategy).toHaveBeenCalled()
    const [item, payload] = mocks.updateStrategy.mock.calls[0]
    expect(item.mode).toBe('single')
    expect(payload.strategyKey).toBe('rsi-14')
    w.unmount()
  })

  it('组合项编辑显示多选与合并方式，保存带 strategies/combine', async () => {
    const w = mountPage()
    await flushPromises()
    const editBtns = w.findAll('button').filter(b => b.text() === '编辑')
    await editBtns[1].trigger('click')                       // 第二行=组合项
    expect(w.find('table .edit-picker').exists()).toBe(true)
    await w.findAll('button').find(b => b.text() === '保存')!.trigger('click')
    await flushPromises()
    const [item, payload] = mocks.updateStrategy.mock.calls[0]
    expect(item.mode).toBe('combo')
    expect(payload.strategies).toEqual(['macd-cross', 'rsi-14'])
    expect(payload.combine).toBe('or')
    w.unmount()
  })

  it('编辑中点「取消」退出编辑态且不提交', async () => {
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '编辑')!.trigger('click')
    expect(w.find('table select').exists()).toBe(true)
    await w.findAll('button').find(b => b.text() === '取消')!.trigger('click')
    expect(w.find('table select').exists()).toBe(false)
    expect(mocks.updateStrategy).not.toHaveBeenCalled()
    w.unmount()
  })

  it('添加挂载时把起始日传给 store', async () => {
    const w = mountPage()
    await flushPromises()
    await w.find('input[placeholder="股票代码 如 600519"]').setValue('600519')
    await w.find('.add-row select').setValue('rsi-14')
    await w.find('input[type="date"]').setValue('2026-01-01')
    await w.findAll('button').find(b => b.text() === '添加')!.trigger('click')
    await flushPromises()
    expect(mocks.addSingle).toHaveBeenCalledWith('600519', 'rsi-14', '2026-01-01', { priority: 5, max_position_pct: 0.15, stop_loss_pct: 0.08 })
    w.unmount()
  })

  it('风控参数无效时不添加挂载', async () => {
    const w = mountPage()
    await flushPromises()
    await w.find('input[placeholder="股票代码 如 600519"]').setValue('600519')
    await w.find('.add-row select').setValue('rsi-14')
    const riskInputs = w.findAll('.risk-input')
    await riskInputs[1].setValue('150')
    await w.findAll('button').find(b => b.text() === '添加')!.trigger('click')
    await flushPromises()
    expect(mocks.addSingle).not.toHaveBeenCalled()
    expect(w.text()).toContain('风控参数无效')
    w.unmount()
  })

  it('挂载清单含「起始日」列', async () => {
    const w = mountPage()
    await flushPromises()
    expect(w.find('table thead').text()).toContain('起始日')
    w.unmount()
  })

  it('风控列与表头对齐，优先级零与小数比例准确显示，缺失值不冒充默认值', async () => {
    mocks.state.routes = [
      { ...originalRoutes[0], priority: 0, max_position_pct: 0.125, stop_loss_pct: 0.08, start_date: '2026-10-12' },
      originalRoutes[1],
    ]
    const w = mountPage()
    try {
      await flushPromises()
      const rows = w.findAll('.routes-table tbody tr')
      const cells = rows[0].findAll('td')
      expect(cells).toHaveLength(w.findAll('.routes-table th').length)
      expect(cells[3].text()).toContain('优先级 0')
      expect(cells[3].text()).toContain('12.5%')
      expect(cells[3].text()).toContain('8%')
      expect(cells[4].text()).toBe('2026-10-12')
      expect(rows[1].findAll('td')[3].text()).not.toContain('15%')
      expect(w.findAll('label').map(l => l.text())).toEqual(expect.arrayContaining([
        '优先级', '单股上限 (%)', '止损 (%)',
      ]))
    } finally {
      w.unmount()
      mocks.state.routes = originalRoutes
    }
  })

  it('多只股票挂载相同策略时，条件与编辑只操作选中股票', async () => {
    mocks.state.routes = [originalRoutes[0], { ...originalRoutes[0], id: 7, stock_code: '000001.SZ', stock_name: '平安银行' }]
    mocks.state.conditions = mocks.state.routes.map((r: any) => ({
      ...r, strategies: [{ strategy_key: r.position_key, name: r.stock_name + '的条件', conditions: [] }],
    }))
    const w = mountPage()
    try {
      await flushPromises()
      await w.findAll('button').filter(b => b.text() === '条件')[1].trigger('click')
      expect(w.findAll('.cond-row')).toHaveLength(1)
      expect(w.get('.cond-row').text()).toContain('平安银行的条件')
      expect(w.get('.cond-row').text()).not.toContain('贵州茅台的条件')
      await w.findAll('button').filter(b => b.text() === '编辑')[1].trigger('click')
      expect(w.findAll('.routes-table .strat-cell select')).toHaveLength(1)
      await w.findAll('button').find(b => b.text() === '保存')!.trigger('click')
      expect(mocks.updateStrategy.mock.calls[0][0]).toMatchObject({ id: 7 })
    } finally {
      w.unmount()
      mocks.state.routes = originalRoutes
      mocks.state.conditions = []
    }
  })

  it('空清单不允许重演，删除挂载前须确认', async () => {
    vi.stubGlobal('confirm', vi.fn(() => false))
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '删除')!.trigger('click')
    expect(mocks.remove).not.toHaveBeenCalled()
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('600519.SH'))
    w.unmount()
    mocks.state.routes = []
    const empty = mountPage()
    try {
      await flushPromises()
      expect(empty.findAll('button').find(b => b.text() === '重新回放')!.attributes('disabled')).toBeDefined()
    } finally {
      empty.unmount()
      mocks.state.routes = originalRoutes
    }
  })

  it('未执行的手动撮合不能显示为成交零笔，回放期间禁止重复触发', async () => {
    mocks.triggerSimTick.mockResolvedValueOnce({ code: 200, data: { executed: [], errors: [], skipped: 'replaying' } })
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '手动触发')!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('未执行')
    expect(w.text()).not.toContain('成交 0 笔')
    w.unmount()
    mocks.state.replaying = true
    const active = mountPage()
    try {
      await flushPromises()
      expect(active.findAll('button').find(b => b.text() === '手动触发')!.attributes('disabled')).toBeDefined()
    } finally {
      active.unmount()
      mocks.state.replaying = false
    }
  })

  it('重演进行中重开页面，先查询进度并暂停账本和条件读取', async () => {
    mocks.state.replaying = true
    const w = mountPage()
    try {
      await flushPromises()
      expect(mocks.pollReplay).toHaveBeenCalledTimes(1)
      expect(mocks.load).not.toHaveBeenCalled()
      expect(mocks.loadConditions).not.toHaveBeenCalled()
    } finally {
      w.unmount()
      mocks.state.replaying = false
    }
  })

  it.each([
    ['non_trading_day', '非交易日'], ['calendar_unverified', '交易日历'], ['no_routes', '挂载'],
  ])('手动撮合跳过时解释原因 %s', async (skipped, reason) => {
    mocks.triggerSimTick.mockResolvedValueOnce({ code: 200, data: { executed: [], errors: [], skipped } })
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '手动触发')!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain(reason)
    expect(w.text()).not.toContain(skipped)
    expect(w.text()).not.toContain('成交 0 笔')
    w.unmount()
  })

  it('说明条件计算截至日期及日线盘中预览，历史信号不会冒充实时', async () => {
    mocks.state.conditions = [{
      position_key: 'macd-cross', stock_code: '600519.SH', stock_name: '贵州茅台',
      strategies: [
        { strategy_key: 'a', name: '历史日线', conditions: [], as_of: '20261218', buy_ready: true },
        { strategy_key: 'b', name: '今日预览', conditions: [], as_of: '20261221101530', realtime_preview: true },
        { strategy_key: 'c', name: '时间缺失', conditions: [], as_of: null, sell_ready: true },
      ],
    }]
    const w = mountPage()
    try {
      await flushPromises()
      await w.findAll('button').find(b => b.text() === '条件')!.trigger('click')
      const groups = w.findAll('.cond-title')
      expect(groups[0].text()).toContain('截至 2026-12-18')
      expect(groups[0].text()).toContain('买入条件满足')
      expect(groups[1].text()).toContain('盘中预览 2026-12-21 10:15:30')
      expect(groups[2].text()).toContain('行情时间未核实')
      expect(groups[2].find('.ready').exists()).toBe(false)
    } finally {
      mocks.state.conditions = []
      w.unmount()
    }
  })

  it('可以明确选择只触发日线策略，默认保持分时策略和条件单', async () => {
    mocks.triggerSimTick.mockResolvedValue({ code: 200, data: { executed: [], errors: [] } })
    const w = mountPage()
    await flushPromises()
    const frame = w.get<HTMLSelectElement>('select[aria-label="触发周期"]')
    expect(frame.element.value).toBe('1m')
    await frame.setValue('1d')
    await w.findAll('button').find(b => b.text() === '手动触发')!.trigger('click')
    await flushPromises()
    expect(mocks.triggerSimTick).toHaveBeenCalledOnce()
    expect(mocks.triggerSimTick).toHaveBeenCalledWith('1d')
    expect(w.text()).toContain('已检查日线策略')
    w.unmount()
  })

  it('撮合时额外披露条件单错误', async () => {
    mocks.triggerSimTick.mockResolvedValueOnce({ code: 200, data: { executed: [], errors: [], condition_errors: [{ error: '超时' }] } })
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text() === '手动触发')!.trigger('click')
    await flushPromises()
    expect(w.text()).toContain('条件单异常 1 项')
    expect(w.text()).toContain('超时')
    w.unmount()
  })

  it('重新进入页面后接管迟到的自动回放，并在结束时更新条件', async () => {
    vi.useFakeTimers()
    const w = mountPage()
    const sim = useSimStore()
    try {
      await flushPromises()
      expect(mocks.pollReplay).toHaveBeenCalledTimes(1)
      sim.replaying = true
      await w.vm.$nextTick()
      const run = w.get('button.btn').element
      expect(run.hasAttribute('disabled')).toBe(true)
      mocks.pollReplay.mockImplementationOnce(async () => {
        sim.replaying = false
        return true
      })
      await vi.advanceTimersByTimeAsync(1500)
      expect(mocks.pollReplay).toHaveBeenCalledTimes(2)
      expect(mocks.loadConditions).toHaveBeenCalledTimes(2)
      expect(run.hasAttribute('disabled')).toBe(false)
    } finally {
      sim.replaying = false
      w.unmount()
      vi.useRealTimers()
    }
  })

  it('空闲时先确定回放状态，再静默刷新账本和跨标签修改的挂载', async () => {
    vi.useFakeTimers()
    const w = mountPage()
    try {
      await flushPromises()
      await vi.advanceTimersByTimeAsync(15000)
      expect(mocks.pollReplay).toHaveBeenCalledTimes(2)
      expect(mocks.loadLight).toHaveBeenCalledWith(true)
      expect(mocks.pollReplay.mock.invocationCallOrder[1]).toBeLessThan(mocks.loadLight.mock.invocationCallOrder[0])
    } finally {
      w.unmount()
      vi.useRealTimers()
    }
  })

  it('首屏尚未加载就离开时，不得在后台启动轮询', async () => {
    vi.useFakeTimers()
    try {
      const w = mountPage()
      w.unmount()
      await vi.advanceTimersByTimeAsync(31000)
      expect(mocks.loadLight).not.toHaveBeenCalled()
      expect(mocks.pollReplay).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('点「重新回放」调 store.replay', async () => {
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('重新回放'))!.trigger('click')
    await flushPromises()
    expect(mocks.replay).toHaveBeenCalled()
    w.unmount()
  })

  it('挂载起始日默认空（不默认触发历史重演清账本）', async () => {
    const w = mountPage()
    await flushPromises()
    const dateInput = w.find('input[type="date"]')
    expect((dateInput.element as HTMLInputElement).value).toBe('')
    w.unmount()
  })

  it('起始日留空添加不弹确认框；带起始日则先确认', async () => {
    const w = mountPage()
    await flushPromises()
    await w.find('input[placeholder="股票代码 如 600519"]').setValue('600519')
    await w.find('.add-row select').setValue('rsi-14')
    await w.findAll('button').find(b => b.text() === '添加')!.trigger('click')
    await flushPromises()
    expect(window.confirm).not.toHaveBeenCalled()          // 留空 = 不回放，无需确认
    expect(mocks.addSingle).toHaveBeenCalledWith('600519', 'rsi-14', '', { priority: 5, max_position_pct: 0.15, stop_loss_pct: 0.08 })

    await w.find('input[type="date"]').setValue('2026-01-01')
    await w.find('input[placeholder="股票代码 如 600519"]').setValue('600519')
    await w.find('.add-row select').setValue('rsi-14')   // 首次添加成功后已清空
    await w.findAll('button').find(b => b.text() === '添加')!.trigger('click')
    await flushPromises()
    expect(window.confirm).toHaveBeenCalled()              // 设了起始日 = 清账本，须确认
    w.unmount()
  })

  it('确认框点「取消」：添加不提交、回放不触发', async () => {
    vi.stubGlobal('confirm', vi.fn(() => false))
    const w = mountPage()
    await flushPromises()
    await w.findAll('button').find(b => b.text().includes('重新回放'))!.trigger('click')
    await flushPromises()
    expect(mocks.replay).not.toHaveBeenCalled()

    await w.find('input[placeholder="股票代码 如 600519"]').setValue('600519')
    await w.find('.add-row select').setValue('rsi-14')
    await w.find('input[type="date"]').setValue('2026-01-01')
    await w.findAll('button').find(b => b.text() === '添加')!.trigger('click')
    await flushPromises()
    expect(mocks.addSingle).not.toHaveBeenCalled()
    w.unmount()
  })
})
