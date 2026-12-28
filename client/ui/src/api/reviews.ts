import { get, post } from './client'
import type { ReportMetric } from './brief'
import type {
  ApiResponse, MarketReview, MarketReviewDateStat,
  PlanReviewItem, ReviewDateStat, ReviewDay,
  ReviewStockDay, ReviewStockRun,
} from '@/types'

interface ReviewSection<T> {
  status: 'ready' | 'partial' | 'unavailable' | 'empty'
  reason?: string | null
  data?: T
}

interface ReviewMarketMetrics {
  r1?: ReportMetric
  r5?: ReportMetric
  amount?: ReportMetric
  turnover_ratio?: ReportMetric
  breadth?: ReportMetric[]
}

export interface ReviewCoverage {
  count?: number
  baseline?: number
  ranked_count?: number
  observed_board_count?: number
  board_count?: number
}

export interface ReviewRotationWindow {
  sessions: number
  price_rank: number | null
  return_pct: number | null
  excess_pp: number | null
  breadth_pct: number | null
  valid_count?: number | null
  candidate_count?: number | null
  net_inflow_cny: number | null
  fund_observed_sessions: number
  price_flow: string | null
  evidence_link: string | null
}

export interface ReviewRotationBoard {
  board_id: string
  name: string
  signals: string[]
  state_label?: string | null
  state_streak?: { days: number; lower_bound: boolean } | null
  top3_turnover_pct?: number | null
  windows: ReviewRotationWindow[]
}

interface ReviewRotationGroup {
  returns: Record<string, { status?: string; coverage: ReviewCoverage }>
  funding: Record<string, { status: string; coverage: ReviewCoverage }>
  rows: ReviewRotationBoard[]
}

type ReviewCheckStatus = 'met' | 'not_met' | 'insufficient'
interface ReviewMorningCheck {
  board_id: string
  name: string
  stage: string
  observation: string
  baseline_link?: string | null
  intraday_link?: string
  intraday?: { observed: number; expected: number; first_slot?: string; last_slot?: string }
  evidence_link?: string | null
  checks: { label: string; status: ReviewCheckStatus; value: number | null; reference: number | null }[]
}

interface ReviewEvent {
  code: string
  name: string
  type: string
  source: string
  source_at: string
  change_pct: number
  intraday: { valid: number; expected: number; first?: string | null; last?: string | null }
  disclosures: { url: string; title: string; timing: string; published_at: string | null }[]
}

export interface ReviewReport {
  trade_date: string
  mode?: 'formal' | 'historical_recalculation'
  generated_at?: string
  known_at?: string
  baseline_as_of?: string
  reason?: string | null
  coverage?: ReviewCoverage | null
  pending?: { section: string; reason: string; coverage: ReviewCoverage }[]
  sections: {
    market?: ReviewSection<ReviewMarketMetrics> & {
      previous?: ReviewMarketMetrics
      indices?: MarketReview['indices']
      legacy?: boolean
    }
    rotation?: ReviewSection<{ groups: Record<string, ReviewRotationGroup> }>
    brief_check?: ReviewSection<{ items: ReviewMorningCheck[]; intraday_reason?: string }>
    events?: ReviewSection<{ items: ReviewEvent[] }>
  }
}

export interface ReviewArchive {
  trade_date: string
  status: 'archived' | 'legacy' | 'not_archived' | 'read_failed' | 'preview' | 'unavailable' | 'waiting'
  reason?: string
  saved?: boolean
  report: ReviewReport | null
}

export function getReviewReport(date: string): Promise<ApiResponse<ReviewArchive>> {
  return get<ReviewArchive>('/api/local/review/report', { date })
}

export function getReviewArchiveDates(): Promise<ApiResponse<{ dates: string[] }>> {
  return get<{ dates: string[] }>('/api/local/review/report/dates')
}

/** 最近盘后复盘记录（spec 55）：规则化 verdict + 建议，按 review_date/入库倒序 */
export function getRecentReviews(limit = 20): Promise<ApiResponse<{ reviews: PlanReviewItem[] }>> {
  return get<{ reviews: PlanReviewItem[] }>('/api/local/review/recent', { limit })
}

/** 某日复盘明细（date 缺省取库内最新复盘日；verdict 为四态筛选） */
export function getReviewList(params: {
  date?: string
  verdict?: string
  limit?: number
} = {}): Promise<ApiResponse<ReviewDay>> {
  return get<ReviewDay>('/api/local/review/list', {
    date: params.date,
    verdict: params.verdict,
    limit: params.limit ?? 200,
  })
}

/** 有复盘的交易日 + 四态计数（日期切换 / 历史趋势） */
export function getReviewDates(limit = 30): Promise<ApiResponse<{ dates: ReviewDateStat[] }>> {
  return get<{ dates: ReviewDateStat[] }>('/api/local/review/dates', { limit })
}

/** 显式生成所选交易日，已有归档时返回与原记录独立的预览。 */
export function runReview(date?: string): Promise<ApiResponse<ReviewArchive>> {
  const qs = date ? `?date=${encodeURIComponent(date)}` : ''
  return post<ReviewArchive>(`/api/local/review/report/run${qs}`, undefined, 120000)
}

// ── 大盘 + 板块复盘（spec 61 Phase 1） ────────────────────────
//
// 注：`runMarketReview` / `runStockReviews` 对应后端"只重算本层"的端点。
// 页面的「立即复盘」走 `runReview()`，按所选日返回首次归档或重算预览。
// 这两个封装留给「单日回补 / 只重算某一层」的场景与测试使用。

/** 某日大盘+板块复盘（`date` 缺省取库内最新复盘日；无数据返回空结构） */
export function getMarketReview(date?: string): Promise<ApiResponse<MarketReview>> {
  return get<MarketReview>('/api/local/review/market', { date })
}

/** 预览大盘与板块复盘；`narrate=true` 时附 LLM 叙述。 */
export function runMarketReview(
  date?: string,
  narrate = false,
): Promise<ApiResponse<MarketReview>> {
  const qs = new URLSearchParams()
  if (date) qs.set('date', date)
  if (narrate) qs.set('narrate', '1')
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return post<MarketReview>(`/api/local/review/market/run${suffix}`, undefined, 180000)
}

/** 有市场复盘的交易日 + 定调 */
export function getMarketReviewDates(
  limit = 30,
): Promise<ApiResponse<{ dates: MarketReviewDateStat[] }>> {
  return get<{ dates: MarketReviewDateStat[] }>('/api/local/review/market/dates', { limit })
}

// ── 个股「日K × 分时」复盘（spec 61 Phase 2） ──────────────────

/** 某日个股复盘（`date` 缺省取库内最新；无数据返回空结构不报错） */
export function getStockReviews(date?: string): Promise<ApiResponse<ReviewStockDay>> {
  return get<ReviewStockDay>('/api/local/review/stocks', { date })
}

/** 预览个股复盘；`narrate=true` 时逐股附 LLM 叙述。 */
export function runStockReviews(
  date?: string,
  narrate = false,
): Promise<ApiResponse<ReviewStockRun>> {
  const qs = new URLSearchParams()
  if (date) qs.set('date', date)
  if (narrate) qs.set('narrate', '1')
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return post<ReviewStockRun>(`/api/local/review/stocks/run${suffix}`, undefined, 180000)
}
