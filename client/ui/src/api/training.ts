import { get, post } from './client'
import type { ApiResponse, KlineData } from '@/types'

/** 随机抽取的训练标的 */
export interface RandomStock {
  code: string
  name: string
}

/** 指定交易日历史分时（训练营回放） */
export interface IntradayReplayData {
  code: string
  date: string
  pre_close: number
  times: string[]
  prices: number[]
  avg_prices: number[]
  volumes: number[]
  amounts: number[]
  opens: number[]
  highs?: number[]
  lows?: number[]
}

/** 买卖点 */
export interface BuyPoint {
  side: 'buy' | 'sell'
  price: number
  qty: number
  day: number
}

/** 一局训练成绩 */
export interface TrainingRecord {
  id: number
  mode: 'daily' | 'intraday'
  stock_code: string
  stock_name: string
  start_date: string
  end_date: string
  initial_capital: number
  final_assets: number
  return_pct: number
  trade_count: number
  buy_points: BuyPoint[]
  created_at: string
}

/** 随机抽取训练标的 */
export function getRandomStock(): Promise<ApiResponse<RandomStock>> {
  return get<RandomStock>('/api/local/training/random-stock')
}

/** 获取一年日K（逐日回放） */
export function getTrainingKline(code: string, days = 250): Promise<ApiResponse<KlineData>> {
  return get<KlineData>('/api/local/training/daily-kline', { code, days })
}

/** 获取指定交易日历史分时（回放播放） */
export function getTrainingIntraday(code: string, date: string): Promise<ApiResponse<IntradayReplayData>> {
  return get<IntradayReplayData>('/api/local/training/intraday', { code, date })
}

/** 保存一局训练成绩 */
export function saveTrainingRecord(record: Partial<TrainingRecord>): Promise<ApiResponse<{ id: number }>> {
  return post<{ id: number }>('/api/local/training/records', record)
}

/** 查询历史成绩（按时间倒序） */
export function getTrainingRecords(mode?: string, limit = 50): Promise<ApiResponse<TrainingRecord[]>> {
  return get<TrainingRecord[]>('/api/local/training/records', { mode, limit })
}
