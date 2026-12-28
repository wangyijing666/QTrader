import { describe, it, expect } from 'vitest'
import { buildFullTimes, calcMACD, calcNineDisplay, calcNineFull } from './intraday'

describe('buildFullTimes', () => {
  it('生成 240 分钟完整时间轴，首尾正确', () => {
    const t = buildFullTimes()
    expect(t).toHaveLength(240)
    expect(t[0]).toBe('09:31')
    expect(t[119]).toBe('11:30')
    expect(t[120]).toBe('13:01')
    expect(t[239]).toBe('15:00')
  })
})

describe('calcNineDisplay', () => {
  it('连续 13 根上涨 > 前 4 根收盘，只标 7/8/9（封顶到 9）', () => {
    const prices = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
    const { dispUp, dispDown } = calcNineDisplay(prices, 4)
    // 段长 9（i=4..12），start=4，段内只显示 7/8/9 → 索引 10/11/12
    expect(dispUp[10]).toBe(7)
    expect(dispUp[11]).toBe(8)
    expect(dispUp[12]).toBe(9)
    // 1-6 不显示
    for (let i = 0; i < 10; i++) expect(dispUp[i]).toBe(0)
    expect(dispDown.every(v => v === 0)).toBe(true)
  })

  it('段长不足 7 的短段不显示数字', () => {
    const prices = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]  // 只连续 6 根
    const { dispUp } = calcNineDisplay(prices, 4)
    expect(dispUp.every(v => v === 0)).toBe(true)
  })
})

describe('calcNineFull', () => {
  it('包含 Countdown 13，仅在首次到达 13 当根标记', () => {
    const n = 40
    const prices: number[] = []
    for (let i = 0; i < n; i++) prices.push(100 + i)  // 单边上涨
    const opens = prices.map(p => p - 1)
    const { dispUp, cdUp } = calcNineFull(prices, opens, 4)
    // Setup 9 完成于 i=12（100..112 段），随后上涨倒计时非连续累计
    expect(dispUp.some(v => v > 0)).toBe(true)
    // 单边上涨，close >= high[i-2]（=open 极值上沿）持续成立 → 13 应出现
    const cd13Idx = cdUp.findIndex(v => v === 13)
    expect(cd13Idx).toBeGreaterThan(0)
  })
})

describe('calcMACD', () => {
  it('返回 DIF/DEA/HIST，长度与输入一致', () => {
    const prices = Array.from({ length: 60 }, (_, i) => 100 + Math.sin(i / 5) * 2)
    const r = calcMACD(prices, undefined, 12, 26, 9)
    expect(r).not.toBeNull()
    expect(r!.dif).toHaveLength(60)
    expect(r!.dea).toHaveLength(60)
    expect(r!.hist).toHaveLength(60)
  })

  it('数据不足时返回 null', () => {
    const r = calcMACD([1, 2, 3], undefined, 12, 26, 9)
    expect(r).toBeNull()
  })
})
