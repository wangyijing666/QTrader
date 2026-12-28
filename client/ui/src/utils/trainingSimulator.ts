// AI 训练营 —— 前端买卖模拟器（与后端 client/services/training_service.py 逻辑等价）
// 全仓买卖、A股手续费、T+1 可切换，实时计算收益率。

export interface FeeRates {
  commissionRate: number
  minCommission: number
  stampTaxRate: number
  transferFeeRate: number
}

export interface Trade {
  side: 'buy' | 'sell'
  price: number
  qty: number
  amount: number
  fee: number
  day: number
  profit?: number
  cash: number
  holdQty: number
  avgCost: number
}

export const DEFAULT_CAPITAL = 100000

export function defaultFeeRates(): FeeRates {
  return {
    commissionRate: 0.00028,
    minCommission: 5,
    stampTaxRate: 0.0005,
    transferFeeRate: 0.00001,
  }
}

export function computeFee(side: 'buy' | 'sell', amount: number, rates: FeeRates): number {
  let fee = Math.max(amount * rates.commissionRate, rates.minCommission) + amount * rates.transferFeeRate
  if (side === 'sell') fee += amount * rates.stampTaxRate
  return Math.round(fee * 100) / 100
}

const round2 = (n: number): number => Math.round(n * 100) / 100

export class TradeSimulator {
  readonly capital: number
  cash: number
  feeRates: FeeRates
  strictT1: boolean
  qty = 0
  avgCost = 0
  holdDay = -1
  trades: Trade[] = []

  constructor(capital: number = DEFAULT_CAPITAL, feeRates?: FeeRates, strictT1 = true) {
    this.capital = capital
    this.cash = capital
    this.feeRates = feeRates ?? defaultFeeRates()
    this.strictT1 = strictT1
  }

  /** 全仓买入：用全部可用现金按 100 股整手买入（可加仓）。 */
  buy(price: number, day = 0): Trade {
    if (price <= 0) throw new Error('成交价非法')
    let lot = Math.floor(this.cash / (price * 100)) * 100
    while (lot > 0) {
      const amount = round2(price * lot)
      const fee = computeFee('buy', amount, this.feeRates)
      if (this.cash - amount - fee >= 0) break
      lot -= 100
    }
    if (lot <= 0) throw new Error('现金不足买入一手（100 股）')
    const amount = round2(price * lot)
    const fee = computeFee('buy', amount, this.feeRates)
    const totalQty = this.qty + lot
    const totalCost = this.qty * this.avgCost + amount + fee
    this.cash = round2(this.cash - amount - fee)
    this.qty = totalQty
    this.avgCost = totalCost / totalQty
    this.holdDay = day
    const t: Trade = { side: 'buy', price, qty: lot, amount, fee, day, cash: this.cash, holdQty: this.qty, avgCost: this.avgCost }
    this.trades.push(t)
    return t
  }

  /** 全仓卖出：清空全部持仓。 */
  sell(price: number, day = 0): Trade {
    if (this.qty <= 0) throw new Error('当前无持仓，无法卖出')
    if (this.strictT1 && day <= this.holdDay) throw new Error('T+1：当日买入的股票次日才能卖出')
    const sold = this.qty
    const amount = round2(price * sold)
    const fee = computeFee('sell', amount, this.feeRates)
    const profit = round2(amount - fee - sold * this.avgCost)
    this.cash = round2(this.cash + amount - fee)
    this.qty = 0
    this.avgCost = 0
    const t: Trade = { side: 'sell', price, qty: sold, amount, fee, day, profit, cash: this.cash, holdQty: 0, avgCost: 0 }
    this.trades.push(t)
    return t
  }

  positionValue(price: number): number {
    return round2(this.qty * price)
  }

  totalAssets(price: number): number {
    return round2(this.cash + this.positionValue(price))
  }

  /** 累计收益率（%） */
  returnPct(price: number): number {
    if (this.capital <= 0) return 0
    return round2(((this.totalAssets(price) - this.capital) / this.capital) * 100)
  }
}
