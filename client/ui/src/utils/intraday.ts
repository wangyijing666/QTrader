/**
 * 分时 / 5 日分时共用计算工具
 * - buildFullTimes: 240 分钟完整时间轴（09:31~11:30, 13:01~15:00）
 * - calcMACD: 分钟级 MACD（前一交易日数据做 EMA 种子）→ 实现在 utils/indicators
 * - calcNineDisplay: 简化版九转显示（同花顺口径 Setup 7/8/9）
 * - calcNineFull: 完整版九转显示（Setup 7/8/9 + Countdown 13）
 */
import { calcMACDWithSeed } from './indicators'

// ── MACD 计算（分钟级，参数 12/26/9，用前一交易日数据做 EMA 种子）──
// 实现已统一至 utils/indicators.calcMACDWithSeed（P2-5），此处按原名再导出以兼容既有调用
export { calcMACDWithSeed as calcMACD }

export function pad2(n: number): string {
  return n < 10 ? '0' + n : '' + n
}

/** 构建完整 240 分钟时间轴 */
export function buildFullTimes(): string[] {
  const morning: string[] = []
  for (let m = 1; m <= 120; m++) {
    const totalMin = 9 * 60 + 30 + m
    morning.push(pad2(Math.floor(totalMin / 60)) + ':' + pad2(totalMin % 60))
  }
  const afternoon: string[] = []
  for (let m = 1; m <= 120; m++) {
    const totalMin = 13 * 60 + m
    afternoon.push(pad2(Math.floor(totalMin / 60)) + ':' + pad2(totalMin % 60))
  }
  return morning.concat(afternoon)
}

// 简化版九转显示（同花顺口径）：连续收盘 vs 前 N 根收盘计数（中断归零）；
// 只显示"段长 >= 9 的完整九转"或"段长 7~8 且当前仍在延续"；段内只标 7/8/9
// （避免 1-6 密集），9 高亮；段长 < 7 或已中断的短段不显示数字
export function calcNineDisplay(prices: number[], comparePeriod = 4) {
  const n = prices.length
  const upSetup: number[] = Array(n).fill(0)
  const downSetup: number[] = Array(n).fill(0)
  for (let i = comparePeriod; i < n; i++) {
    if (prices[i] > prices[i - comparePeriod]) upSetup[i] = (upSetup[i - 1] || 0) + 1
    if (prices[i] < prices[i - comparePeriod]) downSetup[i] = (downSetup[i - 1] || 0) + 1
  }
  const dispUp: number[] = Array(n).fill(0)
  const dispDown: number[] = Array(n).fill(0)
  function mark(seq: number[], out: number[]) {
    let i = 0
    while (i < n) {
      if (seq[i] > 0) {
        let end = i
        while (end + 1 < n && seq[end + 1] === seq[end] + 1) end++
        const k = seq[end]
        const extendingNow = end === n - 1   // 段延伸到当前末尾（盘中仍在延续）
        if (k >= 9 || (k >= 7 && extendingNow)) {
          const start = end - k + 1
          const showTo = Math.min(end, start + 8)   // 只标到段内第 9 根
          for (let j = start; j <= showTo; j++) {
            const num = j - start + 1
            if (num >= 7) out[j] = num   // 只显示 7/8/9
          }
        }
        i = end + 1
      } else i++
    }
  }
  mark(upSetup, dispUp)
  mark(downSetup, dispDown)
  return { dispUp, dispDown }
}

// 完整版九转（原版 9 + Countdown 13）：Setup 段显示 7/8/9 + Countdown 首次到达 13 显示"13"
// 分时数据无 OHLC，用 open/close 极值估计 high/low（卖倒计时 close>=high[i-2] / 买倒计时 close<=low[i-2]）
export function calcNineFull(prices: number[], opens: number[], comparePeriod = 4) {
  const n = prices.length
  const high: number[] = prices.map((p, i) => Math.max(p, opens[i]))
  const low: number[] = prices.map((p, i) => Math.min(p, opens[i]))
  const upSetup: number[] = Array(n).fill(0)
  const downSetup: number[] = Array(n).fill(0)
  for (let i = comparePeriod; i < n; i++) {
    if (prices[i] > prices[i - comparePeriod]) upSetup[i] = (upSetup[i - 1] || 0) + 1
    if (prices[i] < prices[i - comparePeriod]) downSetup[i] = (downSetup[i - 1] || 0) + 1
  }
  // Setup 7/8/9（与简化版一致）
  const dispUp: number[] = Array(n).fill(0)
  const dispDown: number[] = Array(n).fill(0)
  function mark(seq: number[], out: number[]) {
    let i = 0
    while (i < n) {
      if (seq[i] > 0) {
        let end = i
        while (end + 1 < n && seq[end + 1] === seq[end] + 1) end++
        const k = seq[end]
        const extendingNow = end === n - 1
        if (k >= 9 || (k >= 7 && extendingNow)) {
          const start = end - k + 1
          const showTo = Math.min(end, start + 8)
          for (let j = start; j <= showTo; j++) {
            const num = j - start + 1
            if (num >= 7) out[j] = num
          }
        }
        i = end + 1
      } else i++
    }
  }
  mark(upSetup, dispUp)
  mark(downSetup, dispDown)
  // Countdown：Setup 完成当根激活，之后非连续累计，仅"首次到达 13"当根显示 13
  const cdUp: number[] = Array(n).fill(0)    // 上涨 Setup 后卖倒计时
  const cdDown: number[] = Array(n).fill(0)  // 下跌 Setup 后买倒计时
  let sellActive = false, sellCnt = 0, sellPrev = 0
  let buyActive = false, buyCnt = 0, buyPrev = 0
  for (let i = comparePeriod; i < n; i++) {
    if (upSetup[i] === 9) { sellActive = true; sellCnt = 0 }
    else if (sellActive && i >= 2 && prices[i] >= high[i - 2]) {
      sellPrev = sellCnt
      sellCnt = Math.min(sellCnt + 1, 13)
      if (sellCnt === 13 && sellPrev < 13) cdUp[i] = 13
    }
    if (downSetup[i] === 9) { buyActive = true; buyCnt = 0 }
    else if (buyActive && i >= 2 && prices[i] <= low[i - 2]) {
      buyPrev = buyCnt
      buyCnt = Math.min(buyCnt + 1, 13)
      if (buyCnt === 13 && buyPrev < 13) cdDown[i] = 13
    }
  }
  return { dispUp, dispDown, cdUp, cdDown }
}
