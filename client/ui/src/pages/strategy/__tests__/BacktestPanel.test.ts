import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import BacktestPanel from '../BacktestPanel.vue'
import { runBacktest } from '@/api/strategies'
import { searchStocks, getQuote } from '@/api/market'
import { createPerformanceSnapshot, getPerformanceCompare } from '@/api/performance'

vi.mock('@/api/strategies', () => ({ runBacktest: vi.fn() }))
vi.mock('@/api/market', () => ({ searchStocks: vi.fn(), getQuote: vi.fn() }))
vi.mock('@/api/performance', () => ({
  createPerformanceSnapshot: vi.fn(),
  getPerformanceCompare: vi.fn(),
}))

const mockRun = vi.mocked(runBacktest)
const mockCompare = vi.mocked(getPerformanceCompare)
const mockSnapshot = vi.mocked(createPerformanceSnapshot)

// 与后端 strategy_loader._BUILTIN_METAS['macd-box'].default_params 同源
// （2026-09-29 全市场寻优结果，见 spec 02-01 §8）
const MACD_BOX = {
  key: 'macd-box',
  name: 'MACD 顶部削节箱体与底部承接箱体',
  description: '按箱体信号回测', version: '1.0', kind: 'strategy', builtin: true,
  timeframe: '1d',
  default_params: {
    macd_fast: 12, macd_slow: 26, macd_signal: 9, min_bars: 30,
    debounce_bars: 12, box_expiry: 12, min_strength: 0.6, min_volume_ratio: 1.0,
  },
}

const QUOTE = {
  code: '600519', name: '贵州茅台', exchange: 'SH',
  last_price: 1505, change: -5, change_pct: -0.33,
  open: 1500, high: 1520, low: 1490,
  last_close: 1505, volume: 100000, amount: 1.5e8, turnover_rate: 0.5,
  market_cap: 1.9e12,
}

function mountPanel(strategy: any = MACD_BOX) {
  return mount(BacktestPanel, {
    props: { strategy, level: '1d', btMode: 'simplified', kline: null },
    global: { plugins: [createPinia()] },
  })
}

/** 确认股票（工具条上的参数 chip / 档位 / 运行按钮都以已确认股票为前提） */
async function selectStock(w: ReturnType<typeof mountPanel>) {
  await w.find('input.stock-input').setValue('600519')
  await w.find('.btn-confirm').trigger('click')
  await flushPromises()
}

/** 打开参数抽屉（方案A：参数收纳在抽屉内） */
async function openDrawer(w: ReturnType<typeof mountPanel>) {
  await w.find('.bt-params-chip').trigger('click')
}

/** 按 label 文本定位抽屉里的参数字段（还有「总天数」「交易成本」等非 schema 字段） */
function fieldByLabel(w: ReturnType<typeof mountPanel>, label: string) {
  return w.findAll('.bt-params-field').find(f => f.find('label').text() === label)
}

describe('BacktestPanel 策略回测面板（方案A：参数抽屉）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(searchStocks).mockResolvedValue({ code: 200, data: [] } as never)
    vi.mocked(getQuote).mockResolvedValue({ code: 200, data: QUOTE } as never)
    mockCompare.mockResolvedValue({
      code: 200,
      data: {
        days: 90, aligned_days: 0,
        real: { source: 'real', days: 90, points: 0, start: null, end: null, return_pct: null, nav: [] },
        backtest: { source: 'backtest', days: 90, points: 0, start: null, end: null, return_pct: null, nav: [] },
      },
    } as never)
    mockSnapshot.mockResolvedValue({ code: 200, data: { saved: 2 } } as never)
  })

  it('工具条：未选股票时只显示输入框；参数 chip 与运行按钮不出现', () => {
    const w = mountPanel(null)
    expect(w.find('.bt-toolbar').exists()).toBe(true)
    expect(w.find('.stock-input').exists()).toBe(true)
    expect(w.find('.bt-params-chip').exists()).toBe(false)
    expect(w.find('.bt-run-btn').exists()).toBe(false)
  })

  it('参数摘要 chip：MACD 系策略显示 12/26/9 · 万1；点开出现抽屉', async () => {
    const w = mountPanel()
    await selectStock(w)
    expect(w.find('.bt-params-chip').text()).toContain('MACD 12/26/9')
    expect(w.find('.bt-params-chip').text()).toContain('万1')
    expect(w.find('.bt-drawer').exists()).toBe(false)

    await openDrawer(w)
    expect(w.find('.bt-drawer').exists()).toBe(true)
    // 关闭（遮罩点击）
    await w.find('.bt-drawer-mask').trigger('click')
    expect(w.find('.bt-drawer').exists()).toBe(false)
  })

  it('macd-box：抽屉按 schema 渲染 8 个参数，默认值取自策略 default_params', async () => {
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)
    const expected: Array<[string, string]> = [
      ['MACD 快线周期', '12'], ['MACD 慢线周期', '26'], ['MACD 信号线周期', '9'],
      ['最少 K 线数', '30'], ['箱体有效根数', '12'], ['品柱强度门槛(分位)', '0.6'],
      ['顶部放量门槛(倍)', '1'], ['防重复间隔(根)', '12'],
    ]
    for (const [label, value] of expected) {
      const f = fieldByLabel(w, label)
      expect(f, `缺少参数字段：${label}`).toBeTruthy()
      expect((f!.find('input').element as HTMLInputElement).value).toBe(value)
    }
    // 固定字段：总天数 / 交易成本 / 初始金额（高级）
    expect(fieldByLabel(w, '总天数')).toBeTruthy()
    expect(fieldByLabel(w, '交易成本')).toBeTruthy()
    expect(fieldByLabel(w, '初始金额')).toBeTruthy()
  })

  it('macd-box-v2：抽屉渲染 10 个策略参数（含 2 个买点过滤项）', async () => {
    const w = mountPanel({
      key: 'macd-box-v2',
      name: 'MACD 箱体 v2（量能位置过滤）',
      timeframe: '1d',
      default_params: {
        macd_fast: 12, macd_slow: 26, macd_signal: 9, min_bars: 30,
        debounce_bars: 12, box_expiry: 12, min_strength: 0.6, min_volume_ratio: 1.0,
        min_vol_trend: 1.2, max_pos_60d: 30,
      },
    })
    await selectStock(w)
    await openDrawer(w)
    const expected: Array<[string, string]> = [
      ['MACD 快线周期', '12'],
      ['买点量能趋势门槛(5日/20日均量，0 关)', '1.2'],
      ['买点位置分位上限(%，100 关)', '30'],
    ]
    for (const [label, value] of expected) {
      const f = fieldByLabel(w, label)
      expect(f, `缺少参数字段：${label}`).toBeTruthy()
      expect((f!.find('input').element as HTMLInputElement).value).toBe(value)
    }
    // 10 个策略参数 + 6 个通用出场族（71-SPEC）+ 8 个仓位模式（75-SPEC）+ 3 个固定字段
    expect(w.findAll('.bt-params-field').length).toBe(27)
  })

  it('仓位模式（75-SPEC）：独立分组 8 字段，默认 fixed；选 kelly 后 payload 上抛', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: { signals: [], trades: [], nav: [], pin_signals: [] },
    } as never)
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)
    const groups = w.findAll('.bt-drawer-grp')
    expect(groups.some(g => g.text().includes('仓位模式'))).toBe(true)
    // 默认 fixed
    const modeField = fieldByLabel(w, '仓位模式')!
    expect((modeField.find('select').element as HTMLSelectElement).value).toBe('fixed')
    // 切 kelly + 胜率 → 应用后 payload 上抛非默认项
    await modeField.find('select').setValue('kelly')
    await fieldByLabel(w, '胜率 %（kelly，取最近回测）')!.find('input').setValue('55')
    await w.find('.bt-drawer .bt-btn-primary').trigger('click')
    await flushPromises()
    const payload = mockRun.mock.calls[0][0] as any
    expect(payload.params.sizing_mode).toBe('kelly')
    expect(payload.params.win_rate).toBe(55)
    // 默认项（0/fixed）不上抛
    expect(payload.params.kelly_scale).toBeUndefined()
    expect(payload.params.pos_max).toBeUndefined()
  })

  it('通用出场族（71-SPEC）：全策略渲染 6 个字段，默认 0=关、ATR 周期 14，独立分组', async () => {
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)
    // 独立分组标题
    const groups = w.findAll('.bt-drawer-grp')
    expect(groups.some(g => g.text().includes('通用出场'))).toBe(true)
    const expected: Array<[string, string]> = [
      ['ATR止损（入场价-N×ATR，0 关）', '0'],
      ['单日暴跌止损（跌幅-N×ATR，0 关）', '0'],
      ['利润回撤止盈（高点回撤-N×ATR，0 关）', '0'],
      ['N日跌破离场（0 关）', '0'],
      ['N个交易日到期平仓（0 关）', '0'],
      ['ATR 周期（出场族共用）', '14'],
    ]
    for (const [label, value] of expected) {
      const f = fieldByLabel(w, label)
      expect(f, `缺少通用出场字段：${label}`).toBeTruthy()
      expect((f!.find('input').element as HTMLInputElement).value).toBe(value)
    }
  })

  it('通用出场族：设置 ATR止损=2 后应用，payload.params.stop_loss_atr_n 上抛', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: { signals: [], trades: [], nav: [], pin_signals: [] },
    } as never)
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)
    await fieldByLabel(w, 'ATR止损（入场价-N×ATR，0 关）')!.find('input').setValue('2')
    await w.find('.bt-drawer .bt-btn-primary').trigger('click')
    await flushPromises()
    const payload = mockRun.mock.calls[0][0] as any
    expect(payload.params.stop_loss_atr_n).toBe(2)
    // 未改动的出场参数默认 0（关闭）、ATR 周期 14
    expect(payload.params.pre_atr_stop_n).toBe(0)
    expect(payload.params.atr_period).toBe(14)
  })

  it('未声明 schema 的策略：抽屉只有口径字段，chip 显示参数计数', async () => {
    const w = mountPanel({ key: 'ma-crossover', default_params: { fast: 10, slow: 30 } })
    await selectStock(w)
    await openDrawer(w)
    expect(fieldByLabel(w, 'MACD 快线周期')).toBeUndefined()
    expect(fieldByLabel(w, '总天数')).toBeTruthy()
    expect(fieldByLabel(w, '交易成本')).toBeTruthy()
    // 无策略参数时 chip 只显示成本口径
    expect(w.find('.bt-params-chip').text()).toContain('万1')
  })

  it('strategy 为 null：不崩溃且无参数入口', () => {
    const w = mountPanel(null)
    expect(w.find('.bt-toolbar').exists()).toBe(true)
    expect(w.find('.bt-params-chip').exists()).toBe(false)
  })

  it('抽屉「应用并回测」：改动值整体上抛、抽屉收起、runBacktest 收到改动后的值', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: { signals: [], trades: [], nav: [], pin_signals: [] },
    } as never)
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)

    await fieldByLabel(w, '箱体有效根数')!.find('input').setValue('20')
    await fieldByLabel(w, '品柱强度门槛(分位)')!.find('input').setValue('0.8')
    await w.find('.bt-drawer .bt-btn-primary').trigger('click')
    await flushPromises()

    expect(mockRun).toHaveBeenCalledTimes(1)
    const payload = mockRun.mock.calls[0][0] as any
    expect(payload.strategy_key).toBe('macd-box')
    expect(payload.count).toBe(240)
    expect(payload.params.box_expiry).toBe(20)
    expect(payload.params.min_strength).toBe(0.8)
    // 未改动的参数沿用策略默认值
    expect(payload.params.debounce_bars).toBe(12)
    expect(payload.params.min_volume_ratio).toBe(1)
    // 应用后抽屉收起
    expect(w.find('.bt-drawer').exists()).toBe(false)
  })

  it('恢复默认：抽屉内改动后点恢复，字段回到策略 default_params', async () => {
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)
    await fieldByLabel(w, '箱体有效根数')!.find('input').setValue('40')
    await w.find('.bt-drawer .bt-btn-ghost').trigger('click')
    expect((fieldByLabel(w, '箱体有效根数')!.find('input').element as HTMLInputElement).value).toBe('12')
  })

  it('天数档位：点选设值，runBacktest.count 跟随；已有结果时点档位立即重跑', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: { signals: [], trades: [], nav: [], pin_signals: [] },
    } as never)
    const w = mountPanel()
    await selectStock(w)

    await w.findAll('.bt-day-chip').find(c => c.text() === '500日')!.trigger('click')
    expect(w.find('.bt-day-chip.on').text()).toBe('500日')
    await w.find('.bt-run-btn').trigger('click')
    await flushPromises()
    expect((mockRun.mock.calls[0][0] as any).count).toBe(500)

    // 已有结果 → 再点档位直接重跑（调区间即看结果）
    await w.findAll('.bt-day-chip').find(c => c.text() === '120日')!.trigger('click')
    await flushPromises()
    expect(mockRun).toHaveBeenCalledTimes(2)
    expect((mockRun.mock.calls[1][0] as any).count).toBe(120)
  })

  it('参数按策略记忆：回测后写入 localStorage，重新挂载同名策略自动带出', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: { signals: [], trades: [], nav: [], pin_signals: [] },
    } as never)
    const w = mountPanel()
    await selectStock(w)
    await openDrawer(w)
    await fieldByLabel(w, '防重复间隔(根)')!.find('input').setValue('18')
    await w.find('.bt-drawer .bt-btn-primary').trigger('click')
    await flushPromises()
    expect(mockRun).toHaveBeenCalledTimes(1)

    // 重新挂载（模拟离开再回页面）：记忆值自动恢复，默认值不再生效
    const w2 = mountPanel()
    await selectStock(w2)
    await openDrawer(w2)
    expect((fieldByLabel(w2, '防重复间隔(根)')!.find('input').element as HTMLInputElement).value).toBe('18')
    // 无记忆的参数仍取策略 default_params
    expect((fieldByLabel(w2, '箱体有效根数')!.find('input').element as HTMLInputElement).value).toBe('12')
  })

  it('回测成功后读取净值对比，点击记录快照会写入并刷新', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: { run_id: 27, signals: [], trades: [], nav: [], pin_signals: [], metrics: {} },
    } as never)
    const w = mountPanel()
    await selectStock(w)
    await w.find('.bt-run-btn').trigger('click')
    await flushPromises()

    expect(mockRun).toHaveBeenCalledWith(expect.objectContaining({ stock_code: '600519.SH' }))
    expect(mockCompare).toHaveBeenCalledWith({ days: 90, strategy_key: 'macd-box', stock_code: '600519.SH' })
    const btn = w.findAll('button').find(b => b.text().includes('记录今日快照'))
    expect(btn).toBeTruthy()
    await btn!.trigger('click')
    await flushPromises()
    expect(mockSnapshot).toHaveBeenCalledWith({
      run_id: 27,
    })
    expect(w.text()).toContain('已记录 2 条净值快照')
  })

  it('切换策略后才返回的旧回测不能作为当前策略的快照', async () => {
    let finish!: (response: Awaited<ReturnType<typeof runBacktest>>) => void
    mockRun.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const w = mountPanel()
    await selectStock(w)
    await w.find('.bt-run-btn').trigger('click')
    await w.setProps({ strategy: { ...MACD_BOX, key: 'ma-crossover' } })
    finish({ code: 200, data: { run_id: 81, signals: [], trades: [], nav: [], metrics: {} } } as never)
    await flushPromises()
    expect(w.find('.snapshot-btn').exists()).toBe(false)
    expect(mockSnapshot).not.toHaveBeenCalled()
  })

  it('归档失败时保留成绩，显示原因并禁用快照', async () => {
    mockRun.mockResolvedValue({ code: 200, data: { run_id: null, storage_error: '本次回测归档失败',
      nav: [{ date: '20261202', cash: 240, market_value: 800, total: 1040 }],
      signals: [], trades: [], pin_signals: [], metrics: { total_return_pct: 4 } } } as never)
    const w = mountPanel()
    await selectStock(w)
    await w.find('.bt-run-btn').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('本次回测归档失败')
    expect(w.find('.snapshot-btn').attributes('disabled')).toBeDefined()
    expect(w.emitted('nav')?.slice(-1)[0]?.[0]).toEqual([{ date: '20261202', cash: 240, market_value: 800, total: 1040 }])
    expect(mockSnapshot).not.toHaveBeenCalled()
  })

  it('指标条在图表（#chart 插槽）之前渲染：回测完成后第一眼看到成绩单', async () => {
    mockRun.mockResolvedValue({
      code: 200, data: {
        signals: [{ date: '20260601', signal: 'buy', price: 10 }],
        trades: [], nav: [], pin_signals: [],
        metrics: { total_return_pct: 5, win_rate: 50, max_drawdown: 3 },
      },
    } as never)
    const w = mountPanel()
    await selectStock(w)
    await w.find('.bt-run-btn').trigger('click')
    await flushPromises()

    const html = w.html()
    const mIdx = html.indexOf('metrics-row')
    const sIdx = html.indexOf('信号与交易记录')
    expect(mIdx).toBeGreaterThan(-1)
    expect(sIdx).toBeGreaterThan(mIdx)
    expect(w.find('.metrics-row .metric-card').exists()).toBe(true)
  })
})
