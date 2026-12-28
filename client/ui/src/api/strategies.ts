import { get, post, put } from './client'

export interface StrategyMeta {
  key: string
  name: string
  description: string
  version: string
  timeframe: string
  kind: string
  default_params: Record<string, any>
  builtin: boolean
}

export interface StrategyCode {
  key: string
  source: string
  builtin: boolean
}

export interface BacktestResult {
  run_id?: number | null
  storage_error?: string
  strategy_key: string
  stock_code: string
  stock_name: string
  period: { start: string; end: string; bars: number }
  params: Record<string, any>
  signals: BacktestSignal[]
  trades: Trade[]
  metrics: BacktestMetrics
  nav: NavPoint[]
  pin_bars?: Array<{ date: string; type: string; strength: number; box_high: number; box_low: number }>
  pin_signals?: Array<{ date: string; type: string; strength: number; box_center_date: string }>
  /** MACD 叠加数据（DIF/DEA/柱状图时间序列） */
  macd_data?: Array<{ date: string; dif: number; dea: number; hist: number }>
  /** MACD 信号点（含当时 DIF/DEA/HIST 值） */
  macd_signals?: Array<{ date: string; signal: string; reason: string; price: number; dif: number; dea: number; hist: number }>
  /** 双均线叠加数据（ma-crossover 等带 fast/slow 参数的策略，快慢线序列按 K 线日期对齐） */
  ma_data?: {
    dates: string[]
    fast_period: number
    slow_period: number
    fast: (number | null)[]
    slow: (number | null)[]
  }
  /** 布林带叠加数据（boll-band 等带 period/devfactor 参数的策略，三线序列按 K 线日期对齐） */
  boll_data?: {
    dates: string[]
    period: number
    devfactor: number
    mid: (number | null)[]
    upper: (number | null)[]
    lower: (number | null)[]
  }
  /** 乖离率叠加数据（bias 等带 bias_period 参数的策略，百分比序列按 K 线日期对齐） */
  bias_data?: {
    dates: string[]
    period: number
    buy_threshold: number
    sell_threshold: number
    bias: (number | null)[]
  }
  /** 动量叠加数据（momentum 等带 momentum_period 参数的策略，ROC 百分比序列按 K 线日期对齐） */
  roc_data?: {
    dates: string[]
    period: number
    buy_threshold: number
    sell_threshold: number
    roc: (number | null)[]
  }
  /** 形态标注：各策略自定义形状，为每个买点标出关键日与文字说明，供逐段核对算法识别 */
  pattern_marks?: Array<{
    buy_date: string
    detail: string
    /** 黄金坑专有：前期拉升 / 横盘平台 / 挖坑各段边界 */
    pullback_start?: string
    pullback_peak?: string
    platform_start?: string
    platform_end?: string
    /** 形态关键日（黄金坑 = 放量长上影日；上下引 = 放量长上影日） */
    shadow_date?: string
    /** 上下引专有：前提条件里的前期涨停日 */
    limit_up_date?: string
    /** 上下引专有：触发日与买点类型（up = 上引回踩 / down = 下引震仓） */
    trigger_date?: string
    buy_kind?: string
  }>
}

export interface BacktestSignal {
  date: string
  /** 分时级别信号的时间（HH:mm，纯信号模式 ml-intraday） */
  time?: string
  signal: 'buy' | 'sell'
  reason: string
  price: number
  /** ML 预测置信度（0-1，纯信号模式） */
  confidence?: number
}

export interface Trade {
  entry_date: string
  /** 分时级别成交时间（HH:mm；日K回测无此字段） */
  entry_time?: string
  entry_price: number
  exit_date: string
  /** 分时级别成交时间（HH:mm；日K回测无此字段） */
  exit_time?: string
  exit_price: number
  side: string
  qty: number
  pnl: number
  pnl_pct: number
  hold_days: number
  reason: string
}

export interface BacktestMetrics {
  total_return: number
  total_return_pct: number
  win_rate: number
  trade_count: number
  max_drawdown: number
  sharpe_ratio: number
  avg_hold_days: number
  annual_return: number
  sqn: number
  calmar: number
  avg_daily_return: number
  best_daily_return: number
  worst_daily_return: number
}

export interface NavPoint {
  date: string
  cash: number
  market_value: number
  total: number
}

/** 获取策略列表 */
export function getStrategyList() {
  return get<StrategyMeta[]>('/api/local/strategy/list')
}

/** 获取策略详情 */
export function getStrategyDetail(key: string) {
  return get<any>(`/api/local/strategy/${key}`)
}

/** 获取策略统计 */
export function getStrategyCounts() {
  return get<{ total: number; builtin: number; user: number }>('/api/local/strategy/counts')
}

/** 获取策略代码 */
export function getStrategyCode(key: string) {
  return get<StrategyCode>(`/api/local/strategy/${key}/code`)
}

/** 获取策略元数据（含完整 meta.json） */
export function getStrategyMeta(key: string) {
  return get<any>(`/api/local/strategy/${key}/meta`)
}

/** 更新策略元数据 */
export function updateStrategyMeta(key: string, meta: Record<string, any>) {
  return put<{ key: string }>(`/api/local/strategy/${key}/meta`, meta)
}

/** 执行策略选股扫描 */
export function runBacktest(params: {
  strategy_key: string
  stock_code: string
  count?: number
  cash?: number
  params?: Record<string, any>
}) {
  // 60s 超时：ml-intraday 等多天 1m 回测（count=天数×240）耗时较长，
  // 默认 NORMAL(15s) 会误报超时（32-ML分时策略）
  return post<BacktestResult>('/api/local/strategy/backtest', params, 60000)
}

// ── 策略选股（全市场扫描）──

export interface ScanHit {
  code: string
  name: string
  /** 信号日期 YYYYMMDD */
  date: string
  signal: 'buy'
  reason: string
  price: number
}

export interface ScanResult {
  hits: ScanHit[]
  /** 实际扫描的股票数 */
  scanned: number
  hit_count: number
  elapsed_ms: number
}

/** 支持选股的策略 key 列表 */
export function getScannableStrategies() {
  return get<string[]>('/api/local/strategy/scan/supported')
}

/** 执行策略选股（全市场扫描，约 15-20 秒，超时设 120s） */
export function scanStrategy(params: {
  strategy_key: string
  lookback_days?: number
  bar_days?: number
  params?: Record<string, any>
  codes?: string[]
}) {
  return post<ScanResult>('/api/local/strategy/scan', params, 120000)
}
