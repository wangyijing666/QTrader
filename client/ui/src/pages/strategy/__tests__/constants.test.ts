import { describe, it, expect } from 'vitest'
import { buildTradeMarks, BOX_STRATEGIES, MAIN_CHART_MARK_STRATEGIES, INTRADAY_CHART_STRATEGIES } from '../constants'

/**
 * 图表买卖点标记构建
 *
 * 回归背景（2026-09-25）：原实现只从 `trades`（已平仓的交易对）生成标记，
 * 导致「刚买入未卖出」的股票在图上完全没有买卖点——而选股命中的股票
 * 恰恰都是这种「刚出现买点」的状态。现改为 signals 优先。
 */
describe('buildTradeMarks', () => {
  it('优先用 signals：未平仓的买入也能出标记', () => {
    const marks = buildTradeMarks({
      signals: [{ date: '20260924', signal: 'buy', reason: '上穿 MA20' }],
      trades: [],
    }, 'golden-pit')
    expect(marks).toHaveLength(1)
    expect(marks[0]).toMatchObject({ date: '20260924', signal: 'buy', reason: '上穿 MA20' })
  })

  it('signals 与 trades 同时存在时以 signals 为准（不重复）', () => {
    const marks = buildTradeMarks({
      signals: [
        { date: '20260703', signal: 'buy', reason: 'a' },
        { date: '20260819', signal: 'sell', reason: 'b' },
        { date: '20260924', signal: 'buy', reason: 'c' },
      ],
      trades: [{ entry_date: '20260703', exit_date: '20260819', reason: 'x' }],
    }, 'golden-pit')
    expect(marks).toHaveLength(3)
  })

  it('无 signals 时回退到 trades 的 entry/exit', () => {
    const marks = buildTradeMarks({
      signals: [],
      trades: [{ entry_date: '20260703', exit_date: '20260819', reason: 'x' }],
    }, 'ma-crossover')
    expect(marks.map((m: any) => m.signal)).toEqual(['buy', 'sell'])
    expect(marks[1].date).toBe('20260819')
  })

  it.each(['macd-box', 'macd-box-v2'])('%s 走 pin_signals 专属分支', (key) => {
    const marks = buildTradeMarks({
      pin_signals: [{ date: '20260101', type: 'buy' }],
      signals: [{ date: '20260202', signal: 'sell', reason: '应有而不被采用' }],
      trades: [],
    }, key)
    expect(marks).toHaveLength(1)
    expect(marks[0]).toMatchObject({ date: '20260101', signal: 'buy', signalName: '箱体突破' })
  })

  it('result 为空返回空数组（不崩溃）', () => {
    expect(buildTradeMarks(null, 'golden-pit')).toEqual([])
    expect(buildTradeMarks(undefined, 'golden-pit')).toEqual([])
  })

  it('signals 缺失（旧响应）时不报错', () => {
    const marks = buildTradeMarks({
      trades: [{ entry_date: '20260101', exit_date: '20260102', reason: 'x' }],
    }, 'rsi-14')
    expect(marks).toHaveLength(2)
  })
})

describe('BOX_STRATEGIES', () => {
  it('含 v1 与 v2，且全部登记在主图买卖点表内', () => {
    expect(BOX_STRATEGIES.has('macd-box')).toBe(true)
    expect(BOX_STRATEGIES.has('macd-box-v2')).toBe(true)
    // 箱体类策略都依赖 pin_signals 通道出 B/S —— 漏登记即静默无标记
    for (const key of BOX_STRATEGIES) {
      expect(MAIN_CHART_MARK_STRATEGIES.has(key)).toBe(true)
    }
  })
})

/**
 * 主图买卖点策略登记表
 *
 * 回归背景（2026-09-28）：`shadow-lure` 落地时漏登记，`trade-marks` 恒为空数组
 * → K 线上没有 B/S 买卖点，只剩形态标注，且**不报错**（静默失败）。
 * 新增策略若要显示买卖点，必须在 `MAIN_CHART_MARK_STRATEGIES` 登记。
 */
describe('MAIN_CHART_MARK_STRATEGIES', () => {
  it('形态类策略均已登记（含新增的 shadow-lure）', () => {
    for (const key of ['golden-pit', 'shadow-lure']) {
      expect(MAIN_CHART_MARK_STRATEGIES.has(key)).toBe(true)
    }
  })

  it('箱体类策略均已登记（含新增的 macd-box-v2）', () => {
    for (const key of ['macd-box', 'macd-box-v2']) {
      expect(MAIN_CHART_MARK_STRATEGIES.has(key)).toBe(true)
    }
  })

  it('分时 / 九转走各自标记通道，不在主图登记表内', () => {
    expect(MAIN_CHART_MARK_STRATEGIES.has('intraday-t')).toBe(false)
    expect(MAIN_CHART_MARK_STRATEGIES.has('nine-turn')).toBe(false)
  })

  it('spec 66 新增经典指标类日K策略均已登记', () => {
    for (const key of ['donchian-channel', 'keltner-channel', 'kdj', 'cci', 'williams-r']) {
      expect(MAIN_CHART_MARK_STRATEGIES.has(key)).toBe(true)
    }
  })

  it('spec 66 新增日内策略走分时通道，不在主图登记表内', () => {
    for (const key of ['opening-range', 'dual-thrust', 'vwap-breakout',
                       'vwap-reversion', 'intraday-momentum']) {
      expect(MAIN_CHART_MARK_STRATEGIES.has(key)).toBe(false)
    }
  })

  it('spec 79 新增 abu 移植日K策略均已登记', () => {
    // 回归背景（2026-10-08）：spec 79 新增 4 个策略时本表漏登记，
    // 回测主图 B/S 买卖点静默消失（与 shadow-lure 同一坑）
    for (const key of ['adaptive-ma-cross', 'weekday-effect', 'trend-dip', 'golden-split']) {
      expect(MAIN_CHART_MARK_STRATEGIES.has(key)).toBe(true)
    }
  })
})

describe('INTRADAY_CHART_STRATEGIES', () => {
  it('包含既有分时策略与 spec 66 新增日内策略', () => {
    for (const key of ['intraday-t', 'nine-turn', 'opening-range', 'dual-thrust',
                       'vwap-breakout', 'vwap-reversion', 'intraday-momentum']) {
      expect(INTRADAY_CHART_STRATEGIES.has(key)).toBe(true)
    }
  })
})
