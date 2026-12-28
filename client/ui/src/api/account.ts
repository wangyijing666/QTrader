import { get, post } from './client'
import type { Asset, PortfolioSummary, HealthStatus, TradeActivityResponse, TradeDeal, TradeOrder } from '@/types'

/** 获取账户资产 */
export function getAsset() {
  return get<Asset>('/api/local/account/asset')
}

/** 获取组合概要（含持仓列表） */
export function getPortfolioSummary(refresh = false) {
  return get<PortfolioSummary>('/api/local/account/portfolio/summary', refresh ? { refresh: 1 } : undefined)
}

/** 获取连接状态 */
export function getAccountHealth() {
  return get<HealthStatus>('/api/local/account/health')
}

/** 手动连接 */
export function connectAccount() {
  return post<{ message: string }>('/api/local/account/connect')
}

/** 获取今日委托 */
export function getTodayOrders(): Promise<TradeActivityResponse<TradeOrder>> {
  return get<TradeOrder[] | null>('/api/local/account/orders')
}

/** 获取今日已发生成交 */
export function getTodayDeals(): Promise<TradeActivityResponse<TradeDeal>> {
  return get<TradeDeal[] | null>('/api/local/account/deals')
}
