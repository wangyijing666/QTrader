/**
 * 策略页子组件共享常量与工具
 * 从 StrategyPage.vue（1244 行）分解时抽取，被 BacktestPanel / KlineSignalChart / StrategyPage 共用。
 */

/** 走势分析图表模式（与个股详情页一致） */
export type BtChartMode = 'intraday' | '5day' | 'kline' | 'week' | 'month' | 'quarter' | 'year'

/** 回测参数 schema（BacktestPanel 声明、BacktestParamsDrawer 按 schema 渲染） */
export interface BtParamSchema {
  key: string
  label: string
  type: 'number' | 'bool' | 'select'
  min?: number
  max?: number
  step?: number
  options?: Array<{ value: any; label: string }>
}

/** 一套完整回测参数（面板 ↔ 参数抽屉 的交接载体，抽屉「应用」时整体上抛） */
export interface BtParamValues {
  days: number
  commission: string
  cash: number
  params: Record<string, any>
}

/** K 线周期映射（走势图 tab → 请求周期/根数） */
export const PERIOD_MAP: Record<string, string> = { kline: '1d', week: '1w', month: '1M', quarter: '1Q', year: '1Y' }
export const PERIOD_COUNT: Record<string, number> = { kline: 240, week: 104, month: 60, quarter: 40, year: 20 }

/**
 * 箱体类策略（macd-box 及其过滤版 v2）
 *
 * 它们共用一批专属逻辑：K 线 B/S 走 `pin_signals` 通道、信号表按 pin 展开、
 * 前端模拟交易与纯信号胜率/盈亏比、指标 tab 只留 MACD。
 * **新增此类策略改这一处**，避免在多处 `=== 'macd-box'` 上各补一遍（易漏）。
 */
export const BOX_STRATEGIES: ReadonlySet<string> = new Set(['macd-box', 'macd-box-v2'])

/**
 * 主图买卖点（B/S）标记支持的策略
 *
 * **新增策略若要在 K 线上显示买卖点，必须在此登记**：漏登记会让 `trade-marks`
 * 恒为空数组——图上只剩形态标注、没有 B/S，且不报错、静默失败（shadow-lure 落地
 * 时正是踩了这个坑）。
 *
 * 分时（intraday-t）与九转（nine-turn）走各自的标记通道，不在此列。
 */
export const MAIN_CHART_MARK_STRATEGIES: ReadonlySet<string> = new Set([
  ...BOX_STRATEGIES, 'macd-cross', 'rsi-14', 'boll-band', 'bias', 'momentum',
  'golden-pit', 'shadow-lure',
  // spec 66 新增经典指标类（1d）
  'donchian-channel', 'keltner-channel', 'kdj', 'cci', 'williams-r',
  // spec 79 新增 abu 移植策略（1d，走 signals/trades 通用通道）
  'adaptive-ma-cross', 'weekday-effect', 'trend-dip', 'golden-split',
])

/**
 * 分时图默认优先显示的分时（1m）策略
 *
 * 这些策略回测级为 1m，默认走分时图（按时间轴定位买卖点），而非把 1m 数据
 * 当日K 渲染。新增分时策略默认切分时图时在此登记。
 */
export const INTRADAY_CHART_STRATEGIES: ReadonlySet<string> = new Set([
  'intraday-t', 'nine-turn',
  // spec 66 新增日内策略（1m）
  'opening-range', 'dual-thrust', 'vwap-breakout', 'vwap-reversion', 'intraday-momentum',
])

/**
 * 回测买卖点标记（K 线主图/信号表共用）
 * - 箱体类（macd-box / v2）：用 pin_signals 日期 = 箱体突破点
 * - 其他策略：trades 首仓/平仓
 */
export function buildTradeMarks(result: any, strategyKey: string) {
  if (!result) return []
  if (BOX_STRATEGIES.has(strategyKey)) {
    return (result.pin_signals || []).map((s: any) => ({
      date: s.date, signal: s.type === 'buy' ? 'buy' : 'sell',
      reason: s.type === 'buy' ? '箱体突破买入' : '箱体跌破卖出',
      signalName: s.type === 'buy' ? '箱体突破' : '箱体跌破',
    }))
  }
  // 策略信号优先：`trades` 只含「已平仓」的交易对，刚买入尚未卖出的单子不在其中——
  // 而选股命中的股票通常正是「刚出现买点」这种状态，只用 trades 会导致图上没有任何买卖点
  const signals = result.signals || []
  if (signals.length > 0) {
    return signals.map((s: any) => ({
      date: s.date,
      signal: s.signal,
      reason: s.reason || (s.signal === 'buy' ? '买入' : '卖出'),
    }))
  }
  const marks: Array<{ date: string; signal: string; reason?: string; signalName?: string }> = []
  for (const t of result.trades) {
    marks.push({ date: t.entry_date, signal: 'buy', reason: t.reason || '买入' })
    marks.push({ date: t.exit_date, signal: 'sell', reason: t.reason || '卖出' })
  }
  return marks
}