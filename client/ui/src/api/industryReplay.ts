import { get, post } from './client'

const path = '/api/local/market/impact-factors/research/industry-replay'

export type IndustryRecipeKey = 'ten' | 'two'
export type IndustrySegment = {
  label: string; start: string; last: string; entry: string; exit: string; signals: string[]
}
export type IndustryRecipe = {
  key: IndustryRecipeKey; name: string
  factors: { key: string; name: string; formula: string; unit: string }[]
}
export type IndustryReplayReport = {
  status: 'ready'; run_id: string; input_version: string; formula_version: string; archived_at: string
  cutoff: string; price_start: string; price_end: string
  segments: IndustrySegment[]; recipes: IndustryRecipe[]; holding_days: number[]
  summary: { segment: string; holding: number; valid: number; planned: number; ten_pp?: number; two_pp?: number }[]
}
type IndustryPick = { rank: number; code: string; industry: string; score: number; return: number | null }
type IndustryPortfolio = { key: IndustryRecipeKey; mean: number | null; excess: number | null; picks: IndustryPick[] }
export type IndustryStock = {
  code: string
  membership: { name: string; code: string; effective_at: string; updated_at: string }
  security: { source: string; listed_on: string | null; first_bar: string; status: 'normal' }
  positions: { key: IndustryRecipeKey; rank: number; score: number; raw: Record<string, number> }[]
  prices: { date: string; close_raw: number; close_adjusted: number; volume: number; amount: number | null }[]
  label: {
    dates: [string, string]; basis_date: string; status: string; return: number | null
    raw_opens: [number | null, number | null]; adjusted_opens: [number, number] | null
  }
}
export type IndustryReplayDay = {
  run_id: string; signal_date: string; holding_days: number; dates: [string, string]
  industries: { name: string; rank: number; score: number }[]
  candidates: number; status_unknown: string[]; complete_counts: Record<IndustryRecipeKey, number>
  valid: boolean; common_pool: number; labeled: number; benchmark: number | null
  portfolios: IndustryPortfolio[]; stock?: IndustryStock
}
export type IndustryReplayStatus = {
  status: 'not_started' | 'running' | 'busy' | 'completed' | 'cancelled' | 'failed'
  phase?: string | null; progress?: { processed: number; total: number } | null
  matched_days?: number | null; matched_files?: number | null; finished_at?: string | null; reason?: string | null
}

export function loadIndustryReplay(runId?: string) {
  return get<IndustryReplayReport | { status: 'no_report'; run_id: null }>(path, { run_id: runId })
}

export function loadIndustryReplayDay(runId: string, signal: string, holding: string, code?: string) {
  return get<IndustryReplayDay>(path, { run_id: runId, signal_date: signal, holding_days: holding, stock_code: code })
}

export function loadIndustryReplayStatus(runId: string) {
  return get<IndustryReplayStatus>(path + '/status', { run_id: runId })
}

export function submitIndustryReplay(runId: string) {
  return post<{ triggered: boolean; reused?: boolean; reason?: string }>(
    '/api/local/tasks/industry_factor_replay/trigger', { run_id: runId },
  )
}
