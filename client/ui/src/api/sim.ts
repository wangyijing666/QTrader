import { get, post, put, del } from './client'
import type { SimAccount, SimPosition, SimTrade, SimNav, SimRoute, SimStrategyRecommend,
  SimConditionsItem } from '@/types'

/** 当前进程最近一次未能保存净值的日期及持仓估值状态。 */
export interface SimNavSaveError {
  trade_date: string
  pending_prices: boolean
}

/** 同锁读取账本，账户和持仓使用当前估值，净值只取已提交记录。 */
export function getSimSnapshot() {
  return get<{
    account: SimAccount; positions: SimPosition[]; trades: SimTrade[]; nav: SimNav[]
    nav_save_error?: SimNavSaveError
  }>('/api/local/sim/snapshot')
}

/** 账户概览 */
export function getSimAccount() {
  return get<SimAccount>('/api/local/sim/account')
}

/** 持仓明细 */
export function getSimPositions() {
  return get<{ positions: SimPosition[] }>('/api/local/sim/positions')
}

/** 成交流水（倒序）；stockCode 非空时只取该股（成交图用） */
export function getSimTrades(limit = 50, stockCode = '') {
  const params: Record<string, unknown> = { limit }
  if (stockCode) params.stock_code = stockCode
  return get<{ trades: SimTrade[] }>('/api/local/sim/trades', params)
}

/** 每日净值（倒序） */
export function getSimNav(limit = 60) {
  return get<{ nav: SimNav[] }>('/api/local/sim/nav', { limit })
}

/** 交易清单 */
export function getSimRoutes() {
  return get<{ routes: SimRoute[] }>('/api/local/sim/routes')
}

/** 新增独立挂载（股票 + 单策略） */
export function addSimRoute(payload: {
  stock_code: string; strategy_key: string; stock_name?: string; start_date?: string
  priority?: number; max_position_pct?: number; stop_loss_pct?: number
}) {
  return post<SimRoute & { replay_started?: boolean }>('/api/local/sim/routes', payload)
}

/** 新增组合挂载（股票 + 多策略共管一仓，按 or/and 合并） */
export function addSimCombo(payload: {
  stock_code: string; strategies: string[]; combine: 'or' | 'and'
  stock_name?: string; start_date?: string
  priority?: number; max_position_pct?: number; stop_loss_pct?: number
}) {
  return post<SimRoute & { replay_started?: boolean }>('/api/local/sim/routes', payload)
}

/** 启停独立挂载项 */
export function toggleSimRoute(id: number, enabled: boolean) {
  return put<{ id: number; enabled: boolean }>(`/api/local/sim/routes/${id}`, { enabled })
}

/** 删除独立挂载项 */
export function removeSimRoute(id: number) {
  return del<{ id: number }>(`/api/local/sim/routes/${id}`)
}

/** 启停整个组合 */
export function toggleSimGroup(groupKey: string, enabled: boolean) {
  return put<{ group_key: string; enabled: boolean }>(
    `/api/local/sim/groups/${groupKey}`, { enabled })
}

/** 删除整个组合 */
export function removeSimGroup(groupKey: string) {
  return del<{ group_key: string }>(`/api/local/sim/groups/${groupKey}`)
}

/** 修改独立挂载项所用的策略 */
export function updateSimRouteStrategy(id: number, strategyKey: string) {
  return put<SimRoute>(`/api/local/sim/routes/${id}`, { strategy_key: strategyKey })
}

/** 修改组合挂载项的策略集合与合并方式 */
export function updateSimCombo(groupKey: string, strategies: string[], combine: 'or' | 'and') {
  return put<SimRoute>(`/api/local/sim/groups/${groupKey}`, { strategies, combine })
}

/** 手动触发一轮（跳过交易时段门） */
export function triggerSimTick(timeframe: '1m' | '1d' = '1m') {
  type Issue = { stock_code?: string; condition_id?: number; error?: string }
  return post<{ executed: unknown[]; errors: Issue[]; condition_errors?: Issue[]; skipped?: string }>('/api/local/sim/tick', { timeframe })
}

/** AI 策略推荐（对该股判别适合的内置策略，spec 67，仅展示） */
export function recommendStrategies(stockCode: string) {
  return post<SimStrategyRecommend>('/api/local/sim/recommend',
    { stock_code: stockCode }, 120000)
}

/** 策略条件清单（各挂载项的条件 + 当前是否满足，spec 68） */
export function getSimConditions() {
  return get<{ items: SimConditionsItem[]; error?: string }>('/api/local/sim/conditions')
}

/** 历史重演（同步）：重置账本并从各挂载项起始日逐日重放（类回测） */
export function triggerReplay(payload: { start_date?: string; end_date?: string } = {}) {
  return post<{ days: number; trades: number; errors: any[]
    started: string | null; ended: string | null }>(
    '/api/local/sim/replay', payload, 600000)
}

/** 历史重演进度（后台自动回放轮询用） */
export function getReplayStatus() {
  return get<{ running: boolean; done: number; total: number; current: string | null
    result: { days: number; trades: number; errors: number } | null
    error: string | null }>('/api/local/sim/replay/status')
}

// ── 条件触发单（spec 77） ──────────────────────────────────────────

export interface SimConditionOrder {
  id: number; stock_code: string; mount_id: number | null
  side: 'buy' | 'sell'; cond_type: string
  trigger_price: number; qty_pct: number; status: string
  triggered_at: string | null; triggered_price: number | null
  source: string; created_at: string; expire_eod: 0 | 1 | boolean
}

/** 条件单列表（status: pending/triggered/cancelled/expired，缺省全部） */
export function getSimConditionOrders(status = '', mountId?: number) {
  const q: Record<string, string | number> = {}
  if (status) q.status = status
  if (mountId != null) q.mount_id = mountId
  return get<{ orders: SimConditionOrder[] }>('/api/local/sim/condition-orders', q)
}

/** 挂条件单（结构化或文本二选一；文本走服务端 29-SPEC 解析器） */
export function addSimConditionOrder(payload: {
  request_id?: string
  stock_code: string; side?: string; cond_type?: string; trigger_price?: number
  text?: string; mount_id?: number; qty_pct?: number; source?: string; expire_eod?: boolean
}) {
  return post<SimConditionOrder>('/api/local/sim/condition-orders', payload)
}

/** 撤销条件单（仅 pending） */
export function cancelSimConditionOrder(id: number) {
  return del<{ cancelled: boolean }>(`/api/local/sim/condition-orders/${id}`)
}
