import { get, post, TIMEOUT } from './client'
import type { ApiResponse, CatalystEvent, IntradayMlProbability } from '@/types'
import type { Quote, IntradayData, FiveDayData, KlineData, NewsResponse, LimitUpDownStats, MarketOverview, MarketSentiment, MarketEnv, SectorSentiment, SentimentHistoryItem, FinancialData, ReportResponse, CalendarEvent, IntradayAnalysis } from '@/types'

/** 单只股票实时行情 */
export function getQuote(code: string) {
  return get<Quote>('/api/local/market/quote', { code })
}

/** 批量实时行情 */
export function getQuotes(codes: string[]) {
  return get<Record<string, Quote>>('/api/local/market/quotes', { codes: codes.join(',') })
}

/** K线数据 (支持多周期: 1d/W/M/Q/Y) */
export function getKline(code: string, count: number = 240, period: string = '1d') {
  return get<KlineData>('/api/local/market/kline', { code, count, period })
}

/** 分时数据 */
export function getIntraday(code: string): Promise<ApiResponse<IntradayData | null> & { quality?: MinuteQualityReport }> {
  return get<IntradayData | null>('/api/local/market/intraday', { code })
}

export interface MinuteCoverage {
  expected: number
  valid: number
  coverage: number | null
  latest: string | null
  missing: string[]
}

export interface MinuteQualitySource {
  latest_available_date?: string
  status?: string
  reason_code?: string | null
  opening_price?: number | null
  after_close_points?: Array<{ minute: string; price: number }>
  price: MinuteCoverage
  ohlcv: MinuteCoverage
}

export interface MinuteQualityReport {
  code: string
  trade_date?: string
  status?: string
  quote?: { source?: string; status?: string; as_of?: string | null; reason_code?: string | null }
  sources?: Record<string, MinuteQualitySource>
  merged?: MinuteQualitySource
  suspended_minutes?: number
}

/** 核验原始及补齐后分时的价格和 OHLCV 覆盖。 */
export function getMinuteQuality() {
  return get<{ reports: MinuteQualityReport[]; checked_at?: string }>('/api/local/market/intraday/quality', {}, TIMEOUT.SLOW)
}

/** 5 日分时拼接数据 */
export function get5DayIntraday(code: string) {
  return get<FiveDayData>('/api/local/market/intraday/5day', { code })
}

/** 指定交易日的历史分时（模拟盘成交图回看某日买卖点；date=YYYY-MM-DD） */
export function getIntradayByDate(code: string, date: string) {
  return get<IntradayData>('/api/local/market/intraday', { code, date })
}

/** 训练模型在指定交易日和分钟截止前筛出的拐点 */
export interface IntradayMlSignals {
  code: string
  trade_date: string
  through: string
  in_training_pool?: boolean
  markers: Array<{ time: string; signal: 'buy' | 'sell'; score: number }>
  probability: IntradayMlProbability
}

export function getIntradayMlSignals(code: string, date: string, until: string) {
  return get<IntradayMlSignals>('/api/local/market/intraday-ml/markers', { code, date, until }, TIMEOUT.SLOW)
}

/** 分时走势分析（AI 解读；LLM 调用约 3~10 秒，故放宽超时） */
export function getIntradayAnalysis(code: string) {
  return get<IntradayAnalysis>('/api/local/market/intraday-analysis', { code }, TIMEOUT.SLOW)
}

/** 市场连接状态 */
export function getMarketHealth() {
  return get<{ connected: boolean }>('/api/local/market/health')
}

/** 市场状态查询（是否交易时段/是否收盘/缓存是否过期） */
export function getMarketStatus() {
  return get<{
    is_trading: boolean
    is_closed: boolean
    next_update_at: string
    cache_expired: boolean
    current_time: string
  }>('/api/local/market/status')
}

/** 个股新闻 */
export function getNews(code: string, page: number = 1, page_size: number = 10) {
  return get<NewsResponse>('/api/local/market/news', { code, page, page_size })
}

export interface FeedCoverage {
  source: string
  status: string
  checked_at: string
  covered_from?: string | null
  covered_to?: string | null
  reason?: string | null
}

export interface FastNewsItem {
  news_id: string
  published_at: string
  received_at?: string | null
  source?: string
  fallback_from?: string | null
  fallback_reason?: string | null
  title: string
  summary: string
  url: string
}

/** 读取已收录的关注快讯或市场快讯。 */
export function getFastNews(code?: string) {
  return get<{ items: FastNewsItem[]; coverage?: FeedCoverage[] }>(
    '/api/local/market/news/fast', code ? { code } : { scope: 'market' },
  )
}

export interface DisclosureItem {
  id: string
  title: string
  date: string
  published_at: string | null
  received_at: string
  url: string
  sources: string[]
  fallback_from?: string | null
  fallback_reason?: string | null
}

export function getDisclosures(code: string) {
  return get<{ items: DisclosureItem[]; coverage: FeedCoverage[] }>('/api/local/market/news/disclosures', { code })
}

export interface FundFlowRow {
  stock_code: string
  name: string
  as_of: string | null
  source_updated_at?: string | null
  main_cny: number | null
  small_cny?: number | null
  medium_cny?: number | null
  large_cny?: number | null
  super_large_cny?: number | null
}

export interface FundFlowData {
  source: string
  unit: 'CNY'
  status: string
  checked_at: string
  classification: string | null
  trade_date: string | null
  covered_from: string | null
  covered_to: string | null
  reason?: string | null
  items: FundFlowRow[]
}

export function getMarketFundFlows(code?: string) {
  return get<FundFlowData>('/api/local/market/fund-flows', code ? { code } : {})
}

export interface BasisQuote {
  stock_code: string
  source: string
  as_of: string
  price: number
}

export interface IndexBasisData {
  contract: string
  spot_code: string
  checked_at: string
  status: string
  reason?: string | null
  future: BasisQuote | null
  spot: BasisQuote | null
  basis: number | null
}

export function getIndexBasis(contract: string) {
  return get<IndexBasisData>('/api/local/market/index-basis', { contract })
}

export interface AuctionData {
  trade_date: string
  source: string
  status: string
  checked_at: string
  scope: string[]
  coverage: FeedCoverage[]
  samples: Array<{
    stock_code: string
    samples: number
    valid_timed_samples: number
    open_result_samples: number
    last_source_at: string | null
    last_observed_at: string | null
    observed_fields: string[]
  }>
  items: Array<{
    stock_code: string
    auction_price: number
    last_close: number
    change_pct: number
    source_at: string
    matched_volume: number | null
    unmatched_buy: number | null
    unmatched_sell: number | null
  }>
}

export function getMarketAuction(date?: string) {
  return get<AuctionData>('/api/local/market/auction', { date })
}

export interface AuctionPoint {
  source_at: string
  price: number
}

export interface StockAuctionData {
  code: string
  trade_date: string
  source: string
  status: 'available' | 'waiting' | 'source_unavailable' | 'no_observations' | 'unsupported'
  points: AuctionPoint[]
  opening_match: AuctionPoint | null
  refresh_after_seconds: number | null
}

export function getStockAuction(code: string, date?: string) {
  return get<StockAuctionData>('/api/local/market/auction', { code, date })
}

/** 新闻全文搜索（FULLTEXT ngram / 降级 LIKE，spec 07 §6.1） */
export function searchNews(q: string, code?: string, limit: number = 20) {
  return get<{ keyword: string; total: number; items: NewsResponse['items'] }>(
    '/api/local/market/news/search', { q, code: code || '', limit })
}

/** 触发按需补抓新闻 */
export interface NewsRefreshState {
  status: 'idle' | 'collecting' | 'completed' | 'partial' | 'failed' | 'busy'
  checked_at: string | null
  count: number | null
  analyzing: boolean
}

export function triggerFetchNews(code: string, force = false) {
  return post<NewsRefreshState>('/api/local/market/news/fetch', { code, force })
}

export function getNewsRefreshStatus(code: string) {
  return get<NewsRefreshState>('/api/local/market/news/fetch', { code })
}

/** 涨跌停全景统计（refresh=1 强制重算） */
export function getLimitUpDown(refresh = false) {
  return get<LimitUpDownStats>(
    '/api/local/market/limit-up-down',
    refresh ? { refresh: 1 } : undefined,
    refresh ? 60000 : undefined,
  )
}

/** 涨跌停历史数据（按日期查询） */
export function getLimitUpDownByDate(date: string) {
  return get<LimitUpDownStats>('/api/local/market/limit-up-down', { date })
}

/** 可用日期列表（涨跌停历史回溯） */
export function getLimitUpDownDates() {
  return get<string[]>('/api/local/market/limit-up-down/dates')
}

/** 批量分时数据（异步加载 sparkline）
 *  backfill=true 时后端对 QMT 无缓存的股票逐只补下载后重读（小额表格用；
 *  涨跌停榜 100+ 只不传，避免 QMT 压力）
 */
export function getBatchIntraday(codes: string[], date?: string, backfill = false):
  Promise<ApiResponse<Record<string, number[]>> & {
    trade_dates?: Record<string, string>
    missing_codes?: string[]
  }> {
  const params: Record<string, string> = { codes: codes.join(',') }
  if (date) params.date = date
  if (backfill) params.backfill = '1'
  return get<Record<string, number[]>>('/api/local/market/intraday/batch', params, 60000)
}

/** 下载并获取单只分时数据（异步补 sparkline） */
export function getIntradayDownload(code: string) {
  return get<number[]>('/api/local/market/intraday/download', { code })
}

/** 市场概览（大盘指数 + 涨跌分布） */
export function getMarketOverview(refresh = false) {
  return get<MarketOverview>('/api/local/market/overview', refresh ? { refresh: 1 } : undefined)
}

export interface MarketSearchEntry {
  code: string
  name: string
  kind?: 'index'
}

/** 股票搜索建议，全站入口同时查询常用指数。 */
export function searchStocks(q: string, limit = 10, includeIndices = false) {
  return get<MarketSearchEntry[]>('/api/local/market/search', { q, limit, include_indices: includeIndices ? 1 : undefined })
}

/** 板块列表 */
export function getSectorList() {
  return get<Array<{ name: string; type: string; code: string }>>('/api/local/market/sectors')
}

type SectorResponse<T> = Promise<ApiResponse<T> & { as_of?: string; source?: string }>
type SectorRank = { name: string; type: string; change_pct: number; up_count: number; down_count: number }

/** 板块涨跌幅排名（refresh=1 强制重算） */
export function getSectorRankings(top_n: number = 20, refresh = false): SectorResponse<SectorRank[]> {
  return get<SectorRank[]>(
    '/api/local/market/sectors/rankings',
    refresh ? { top_n, refresh: 1 } : { top_n },
    refresh ? 60000 : undefined,
  )
}

/** 板块行情聚合 */
export function getSectorPerformance(name: string): SectorResponse<any> {
  return get<any>('/api/local/market/sectors/' + encodeURIComponent(name) + '/performance')
}

/** 板块成分股 */
export function getSectorMembers(name: string) {
  return get<Array<{ code: string; name: string }>>('/api/local/market/sectors/' + encodeURIComponent(name) + '/members')
}

/** 市场情绪综合指标（refresh=1 强制重算，全市场扫描需放宽超时） */
export function getMarketSentiment(refresh = false) {
  return get<MarketSentiment>('/api/local/market/sentiment', refresh ? { refresh: 1 } : undefined, refresh ? 60000 : undefined)
}

/** 板块情绪排名（direction: top 最强 / bottom 最弱） */
export function getSectorSentiment(top_n: number = 10, direction: 'top' | 'bottom' = 'top'): SectorResponse<SectorSentiment[]> {
  return get<SectorSentiment[]>('/api/local/market/sentiment/sectors', { top_n, direction })
}

/** 大盘趋势/震荡环境（全市场 ADX 分布，refresh=1 清缓存强制重算 ~20s，放宽超时） */
export function getMarketEnv(refresh = false) {
  return get<MarketEnv>('/api/local/market/env', refresh ? { refresh: 1 } : undefined, refresh ? 120000 : TIMEOUT.SLOW)
}

/** 情绪走势历史（ECharts 曲线） */
export function getSentimentHistory(days: number = 30) {
  return get<SentimentHistoryItem[]>('/api/local/market/sentiment/history', { days })
}

/** 财经日历事件（未来 N 天，按重要性降序） */
export function getCalendarEvents(days_ahead: number = 30, options: { country?: string; importance?: string; category?: string } = {}) {
  const params: Record<string, any> = { days_ahead }
  if (options.country) params.country = options.country
  if (options.importance) params.importance = options.importance
  if (options.category) params.category = options.category
  return get<CalendarEvent[]>('/api/local/market/calendar', params)
}

/** 查询未来已核实的催化剂排期和发布机构原文。 */
export function getCatalystEvents() {
  return get<CatalystEvent[]>('/api/local/market/catalyst', { days_ahead: 180 })
}

/** 个股财务数据 */
export function getFinancialData(code: string, reportType?: string) {
  return get<FinancialData[]>('/api/local/market/financial', { code, report_type: reportType })
}

/** 触发个股财务数据异步采集（不阻塞，后台线程） */
export function postFinancialCollect(code: string) {
  return post<{ code: string; status: string }>('/api/local/market/financial/collect', { code })
}

/** 个股研报（评级 + 一致预期，分页） */
export function getReportConsensus(code: string, page: number = 1, page_size: number = 10) {
  return get<ReportResponse>('/api/local/market/report/consensus', { code, page, page_size })
}

/** 触发个股研报异步采集（不阻塞，后台线程） */
export function postReportCollect(code: string) {
  return post<{ code: string; status: string }>('/api/local/market/report/collect', { code })
}

/** 读取后台已记录的全市场个股异动。 */
export function getMarketAnomalies(date?: string) {
  return get<import('@/types').MarketAnomalies>('/api/local/market/anomalies', { date })
}
