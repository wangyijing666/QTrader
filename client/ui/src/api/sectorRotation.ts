import { get } from './client'
import { isAxiosError } from 'axios'

const endpoint = '/api/local/market/sector-rotation'

export const rotationWindows = [1, 3, 5, 10, 20] as const
export type RotationWindow = (typeof rotationWindows)[number]
export type RotationGroup = 'industry' | 'concept'
export type RotationDirection = 'up' | 'down'
export type RotationMetric = 'return' | 'fund_flow'
export type RotationSignal = 'strengthening' | 'continuing' | 'cooling' | 'divergence'

export interface SectorRankPoint {
  trade_date: string
  rank: number | null
  excess_pp: number | null
  ranked_count: number
  comparable: boolean
  reason_code: string | null
}

export interface SectorMomentum {
  rank_threshold: number
  consecutive_days: number
  streak_is_lower_bound: boolean
  appearances: number
  observed_sessions: number
  lookback_sessions: number
  rank_change: number | null
  since: string | null
}

export interface SectorMomentumPoint {
  trade_date: string
  rank: number | null
  status: 'ranked' | 'outside' | 'unavailable'
}

interface VerifiedStreak {
  days: number | null
  since: string | null
  lower_bound: boolean
}

export interface SectorRotationChange {
  board_id: string
  name: string
  signals: RotationSignal[]
  state_label?: string | null
  previous_state: { state?: string | null; label?: string | null; trade_date?: string | null }
  state_streak: VerifiedStreak
  outperformance: VerifiedStreak
  return_pct: number | null
  excess_pp: number | null
  net_inflow_cny: number | null
  momentum: SectorMomentum
  fund_flow: { positive_days: number; observed_days: number; lookback_days: number; daily: Array<{ trade_date: string; net_inflow_cny: number | null }> }
  participation: {
    breadth_pct: number | null
    up_count: number | null
    down_count: number | null
    flat_count: number | null
    valid_count: number | null
    candidate_count: number | null
    median_return_pct: number | null
    top3_turnover_pct: number | null
    top_contributors: Array<{ code: string; return_pct: number; contribution_pp: number }>
    reason: string | null
  }
  evidence_link: string
}

export interface SectorRotationChanges {
  status: SectorRotationData['status']
  trade_date: string | null
  group: RotationGroup
  window: RotationWindow
  reason?: string | null
  version: string | null
  fund_version: string | null
  fund_source?: string | null
  fund_scope?: string | null
  retrospective?: boolean
  counts: Record<RotationSignal, number>
  coverage?: { board_count: number; states_observed: number; price_flow_pairs: number }
  rows: SectorRotationChange[]
}

interface SectorMemberEvidence {
  code: string
  return_pct?: number | null
  contribution_pp?: number | null
  change_pct?: number | null
  amount: number | null
  reason_code?: string | null
  proof_read_at?: string | null
  as_of?: string | null
}

export interface SectorRotationRow {
  board_id: string
  rank_change?: number | null
  as_of?: string | null
  comparison_board_id?: string | null
  name: string
  rank: number | null
  net_inflow_cny?: number | null
  fund_flow_days?: { trade_date: string; net_inflow_cny: number | null }[]
  return_pct: number | null
  excess_pp: number | null
  breadth_pct: number | null
  breadth_reason?: string | null
  breadth_reason_code?: string | null
  amount: number | null
  amount_vs_avg5_pct?: number | null
  amount_share_pct: number | null
  amount_share_change_pp: number | null
  concentration_pct: number | null
  valid_count: number | null
  candidate_count: number | null
  valid_bar_count?: number
  candidate_bar_count?: number
  state: string
  state_label: string
  reason?: string | null
  reason_code?: string | null
  rank_history?: SectorRankPoint[]
  momentum?: SectorMomentum
  momentum_history?: SectorMomentumPoint[]
  amount_valid_count?: number
  amount_candidate_count?: number
  amount_reason_code?: string | null
  evidence?: {
    source?: string
    board_code?: string
    windows?: Partial<Record<RotationWindow, { dates: string[]; members: SectorMemberEvidence[]; index_closes?: Record<string, string>; missing_dates?: string[] }>>
    turnover?: { leaders?: { code: string; amount: number | null }[] }
  }
  evidence_link?: string
}

export interface SectorRotationData {
  status: 'ready' | 'partial' | 'unavailable'
  reason?: string | null
  reason_code?: string | null
  trade_date?: string | null
  mode: string
  slot?: string | null
  previous_valid_slot?: string | null
  slots?: { slot: string; status: 'ready' | 'partial' | 'unavailable' | 'missing' }[]
  trajectory?: { slot: string; rank: number | null; return_pct: number; excess_pp: number | null; as_of: string | null }[]
  metric?: RotationMetric
  group: RotationGroup
  window: RotationWindow | null
  as_of?: string | null
  published_at?: string | null
  benchmark?: { name?: string; return_pct?: number | null } | null
  version?: string | number | null
  comparison_version?: string | number | null
  comparison_coverage?: SectorRotationData['coverage']
  coverage?: {
    market_ready?: boolean
    ranked_count?: number
    board_count?: number
    observed_board_count?: number
    mapped_count?: number
    market_count?: number
    market_valid?: number
    classification_mode?: string
    mapping_date?: string | null
    source?: string | null
    scope?: string | null
    member_snapshot_count?: number | null
    missing_dates?: string[]
    unranked_reasons?: { reason: string; count: number }[]
  } | null
  rows?: SectorRotationRow[]
}

export interface SectorRotationDay {
  date: string
  observed_slots?: number
  complete_slots?: number
  captured_slots?: number
  expected_slots?: number
  status: 'ready' | 'partial' | 'missing' | 'pending' | 'blocked' | 'non_trading'
  reason?: string | null
  reason_code?: string | null
  can_backfill: boolean
  version?: string | number | null
  windows?: SectorRotationWindowStatus[]
}

export interface SectorRotationWindowStatus {
  window: RotationWindow
  status: SectorRotationData['status']
  ranked_count: number | null
  board_count: number | null
  reason: string | null
  diagnostics?: SectorRotationWindowDiagnostics
}

export interface SectorRotationWindowDiagnostics {
  retryable: boolean
  missing_dates?: string[]
  missing_benchmark_dates?: string[]
  missing_daily_dates?: string[]
  missing_market_dates?: string[]
  missing_proof_count?: number
  insufficient_sample_count?: number
  low_coverage_count?: number
  confirmed_suspension_count?: number
  confirmed_delisted_count?: number
  rebuilt_price_count?: number
  backup_daily_count?: number
  missing_concept_dates?: Record<string, string[]>
  concept_names?: Record<string, string>
  source_history_start?: Record<string, string>
}

export interface SectorRotationCalendar {
  month: string
  today: string
  group: RotationGroup
  metric?: RotationMetric | 'intraday'
  days: SectorRotationDay[]
}

export interface SectorRotationColumn {
  date: string
  status: SectorRotationData['status']
  reason?: string | null
  version?: string | number | null
  comparison_version?: string | number | null
  rows: Array<Pick<SectorRotationRow, 'board_id' | 'name' | 'return_pct' | 'excess_pp' | 'breadth_pct' | 'state_label' | 'net_inflow_cny'> & {
    rank: number
    rise_streak: number | null
    rise_streak_is_lower_bound: boolean
    fall_streak?: number | null
    fall_streak_is_lower_bound?: boolean
  }>
}

export function getSectorRotation(query: { mode?: 'intraday'; slot?: string; date?: string; window?: RotationWindow; board_id?: string; version?: string; comparison_version?: string; group?: RotationGroup; metric?: RotationMetric; direction?: RotationDirection }) {
  return get<SectorRotationData>(endpoint, query.mode === 'intraday' ? query : { ...query, with_comparison: 1 })
}

export function getSectorRotationMatrix(query: { date?: string; window: RotationWindow; version?: string; comparison_version?: string; group?: RotationGroup; direction?: RotationDirection; metric?: RotationMetric }) {
  return get<{ columns: SectorRotationColumn[]; direction?: RotationDirection; metric?: RotationMetric }>(`${endpoint}/matrix`, { ...query, with_comparison: 1 })
}

export function getSectorRotationDates(month?: string, group?: RotationGroup, metric?: RotationMetric | 'intraday') {
  return get<SectorRotationCalendar>(`${endpoint}/dates`, { month, group, metric })
}

export function getSectorRotationChanges(query: { date: string; window: RotationWindow; group: RotationGroup;
  version?: string; fund_version?: string; board_id?: string }) {
  return get<SectorRotationChanges>(`${endpoint}/changes`, query)
}

export function sectorRotationError(error: unknown, message: string): string {
  if (isAxiosError<{ msg?: string }>(error)) return error.response?.data?.msg || error.message
  return error instanceof Error ? error.message : message
}
