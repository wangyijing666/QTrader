import { describe, it, expect } from 'vitest'
import {
  priceDigits, fmtYi, fmtPct, fmtPlain, reportTypeName, reportLabel, yoyPct, buildTrend,
} from '@/utils/financial'
import type { FinancialData } from '@/types'

/** 构造最小财务记录（未用字段置空） */
function item(report_date: string, report_type: string, revenue: number | null): FinancialData {
  return {
    stock_code: '600519.SH', report_date, report_type,
    revenue, net_profit: null, roe: null, roa: null,
    gross_margin: null, net_margin: null, debt_ratio: null, current_ratio: null,
    operating_cashflow: null, total_assets: null, total_equity: null,
    eps: null, bps: null, ocfps: null,
  }
}

describe('实际报价的显示精度', () => {
  it('保留第三位有效小数，不把浮点尾差误判为厘', () => {
    expect(priceDigits([2.41, null, 2.418])).toBe(3)
    expect(priceDigits([1.95, 1.2 - 1.1, undefined, 0])).toBe(2)
    expect(priceDigits([null, Number.NaN])).toBe(2)
  })
})

describe('fmtYi', () => {
  it('正数元 → 亿', () => {
    expect(fmtYi(34987654321)).toBe('349.88亿')
  })
  it('负数（经营现金流）保留负号', () => {
    expect(fmtYi(-1979000000)).toBe('-19.79亿')
  })
  it('null → --', () => {
    expect(fmtYi(null)).toBe('--')
  })
})

describe('fmtPct', () => {
  it('保留 2 位小数加百分号', () => {
    expect(fmtPct(1.7188)).toBe('1.72%')
  })
  it('null → --', () => {
    expect(fmtPct(null)).toBe('--')
  })
})

describe('fmtPlain', () => {
  it('流动比率保留 2 位', () => {
    expect(fmtPlain(1.6599)).toBe('1.66')
  })
  it('自定义小数位（EPS 4 位）', () => {
    expect(fmtPlain(0.27, 4)).toBe('0.2700')
  })
  it('null → --', () => {
    expect(fmtPlain(null)).toBe('--')
  })
})

describe('reportTypeName', () => {
  it('映射四类报告期', () => {
    expect(reportTypeName('Q1')).toBe('一季报')
    expect(reportTypeName('Q2')).toBe('中报')
    expect(reportTypeName('Q3')).toBe('三季报')
    expect(reportTypeName('Q4')).toBe('年报')
  })
  it('未知类型 → 空串', () => {
    expect(reportTypeName('')).toBe('')
    expect(reportTypeName(null)).toBe('')
  })
})

describe('reportLabel', () => {
  it('年份 + 中文类型名', () => {
    expect(reportLabel({ report_date: '2026-03-31', report_type: 'Q1' })).toBe('2026 一季报')
  })
})

describe('yoyPct', () => {
  it('正常同比', () => {
    expect(yoyPct(100, 98.9)).toBeCloseTo(1.11, 2)
  })
  it('去年同期为 0 → null', () => {
    expect(yoyPct(100, 0)).toBeNull()
  })
  it('cur 为 null → null', () => {
    expect(yoyPct(null, 100)).toBeNull()
  })
  it('prev 为 null → null', () => {
    expect(yoyPct(100, null)).toBeNull()
  })
})

describe('buildTrend', () => {
  it('倒序输入 → 升序输出', () => {
    const trend = buildTrend([
      item('2026-03-31', 'Q1', 350e8),
      item('2025-12-31', 'Q4', 1200e8),
    ])
    expect(trend[0].label).toBe('2025 年报')
    expect(trend[1].label).toBe('2026 一季报')
  })
  it('营收同比 = 与去年同期同口径对比', () => {
    const trend = buildTrend([
      item('2026-03-31', 'Q1', 350e8),
      item('2025-03-31', 'Q1', 330e8),
      item('2025-12-31', 'Q4', 1200e8),
    ])
    const q1_26 = trend.find(t => t.label === '2026 一季报')!
    expect(q1_26.revenueYoy).toBeCloseTo(6.06, 2)
    expect(q1_26.revenue).toBe(350)
  })
  it('净利润同比同期计算', () => {
    const trend = buildTrend([
      { ...item('2026-03-31', 'Q1', 350e8), net_profit: 13.1e8 },
      { ...item('2025-03-31', 'Q1', 330e8), net_profit: 15e8 },
    ])
    expect(trend.find(t => t.label === '2026 一季报')!.netProfitYoy).toBeCloseTo(-12.67, 2)
  })
  it('无去年同期 → 同比 null，金额转亿', () => {
    const trend = buildTrend([item('2023-03-31', 'Q1', 250e8)])
    expect(trend[0].revenueYoy).toBeNull()
    expect(trend[0].revenue).toBe(250)
  })
  it('空输入 → 空数组', () => {
    expect(buildTrend([])).toEqual([])
  })
})
