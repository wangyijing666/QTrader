import { describe, it, expect } from 'vitest'
import { TradeSimulator, computeFee, DEFAULT_CAPITAL } from '@/utils/trainingSimulator'

const FEE = {
  commissionRate: 0.00028,
  minCommission: 5,
  stampTaxRate: 0.0005,
  transferFeeRate: 0.00001,
}

describe('computeFee', () => {
  it('买入 = 佣金 + 过户费', () => {
    expect(computeFee('buy', 10000, FEE)).toBe(5.1)
  })
  it('卖出额外加印花税', () => {
    expect(computeFee('sell', 10000, FEE)).toBe(10.1)
  })
})

describe('TradeSimulator', () => {
  it('初始收益率 0', () => {
    const sim = new TradeSimulator(DEFAULT_CAPITAL, FEE)
    expect(sim.returnPct(10)).toBe(0)
  })

  it('全仓买入：整手、现金非负', () => {
    const sim = new TradeSimulator(100000, FEE)
    const rec = sim.buy(10, 0)
    expect(rec.qty % 100).toBe(0)
    expect(rec.qty).toBeGreaterThan(9000)
    expect(sim.cash).toBeGreaterThanOrEqual(0)
  })

  it('严格 T+1 阻断当日卖出', () => {
    const sim = new TradeSimulator(100000, FEE, true)
    sim.buy(10, 0)
    expect(() => sim.sell(11, 0)).toThrow(/T\+1/)
  })

  it('分时模式（非 T+1）可当日买卖', () => {
    const sim = new TradeSimulator(100000, FEE, false)
    sim.buy(10, 0)
    const rec = sim.sell(10.5, 0)
    expect(rec.qty).toBeGreaterThan(0)
    expect(rec.profit!).toBeGreaterThan(0)
  })

  it('上涨后收益率为正', () => {
    const sim = new TradeSimulator(100000, FEE)
    sim.buy(10, 0)
    const pct = sim.returnPct(11)
    expect(pct).toBeGreaterThan(9)
    expect(pct).toBeLessThan(10.5)
  })

  it('无持仓卖出抛错', () => {
    const sim = new TradeSimulator(100000, FEE)
    expect(() => sim.sell(10, 0)).toThrow(/无持仓/)
  })
})
