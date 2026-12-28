import client from './client'
import type { ApiResponse } from '@/types'

export interface PatternAggItem {
  func: string
  name: string
  bullish_count: number
  bearish_count: number
  count: number
  strong: number
  direction: 'bullish' | 'bearish' | 'neutral'
}

export interface PatternScanResult {
  date: string
  total: number
  scanned: number
  patterns: PatternAggItem[]
}

export interface PatternStockItem {
  code: string
  name: string
  close: number
  change_pct: number
  strength: number
  signal_dir: 'bullish' | 'bearish'
  signal_date: string
}

export interface PatternDetail {
  date: string
  func: string
  name: string
  direction: 'bullish' | 'bearish' | 'neutral'
  total: number
  items: PatternStockItem[]
}

// 全市场形态扫描首次约 20s（C 计算 6700 只 × 61 形态），超过默认 15s 超时，
// 故本组请求单独放宽到 30s；扫描结果有 600s 缓存，命中后秒级返回。
const PATTERN_TIMEOUT = 30000

/** 形态聚合统计（表格数据）；date 回溯历史交易日，refresh 强制重算 */
export function fetchPatterns(date?: string, refresh = false) {
  return client
    .get<ApiResponse<PatternScanResult>>('/api/local/market/patterns', {
      params: { date: date || undefined, refresh: refresh ? 1 : undefined },
      timeout: PATTERN_TIMEOUT,
    })
    .then((r) => r.data)
}

/** 单形态个股列表 */
export function fetchPatternDetail(func: string, date?: string, refresh = false) {
  return client
    .get<ApiResponse<PatternDetail>>(`/api/local/market/patterns/${func}`, {
      params: { date: date || undefined, refresh: refresh ? 1 : undefined },
      timeout: PATTERN_TIMEOUT,
    })
    .then((r) => r.data)
}
