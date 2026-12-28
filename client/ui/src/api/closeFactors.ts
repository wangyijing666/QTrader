import { get } from './client'
import { normalizeStockCode } from '@/utils/stockCode'

const base = '/api/local/market/impact-factors/close'
export type MissingClose = { status: 'pending' | 'missing'; trade_date: string; reason: string }
type CloseHeader = {
  trade_date: string; input_version: string; previous_date: string; previous_version: string | null; previous_issue?: string | null
  industry_version: string; formula_version: string; published_at: string; qfq_version: string; stock_count: number
}
export type DailyFactor = {
  key: string; name: string; unit: string; formula: string; raw: number | null; percentile: number | null
  peer_count: number; window_days: number; window_start: string | null; previous_raw: number | null
  previous_percentile: number | null; delta: number | null; reason: string | null
}
export type StockClose = CloseHeader & {
  status: 'ready'; code: string; name: string | null; industry: string | null; industry_size: number
  bar_count: number; focus: string[]; factors: DailyFactor[]
}
export type WatchChange = {
  code: string; name: string | null; industry: string; key: string; factor_name: string; unit: string
  raw: number; previous_raw: number; percentile: number; previous_percentile: number; delta: number
  peer_count: number; previous_peer_count: number; momentum_declining: boolean; momentum_path: number[] | null
}
export type WatchClose = CloseHeader & {
  status: 'ready'; total: number; compared_count: number; rows: WatchChange[]; earlier_date: string | null
  gaps: { code: string; reason: string }[]
}
export function loadStockClose(code: string, date?: string, version?: string) {
  return get<StockClose | MissingClose>(base + '/stock', { code, date, version })
}
export function loadWatchClose() {
  return get<WatchClose | MissingClose>(base + '/watchlist')
}

export type RiskKey = 'low_natr_14d' | 'average_amount_20d'
type RiskStock = { code: string; name: string | null; industry: string | null; weight_pct: number; market_value: number }
export type HoldingRisk = {
  status: 'ready'; scope: 'current' | 'archive'; trade_date: string; input_version: string | null
  read_at: string; source: string; total_value: number | null; held_count: number; excluded_count: number
  position_status: 'available' | 'empty' | 'no_a_share' | 'market_value_unverified' | 'security_type_unverified'
  cutoff: number; factor_issue: string | null
  risks: { key: RiskKey; covered_count: number; covered_value: number; exposed_value: number | null; exposure_pct: number | null
    contributors: (RiskStock & { percentile: number; raw: number; peer_count: number })[]
    gaps: (RiskStock & { reason: string })[] }[]
}
export type IndustryConfirmation = {
  name: string; dates: string[]; mapped_count: number; return_count: number; momentum_count: number
  joint_count: number; positive_count: number; median_return_pct: number | null; positive_pct: number | null
  members?: { code: string; name: string | null; return_pct: number | null; momentum_63d: number | null
    return_reason: string | null; momentum_reason: string | null }[]
}
export type IndustryClose = {
  status: 'ready'; trade_date: string; industry_version: string; window: number; input_version: string
  boards: Record<string, IndustryConfirmation>
}
export function loadHoldingRisk(date?: string, version?: string) {
  return get<HoldingRisk | MissingClose>('/api/local/account/risk/close-factors', { date, version })
}
export function loadIndustryClose(date: string, industryVersion: string, window: number, board?: string, version?: string) {
  return get<IndustryClose | MissingClose>(base + '/industry', { date, industry_version: industryVersion, window, board_id: board, version })
}
export function factorStockLink(code: string, key: string, day: string, version: string) {
  return { path: '/stock/' + code, query: { factor: key, factor_date: day, factor_version: version }, hash: '#stock-factors' }
}

/** 匹配后端通达信沪深京 A 股范围，跳过指数、基金和债券详情。 */
export function aShareCode(value: string): string {
  const code = normalizeStockCode(value)
  const [digits, market] = code.split('.')
  if (market === 'SH' && /^(60[0135]|68[89])/.test(digits)) return code
  if (market === 'SZ' && (/^00[0-3]/.test(digits) || (digits >= '300000' && digits <= '309799'))) return code
  if (market === 'BJ' && /^(4|8|92)/.test(digits) && !digits.startsWith('899')) return code
  return ''
}

export function closeValue(raw: number | null, unit: string): string {
  if (raw == null) return '—'
  if (unit === 'cny') return raw >= 1e8 ? (raw / 1e8).toFixed(2) + ' 亿元' : (raw / 1e4).toFixed(2) + ' 万元'
  if (unit === 'ratio') return (raw * 100).toFixed(2) + '%'
  return raw.toFixed(2) + (unit === 'times' ? ' 倍' : ' 点')
}
export function percentile(value: number | null): string {
  return value == null ? '—' : value.toFixed(1)
}
export function changePoints(value: number | null): string {
  return value == null ? '—' : (value > 0 ? '+' : '') + value.toFixed(1)
}
