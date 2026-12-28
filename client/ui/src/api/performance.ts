import { get, post } from './client'

/** 归一净值点（首个快照为 1.0） */
export interface PerformancePoint {
  snap_date: string
  total_asset: number
  nav_index: number
}

/** 单一来源净值序列 */
export interface PerformanceSeries {
  source: 'real' | 'backtest'
  days: number
  points: number
  start: string | null
  end: string | null
  return_pct: number | null
  nav: PerformancePoint[]
  aligned_return_pct?: number
  error?: string
}

/** 实盘 vs 回测共同日期对齐结果 */
export interface PerformanceCompare {
  days: number
  aligned_days?: number
  aligned_start?: string
  aligned_end?: string
  real: PerformanceSeries
  backtest: PerformanceSeries
  divergence_pct?: number
  note?: string
  error?: string
}

export interface PerformanceSnapshotResult {
  saved?: number
  real?: Record<string, unknown>
  backtest?: Record<string, unknown>
  error?: string
}

/** 读取实盘/回测净值序列 */
export function getPerformanceSnapshots(params: {
  source?: 'real' | 'backtest'
  days?: number
  strategy_key?: string
  stock_code?: string
} = {}) {
  return get<PerformanceSeries>('/api/local/performance/snapshots', params)
}

/** 读取共同日期对齐的实盘/回测对比 */
export function getPerformanceCompare(params: {
  days?: number
  strategy_key?: string
  stock_code?: string
} = {}) {
  return get<PerformanceCompare>('/api/local/performance/compare', params)
}

/** 立即记录实盘快照，并提供策略/标的时同时记录回测快照 */
export function createPerformanceSnapshot(params: {
  run_id?: number
  params?: Record<string, unknown>
  strategy_key?: string
  stock_code?: string
  count?: number
  cash?: number
} = {}) {
  return post<PerformanceSnapshotResult>('/api/local/performance/snapshot', params, 120000)
}
