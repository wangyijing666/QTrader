import type { MarketQuoteExclusions } from '@/types'

const sources: Record<string, string> = {
  qmt_shared: '国金 QMT', tencent: '腾讯财经', sina: '新浪财经',
  tdx_file: '通达信', mysql: 'MySQL 历史', mixed: '多源分时',
  eastmoney: '东方财富', cls: '财联社', cninfo: '巨潮资讯', sse: '上交所', szse: '深交所', bse: '北交所',
}
const states: Record<string, string> = {
  live: '盘中可用', market_closed: '已休市', stale: '历史或过期',
  verified_close: '已核验收盘价',
  unknown_time: '参考价 · 源时间待核验', unknown_session: '交易时段待核验',
  source_unavailable: '数据源不可用', missing: '缺少行情', available: '可读取',
  partial: '部分覆盖', complete: '覆盖完整', empty: '当轮无新增', suspended: '当日已核验停牌',
  no_observations: '暂无采集记录',
  field_verification_pending: '竞价字段待盘前核验',
}
const reasons: Record<string, string> = {
  qmt_disabled: 'QMT 已停用', quote_source_unavailable: 'QMT 行情不可用',
  quote_unavailable: '主源缺少有效报价', quote_stale: '主源报价过期',
  quote_time_unverified: '主源时间待核验', quote_older_than_displayed: '主源时点较早',
  source_timeout: '取数超时', source_rate_limited: '取数频率受限', source_unavailable: '连接或响应失败',
  source_excluded: '多次复查失败，已停止使用该渠道',
  source_instrument_unsupported: '该来源尚未支持此证券', intraday_trade_date_mismatch: '返回日期与请求日期不符',
  intraday_placeholder: '分钟记录未通过质量校验', calendar_unavailable: '交易日历待核验',
  intraday_missing: '所选交易日暂无分时', intraday_cache_stale: 'QMT 分时缓存尚未更新到所选日期',
  spot_minute_mismatch: '期货与指数缺少同一分钟的有效记录',
  futures_trade_date_mismatch: '期货报价日期与最近交易日不符', contract_quote_unavailable: '该合约暂无可核验报价',
  fund_flow_fields_missing: '上游资金流字段缺失', symbol_unsupported: '该来源尚未支持此证券',
  auction_positions_unavailable: '持仓范围未核实，当前仅展示已取得的竞价样本',
  auction_sample_time_missing: '盘前快照或源时间缺失', watch_scope_partial: '持仓或自选范围部分待核验',
  source_coverage_partial: '上游范围仅部分覆盖', disclosure_pdf_unavailable: '原文读取失败',
}
export function marketSourceName(source?: string | null): string {
  return source && sources[source] ? sources[source] : '行情数据'
}
export function marketStateName(status?: string | null): string {
  return status && states[status] ? states[status] : '待核验'
}
export function marketReadReason(reason?: string | null): string {
  return reason ? reasons[reason] || '数据暂不可用' : ''
}
export function marketTime(value: string): string {
  return value.slice(0, 19).replace('T', ' ')
}

/** 展示全市场统计中实际排除的标的和主要原因。 */
export function marketExclusions(scope: MarketQuoteExclusions | null | undefined): string {
  const count = scope?.excluded_count
  if (!count || count < 0) return ''
  const labels: Record<string, string> = {
    no_trade: '无成交', invalid_turnover: '量额异常', unmatched_auction: '竞价待撮合',
    invalid_price: '价格无效', missing_quote: '无报价', unverified_time: '时点未核实', different_date: '日期不同',
  }
  const reasons = Object.entries(scope.excluded_reasons ?? {})
    .filter(([, amount]) => amount > 0)
    .sort(([, a], [, b]) => b - a)
    .map(([code, amount]) => `${labels[code] || '其他原因'} ${amount}`)
  return `未纳入 ${count} 只${reasons.length ? '（' + reasons.join('、') + '）' : ''}`
}
