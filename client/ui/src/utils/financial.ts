import type { FinancialData } from '@/types'

/**
 * 财务数据展示纯函数（§6.5）
 * 负责：金额/百分比/普通数值格式化、报告期中文名、营收同比计算、趋势图数据结构。
 * 独立成纯模块便于单元测试，供财务 Tab 三区域（核心指标卡片/趋势图/明细表）复用。
 */

/** 以实际报价决定显示到分或厘，避免四舍五入遮住相邻档位。 */
export function priceDigits(prices: readonly (number | null | undefined)[]): 2 | 3 {
  return prices.some(value => value != null && Number.isFinite(value) && Math.round(value * 1000) % 10 !== 0) ? 3 : 2
}

/** 元 → 亿 金额格式化（保留负数，如经营现金流），null/undefined 返回 '--' */
export function fmtYi(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '--'
  return (v / 1e8).toFixed(2) + '亿'
}

/** 百分比格式化（2 位小数 + %），null 返回 '--' */
export function fmtPct(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '--'
  return v.toFixed(2) + '%'
}

/** 普通数值格式化（默认 2 位小数），null 返回 '--' */
export function fmtPlain(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(v)) return '--'
  return v.toFixed(digits)
}

/** 报告期类型 → 中文名：Q1 一季报 / Q2 中报 / Q3 三季报 / Q4 年报 */
export function reportTypeName(t: string | null | undefined): string {
  const map: Record<string, string> = { Q1: '一季报', Q2: '中报', Q3: '三季报', Q4: '年报' }
  return t ? (map[t] ?? '') : ''
}

/** 报告期展示名，如 "2026 一季报" */
export function reportLabel(item: Pick<FinancialData, 'report_date' | 'report_type'>): string {
  const year = item.report_date ? item.report_date.slice(0, 4) : ''
  const typeName = reportTypeName(item.report_type)
  return typeName ? `${year} ${typeName}` : year
}

/** 同比涨跌幅 %：(cur-prev)/prev*100；prev 为 0/null 或 cur 非法时返回 null */
export function yoyPct(cur: number | null, prev: number | null): number | null {
  if (cur == null || prev == null || prev === 0) return null
  return ((cur - prev) / prev) * 100
}

/** 趋势图数据项（升序） */
export interface TrendItem {
  label: string
  revenue: number | null       // 亿元
  netProfit: number | null     // 亿元
  revenueYoy: number | null    // 营收同比 %
  netProfitYoy: number | null  // 净利润同比 %
}

/**
 * 由财务记录构建趋势数据（升序，供图表/明细展示）
 * 同比 = 与同报告期类型的上一年度对比；无去年同期记录则置 null。
 */
export function buildTrend(items: FinancialData[]): TrendItem[] {
  const asc = [...items].sort((a, b) => (a.report_date < b.report_date ? -1 : 1))
  const result: TrendItem[] = []
  for (const it of asc) {
    const year = Number(it.report_date.slice(0, 4))
    const prev = asc.find(x => x.report_type === it.report_type
      && Number(x.report_date.slice(0, 4)) === year - 1)
    result.push({
      label: reportLabel(it),
      revenue: it.revenue == null ? null : it.revenue / 1e8,
      netProfit: it.net_profit == null ? null : it.net_profit / 1e8,
      revenueYoy: yoyPct(it.revenue, prev ? prev.revenue : null),
      netProfitYoy: yoyPct(it.net_profit, prev ? prev.net_profit : null),
    })
  }
  return result
}
