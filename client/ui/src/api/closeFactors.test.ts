import { describe, expect, it } from 'vitest'
import { aShareCode } from './closeFactors'

describe('影响因子个股入口', () => {
  it.each([
    ['302132', '302132.SZ'],
    ['309799.sz', '309799.SZ'],
    ['920001', '920001.BJ'],
    ['600519.sh', '600519.SH'],
    ['000001.SZ', '000001.SZ'],
  ])('识别后端 A 股池 %s', (raw, code) => {
    expect(aShareCode(raw)).toBe(code)
  })

  it.each([
    '309800.SZ', '309999', '899050.BJ', '899050', '000001.SH', '159915.SZ', '510300.SH', '113056.SH', '302132.SH',
  ])('不为不在股票池中的标的显示链接 %s', code => {
    expect(aShareCode(code)).toBe('')
  })
})
