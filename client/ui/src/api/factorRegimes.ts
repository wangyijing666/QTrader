import { get } from './client'

export type KnownRegime = 'up' | 'flat' | 'down'
export type RegimeMetric = {
  regime: KnownRegime; factor_key: string; direction: 'reverse' | 'positive' | 'mixed' | 'unavailable'
  signal_days: number; paired: number; ic_days: number; spread_days: number; ic_mean: number | null; spread: number | null
  groups: { group: number; days: number; assigned: number; count: number; return: number | null }[]
}
type FocusMetric = Pick<RegimeMetric, 'direction' | 'ic_mean' | 'spread' | 'ic_days' | 'spread_days' | 'paired'>
export type DownturnRow = {
  scope: string; down_days: number; common_days: number; reversal: Record<string, FocusMetric>
  amount: Record<'5' | '10', FocusMetric>; turnover_pattern: 'reproduced' | 'not_reproduced' | 'unavailable'
}
export type DownturnComparison = {
  baseline_study: string; selection_id: string; excluded_dates: string[]; added_runs: string[]
  tested_segments: number; matching_segments: number; rows: DownturnRow[]
}
export type RegimeStudy = {
  status: 'ready'; study_id: string; rule_version: string; index_source: string; benchmark: string
  latest_study_id?: string; downturn_comparison?: DownturnComparison
  holding_days: number; segment: string; factors: { key: string; name: string }[]; metrics: RegimeMetric[]
  segments: { run_id: string; input_version: string; split: string; end: string; entry: string; exit: string }[]
  signals: { signal_date: string; base_date: string; close: number | null; base_close: number | null
    available_at: string | null; base_available_at: string | null; return_20d: number | null; run_id: string
    regime: KnownRegime | 'unknown'; knowledge: 'historical_reconstruction' | 'point_in_time' | 'missing'; eligible: boolean }[]
  reversals: { run_id: string; regime: KnownRegime; factor_key: string; first: string; last: string
    ic_days: number; spread_days: number; ic_mean: number; spread: number }[]
}

export function loadFactorRegimes(studyId: string, segment: string, holding: string) {
  return get<RegimeStudy | { status: 'no_report'; study_id: null }>('/api/local/market/impact-factors/research/regimes',
    { study_id: studyId || undefined, segment: segment || undefined, holding_days: holding })
}
