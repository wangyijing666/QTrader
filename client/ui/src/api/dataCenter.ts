import { get } from './client'
import type { ApiResponse, KlineCalendar, KlineImportEntry, NewsCalendar } from '@/types'

export type ReportKind = 'brief' | 'review'

export interface ReportCalendarDay {
  date: string
  status: 'generated' | 'archived' | 'backfilled' | 'legacy' | 'missing' | 'pending' | 'closed' | 'future'
    | 'unverified' | 'running' | 'postponed' | 'failed' | 'skipped' | 'cancelled'
  reason: string | null
  market_as_of: string | null
  finished_at: string | null
  can_run: boolean
}

export interface ReportCalendar {
  month: string
  today: string
  days: ReportCalendarDay[]
  last_backfill?: ReportBackfillHistory | null
}

export interface ReportBackfillHistory {
  status: string
  error: string | null
  result: {
    start_date?: string
    end_date?: string
    done?: number
    total?: number
    filled?: number
    skipped?: number
    failed?: number
    reason?: string | null
    day_results?: Record<string, { status: 'filled' | 'skipped' | 'unavailable' | 'failed'; reason?: string }>
  } | null
}

export interface KlineMinuteCoverage {
  codes: string[]
  days: {
    date: string
    missing_1m: number
    missing_5m: number
    conflict_codes: string[]
    can_backfill: boolean
    blocked_reason: string | null
  }[]
}

/** 按可信交易日历查询整月的日报状态。 */
export function getReportCalendar(kind: ReportKind, month?: string): Promise<ApiResponse<ReportCalendar>> {
  return get(`/api/local/data-center/reports/${kind}/calendar`, { month })
}

/** 查询自然月的日 K 覆盖，不触发采集。 */
export function getKlineCalendar(month?: string): Promise<ApiResponse<KlineCalendar>> {
  return get('/api/local/data-center/kline/calendar', { month })
}

/** 查询日期对应的通达信日线结果。 */
export function getKlineImports(date: string): Promise<ApiResponse<{ date: string; imports: KlineImportEntry[] }>> {
  return get('/api/local/data-center/kline/imports', { date })
}

/** 查询盘后分钟任务范围内最近五个收盘日的入库缺口。 */
export function getKlineMinuteCoverage(): Promise<ApiResponse<KlineMinuteCoverage>> {
  return get('/api/local/data-center/kline/minute-coverage')
}

/** 查询自然月个股新闻收录量，不触发采集。 */
export function getNewsCalendar(month?: string): Promise<ApiResponse<NewsCalendar>> {
  return get('/api/local/data-center/news/calendar', { month })
}

export interface NewsWatchCoverage {
  trade_date: string
  cutoff: string | null
  watch_count: number | null
  pending_windows: number
  unverified_windows: number
  tail_missing: boolean
  can_backfill: boolean
  reason: string
}

/** 查询指定日期的关注快讯断点和范围核实情况。 */
export function getNewsWatchCoverage(date: string): Promise<ApiResponse<NewsWatchCoverage>> {
  return get('/api/local/data-center/news/watch-coverage', { date })
}
