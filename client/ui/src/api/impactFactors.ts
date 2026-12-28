import { get, post, TIMEOUT } from './client'

export type EvidenceState = 'ready' | 'partial' | 'verified_empty' | 'unavailable'
type DataState = { status: EvidenceState; reason?: string | null }

export interface Breadth {
  up_count: number | null
  down_count: number | null
  flat_count: number | null
  valid_count: number
  candidate_count: number
  amount_valid_count: number
  amount_cny: number | null
  zero_trade_count: number
  no_base_count: number
  missing_count: number
}

type Board = {
  board_id: string
  name: string
  return_pct: number | null
  excess_pp: number | null
  valid_count: number | null
  candidate_count: number | null
  amount?: number | null
  evidence_link?: string
}

type Scheduled = {
  event_id: string; title: string; event_date: string; event_time?: string
  source: string; source_url: string; first_seen_at: string; visible_at: string
  actual_value?: string; forecast_value?: string; previous_value?: string
  period?: string; unit?: string; date_timezone?: string
}

type Telegraph = {
  news_id: string; title: string; body: string; url: string; published_at: string
  source: string; first_seen_at: string; post_close: boolean; labels_visible_at: string | null
}

export interface ImpactObservation {
  trade_date: string
  known_at: string
  scope: 'market' | 'industry' | 'concept'
  board_id: string | null
  mode: 'daily' | 'intraday'
  evidence_link: string
  boards: Pick<Board, 'board_id' | 'name'>[]
  board: Board | null
  market: DataState & {
    benchmark?: { name: string; return_pct: number | null; as_of?: string; source?: string } | null
    breadth?: Breadth | null
    source?: string
    as_of?: string
    published_at?: string
    version?: string
  }
  funds?: DataState & {
    net_inflow_cny: number | null
    large_net_inflow_cny: number | null
    super_large_net_inflow_cny: number | null
    version: string | null
    observed_at: string | null
    evidence_link?: string | null
  } | null
  news: DataState & {
    items: Telegraph[]
    scans?: { slot_at: string; status: string; reason?: string | null }[]
    url?: string
  }
  schedule: DataState & {
    window: 'upcoming' | 'historical'; start: string; end_exclusive: string; events: Scheduled[]
  }
}

export type FactorStatus = 'running' | 'ready' | 'partial' | 'no_metrics' | 'failed' | 'no_report'
export type FactorRequest = { start_date: string; end_date: string; out_of_sample_start: string; factor_keys?: string[] }

export interface FactorChoice {
  key: string
  name: string
  category: string
  formula: string
  unit: 'ratio' | 'times' | 'cny' | 'points'
  recommended: boolean
}

type FactorCoverage = { computed: number; prepared: number; missing: number }

interface FactorCorrelation {
  left: string
  right: string
  rank_correlation: number | null
  days: number
  paired: number
}

export interface FactorMetric {
  factor_key: string
  holding_days: number
  segment: 'early' | 'out_of_sample'
  status: FactorStatus
  paired: number
  ic_days: number
  ic_mean: number | null
  icir: number | null
  icir_reference_only: boolean
  spread: number | null
  groups: { group: number; days: number; count: number; return: number | null }[]
  boundary_days: number
}

export interface TopComparisonMetric {
  recipe: string
  segment: 'early' | 'out_of_sample'
  holding_days: number
  eligible_days: number
  matched_days: number
  top_mean: number | null
  pool_mean: number | null
  excess_mean: number | null
  positive_days: number
}

export interface FactorTopComparison {
  recipes: Record<string, { name: string; factors: string[] }>
  limitations: string[]
  summary: TopComparisonMetric[]
}

export interface FactorDay {
  signal_date: string
  segment: 'early' | 'out_of_sample'
  candidate_count: number
  factor_count: number
  exclusions: Record<string, number>
  label_gaps: Record<string, Record<string, number>>
  factor_window: string[]
  factor_adjustment: { qfq_version: string; qfq_base_date: string; adjustment_snapshot_id: string }
  knowledge: { historical_reconstruction: number; point_in_time: number }
  labels: Record<string, { entry_date: string; exit_date: string; status: string }>
  selection_comparison?: {
    candidate_count: number; picks: Record<string, { code: string; score: number }[]>
  }
}

export interface FactorReport {
  run_id: string | null
  status: FactorStatus
  reason?: string
  parameters?: FactorRequest & { formula_version: string; factor_definitions?: FactorChoice[]; talib_version?: string }
  captured_at?: string
  input_version?: string
  coverage?: { signal_days: number; factor_observations: number; candidate_observations: number }
  metrics?: FactorMetric[]
  selection_comparison?: FactorTopComparison
  factor_coverage?: Record<string, FactorCoverage>
  factor_correlations?: FactorCorrelation[]
  daily?: FactorDay[]
  evidence_link?: string
}

export interface FactorDetail {
  run_id: string
  reason?: string
  signal?: FactorDay
  stock?: {
    code: string; reason: string | null; adjusted_closes?: (number | null)[]; reconstruction_at: string
    raw_bars: Record<string, (number | null)[]>
    factors?: Record<string, { raw: number; z_score?: number; group?: number }>
    factor_gaps?: string[]
    labels?: Record<string, { status: string; adjusted_opens?: number[]; value?: number }>
  } | null
}

const marketPath = '/api/local/market/impact-factors'

export type SelectionFactor = Omit<FactorChoice, 'recommended'> & {
  selection_default: boolean; reference_preset: boolean; research: boolean; lookback: number
}

export type SelectionBoard = {
  board_id: string; rank: number; name: string; members: number; score: number; phase: string
  momentum_21d: number; relative_60d: number; amount_ratio_5_60d: number; coverage: number
}

export type SelectionBoards = DataState & {
  trade_date: string; evaluated_at: string; ranked_industries: number; total_industries: number; rows: SelectionBoard[]
}

export type RankedStock = {
  rank: number; code: string; name: string; industry: string; score: number
  raw_factors: Record<string, number>; contributions: Record<string, number>
}

export type SelectionRanking = DataState & {
  trade_date: string; window_start: string; factor_keys: string[]
  candidate_count: number; complete_count: number; candidates_by_industry: Record<string, number>
  exclusions: Record<string, number>; rows: RankedStock[]
}

export type SelectionRequest = {
  trade_date: string; board_ids: string[]; factor_keys: string[]; top_stocks: number; sample_per_industry: number
}

export function loadSelectionCatalog() {
  return get<{ factors: SelectionFactor[] }>(marketPath + '/selection/factors')
}

export function loadSelectionBoards() {
  return get<SelectionBoards>(marketPath + '/selection/boards', {}, TIMEOUT.SLOW)
}

export function loadSelectionRanking(params: SelectionRequest) {
  return get<SelectionRanking>(marketPath + '/selection/ranking', {
    ...params, board_ids: params.board_ids.join(','), factor_keys: params.factor_keys.join(','),
  }, TIMEOUT.SLOW)
}

export function loadImpactMarket(params: Record<string, string>) {
  return get<ImpactObservation>(marketPath, params, TIMEOUT.SLOW)
}

export function loadFactorCatalog() {
  return get<{ factors: FactorChoice[] }>(marketPath + '/research/factors')
}

export function loadFactorReport(runId?: string) {
  return get<FactorReport>(marketPath + '/research', { run_id: runId }, TIMEOUT.SLOW)
}

export function loadFactorDetail(runId: string, day: string, code?: string) {
  return get<FactorDetail>(marketPath + '/research', { run_id: runId, signal_date: day, stock_code: code }, TIMEOUT.SLOW)
}

export function submitFactorResearch(params: FactorRequest) {
  return post<{ triggered: boolean; run_id?: string; status?: FactorStatus }>(
    '/api/local/tasks/factor_research/trigger', params,
  )
}
