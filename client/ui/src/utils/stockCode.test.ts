/**
 * 股票代码规范化单测（P1-7）
 *
 * 逐前缀锁定与后端 normalize_stock_code 一致的映射表：
 * 北交所 92/8/4 → .BJ；沪市 60/68/5/9/11 → .SH；深市 00/30/20/12/15/16/17/18/31 → .SZ。
 * 重点回归：000001 必须落 .SZ（修复前被拼成 .SH 导致详情页空白）。
 */
import { describe, it, expect } from 'vitest'
import { normalizeStockCode } from './stockCode'

describe('normalizeStockCode', () => {
  it('深市前缀 → .SZ（含 000001 回归）', () => {
    expect(normalizeStockCode('000001')).toBe('000001.SZ')
    expect(normalizeStockCode('002594')).toBe('002594.SZ')
    expect(normalizeStockCode('300750')).toBe('300750.SZ')
    expect(normalizeStockCode('200011')).toBe('200011.SZ')
    expect(normalizeStockCode('120000')).toBe('120000.SZ')
    expect(normalizeStockCode('150000')).toBe('150000.SZ')
    expect(normalizeStockCode('160000')).toBe('160000.SZ')
    expect(normalizeStockCode('170000')).toBe('170000.SZ')
    expect(normalizeStockCode('180000')).toBe('180000.SZ')
    expect(normalizeStockCode('310000')).toBe('310000.SZ')
  })

  it('沪市前缀 → .SH', () => {
    expect(normalizeStockCode('600519')).toBe('600519.SH')
    expect(normalizeStockCode('601318')).toBe('601318.SH')
    expect(normalizeStockCode('688111')).toBe('688111.SH')
    expect(normalizeStockCode('510300')).toBe('510300.SH')
    expect(normalizeStockCode('900901')).toBe('900901.SH')
    expect(normalizeStockCode('110000')).toBe('110000.SH')
  })

  it('北交所前缀 → .BJ（长前缀优先，92 不被 9 误判为沪市）', () => {
    expect(normalizeStockCode('920001')).toBe('920001.BJ')
    expect(normalizeStockCode('830799')).toBe('830799.BJ')
    expect(normalizeStockCode('430047')).toBe('430047.BJ')
  })

  it('已带后缀 → 原样大写', () => {
    expect(normalizeStockCode('600519.SH')).toBe('600519.SH')
    expect(normalizeStockCode('000001.SZ')).toBe('000001.SZ')
    expect(normalizeStockCode('830799.BJ')).toBe('830799.BJ')
    expect(normalizeStockCode('600519.sh')).toBe('600519.SH')
    expect(normalizeStockCode('000001.sz')).toBe('000001.SZ')
  })

  it('去除首尾空白', () => {
    expect(normalizeStockCode('  600519 ')).toBe('600519.SH')
    expect(normalizeStockCode(' 000001.sz ')).toBe('000001.SZ')
  })

  it('无法识别 → 空串（调用方不应跳转）', () => {
    expect(normalizeStockCode('')).toBe('')
    expect(normalizeStockCode('   ')).toBe('')
    expect(normalizeStockCode('贵州茅台')).toBe('')
    expect(normalizeStockCode('60051')).toBe('')
    expect(normalizeStockCode('6005190')).toBe('')
    expect(normalizeStockCode('12345')).toBe('')
    expect(normalizeStockCode('abcdef')).toBe('')
    expect(normalizeStockCode('600519.SHX')).toBe('')
    expect(normalizeStockCode(null)).toBe('')
    expect(normalizeStockCode(undefined)).toBe('')
  })
})
