import { get, TIMEOUT } from './client'
import type { ApiResponse } from '@/types'

export interface BriefOverview {
  date: string
  prev_date: string
  advancers: number
  decliners: number
  flat: number
  total: number
  median_change_pct: number
  mean_change_pct?: number
  total_amount_yi: number
  up_ratio: number
  /** 计入涨跌统计的只数（无前收的新股/停牌不计入） */
  covered?: number
  flat_ratio?: number
  suspicious?: boolean
  data_warning?: string | null
  note?: string
}

export interface SectorRow {
  industry: string
  change_pct: number
  stocks: number
  up_ratio: number
}

export interface BriefPick {
  stock_code: string
  stock_name?: string
  industry: string
  score: number
  momentum_pct: number | null
  /** 低波动因子取负号后的值（越小越平稳） */
  volatility?: number | null
  turnover_rate: number | null
  roe: number | null
}

export interface MorningBrief {
  date?: string
  generated_at?: string
  error?: string
  overview?: BriefOverview
  sectors?: {
    count: number
    top: SectorRow[]
    bottom: SectorRow[]
    dropped: string[]
    min_stocks?: number
    note?: string
  }
  picks?: {
    picks: BriefPick[]
    picks_total: number
    universe: number
    industries: number
    coverage: Record<string, number>
    excluded_no_industry?: number
    /** 因子计算窗口（动量/波动回溯区间） */
    window?: { start: string; end: string; bars: number }
    note?: string
    disclaimer?: string
  }
  freshness?: { stale?: string[]; warn?: string[] }
  disclaimer?: string
}

export interface ReportMetric {
  as_of: string
  window: number
  unit: string
  source: string
  value: number | null
  valid: number
  candidates: number
  reason: string | null
  representative: boolean
  small_direction: number | null
}

export type BriefBoardGroup = 'industry' | 'concept'

export interface BriefRotationBoard {
  board_id: string
  name: string
  group: BriefBoardGroup
  return_1d_pct: number | null
  return_pct: number | null
  excess_1d_pp: number | null
  excess_pp: number | null
  net_inflow_cny: number | null
  net_inflow_1d_cny: number | null
  fund_observed_days: number
  fund_positive_days: number
  breadth_pct: number | null
  previous_state: string | null
  price_flow: string
  duration: string
  evidence_link: string
}

export interface BriefRotation {
  trade_date: string
  window: number
  known_at: string
  status: 'ready' | 'partial' | 'unavailable'
  reason: string | null
  supplemented?: boolean
  groups: Partial<Record<BriefBoardGroup, {
    status: 'ready' | 'partial' | 'unavailable'
    reason: string | null
    version: string | null
    fund_version: string | null
    coverage: { board_count: number; states_observed: number; price_flow_pairs: number } | null
  }>>
  stages: {
    key: 'strengthening' | 'continuing' | 'cooling'
    label: string
    basis: string
    matched_count: number
    watch: string
    boards: BriefRotationBoard[]
  }[]
}

export interface BriefReport {
  trade_date: string
  market_as_of: string
  generated_at: string
  mode: 'formal' | 'market_recalculation'
  archived?: boolean
  status: 'available' | 'partial' | 'unavailable'
  reason?: string | null
  coverage: { count: number; baseline: number }
  rotation?: BriefRotation
  market?: {
    r1: ReportMetric
    r5: ReportMetric
    breadth?: ReportMetric[]
    amount?: ReportMetric | null
    turnover_ratio: ReportMetric
  } | null
  picks?: Partial<NonNullable<MorningBrief['picks']>> & { error?: string }
}

export function getBriefReport(tradeDate?: string): Promise<ApiResponse<BriefReport>> {
  return get<BriefReport>('/api/local/brief/report', { trade_date: tradeDate }, TIMEOUT.SLOW)
}

export function getBriefReportDates(): Promise<ApiResponse<{ today: string; trading: boolean | null; dates: string[] }>> {
  return get<{ today: string; trading: boolean | null; dates: string[] }>('/api/local/brief/report/dates')
}

/** 生成盘前晨报（市场概览 + 行业强度 + 行业中性化多因子关注池 + 数据缺口） */
export function getMorningBrief(date?: string): Promise<ApiResponse<MorningBrief>> {
  const q = date ? `?date=${encodeURIComponent(date)}` : ''
  return get<MorningBrief>(`/api/local/brief/today${q}`)
}

/** 库内最近交易日（倒序）——晨报独立页面的日期选择器（spec 54 §2.5） */
export function getBriefDates(limit = 30): Promise<ApiResponse<{ dates: string[] }>> {
  return get<{ dates: string[] }>('/api/local/brief/dates', { limit })
}
