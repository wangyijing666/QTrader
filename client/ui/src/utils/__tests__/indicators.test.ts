/**
 * utils/indicators 等价性测试（P2-5 抽取共享指标库）
 *
 * 目的：证明「抽取共享库」是**纯重构**——共享函数对固定输入序列的输出，
 * 与重构前 KlineChart.vue 内联实现的输出**逐点一致**。
 *
 * 做法（先录后改）：
 *   1. 下方 `legacy*` 函数是**重构前从源码原样拷贝**的旧实现（KlineChart /
 *      BacktestChart / utils/intraday.ts / IntradayReplay / DailyReplay /
 *      PlansKlineChart 各版本），用于全数组逐点比对；
 *   2. `RECORDED` 是重构前用这些旧实现跑出来的**实测输出快照**（固定序列上的取值），
 *      以字面量写死——即使日后有人把 legacy 拷贝也一起改错，快照仍能挡住回归；
 *   3. 对**本来就不一致**的实现，单独用差异用例显式记录行为变化，不做掩盖。
 *
 * 固定序列：60 个确定性伪随机收盘价（LCG 生成，两位小数），见 SERIES。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  calcMA,
  calcBOLL,
  calcMACD,
  calcMACDWithSeed,
  calcRSI,
  calcBIAS,
  calcROC,
} from '../indicators'

// ────────────────────────────────────────────────────────────────────────────
// 固定输入序列（生成规则：LCG(seed=123456789)，price += (r-0.45)*3，保留两位）
// ────────────────────────────────────────────────────────────────────────────
const SERIES = [
  98.97, 99.45, 100.38, 102, 101.73, 101.01, 101.92, 101.84, 101.78, 102.48,
  102.08, 101.81, 101.16, 102.77, 102.39, 103.27, 103.53, 102.27, 101.35, 101.15,
  101.8, 102.72, 101.47, 101.92, 102.46, 103.46, 102.97, 103.99, 104.45, 105.72,
  105.79, 105.22, 104.1, 104.49, 104.03, 104.21, 103.55, 104.22, 103.86, 104.76,
  103.94, 105.43, 104.62, 105.08, 105.17, 106.6, 105.49, 105.08, 105.17, 104.04,
  103.1, 102.94, 102.54, 102.4, 101.7, 101.12, 100.1, 100.13, 100.33, 100.61,
]

// ────────────────────────────────────────────────────────────────────────────
// 重构前旧实现（原样拷贝，仅作比对基准，生产代码不得再引用）
// ────────────────────────────────────────────────────────────────────────────

/** 旧 calcMA（KlineChart.vue / BacktestChart.vue） */
function legacyMA(data: number[], days: number): (number | null)[] {
  const result: (number | null)[] = []
  for (let i = 0; i < data.length; i++) {
    if (i < days - 1) { result.push(null); continue }
    let sum = 0
    for (let j = i - days + 1; j <= i; j++) sum += data[j]
    result.push(sum / days)
  }
  return result
}

/** 旧 calcBOLL（KlineChart.vue / BacktestChart.vue） */
function legacyBOLL(close: number[], days = 20, k = 2) {
  const mid = legacyMA(close, days)
  const upper: (number | null)[] = []
  const lower: (number | null)[] = []
  for (let i = 0; i < close.length; i++) {
    if (i < days - 1) { upper.push(null); lower.push(null); continue }
    let sum = 0
    for (let j = i - days + 1; j <= i; j++) sum += Math.pow(close[j] - (mid[i] || 0), 2)
    const std = Math.sqrt(sum / days)
    upper.push((mid[i] || 0) + k * std)
    lower.push((mid[i] || 0) - k * std)
  }
  return { upper, mid, lower }
}

/** 旧 calcMACD（KlineChart.vue / BacktestChart.vue，窗口种子 EMA） */
function legacyMACD(close: number[], fast = 12, slow = 26, signal = 9) {
  function ema(data: (number | null)[], n: number): (number | null)[] {
    const r: (number | null)[] = Array(data.length).fill(null)
    const k = 2 / (n + 1)
    let seedEnd = -1, seedSum = 0
    for (let s = 0; s <= data.length - n; s++) {
      let ok = true, sum = 0
      for (let j = s; j < s + n; j++) {
        const v = data[j]
        if (v == null) { ok = false; break }
        sum += v
      }
      if (ok) { seedEnd = s + n - 1; seedSum = sum; break }
    }
    if (seedEnd < 0) return r
    r[seedEnd] = seedSum / n
    for (let i = seedEnd + 1; i < data.length; i++) {
      const v = data[i]
      if (v == null) continue
      r[i] = v * k + (r[i - 1] || 0) * (1 - k)
    }
    return r
  }
  const ema12 = ema(close, fast)
  const ema26 = ema(close, slow)
  const dif = ema12.map((v, i) => (v == null || ema26[i] == null ? null : v - ema26[i]))
  const dea = ema(dif, signal)
  const macd = dif.map((v, i) => (v == null || dea[i] == null ? null : 2 * (v - dea[i])))
  return { dif, dea, macd }
}

/** 旧 calcRSI（KlineChart.vue / BacktestChart.vue，Wilder 平滑） */
function legacyRSI(close: number[], days = 14): (number | null)[] {
  const r: (number | null)[] = Array(close.length).fill(null)
  if (close.length <= days) return r
  let avgGain = 0, avgLoss = 0
  for (let j = 1; j <= days; j++) {
    const d = close[j] - close[j - 1]
    avgGain += Math.max(d, 0)
    avgLoss += Math.max(-d, 0)
  }
  avgGain /= days
  avgLoss /= days
  r[days] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss)
  for (let i = days + 1; i < close.length; i++) {
    const d = close[i] - close[i - 1]
    avgGain = (avgGain * (days - 1) + Math.max(d, 0)) / days
    avgLoss = (avgLoss * (days - 1) + Math.max(-d, 0)) / days
    r[i] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss)
  }
  return r
}

/** 旧 calcBIAS（KlineChart.vue / BacktestChart.vue） */
function legacyBIAS(close: number[], days = 20): (number | null)[] {
  const ma = legacyMA(close, days)
  return close.map((c, i) => ma[i] == null ? null : +(((c - (ma[i] as number)) / (ma[i] as number)) * 100).toFixed(4))
}

/** 旧 calcROC（KlineChart.vue / BacktestChart.vue） */
function legacyROC(close: number[], days = 20): (number | null)[] {
  return close.map((c, i) => i < days ? null : +(((c - close[i - days]) / close[i - days]) * 100).toFixed(4))
}

/** 旧 calcMACD（utils/intraday.ts 与 IntradayReplay.vue，带前一交易日种子，返回 hist） */
function legacyMACDSeed(prices: number[], seedPrices: number[] | undefined, fast = 12, slow = 26, signal = 9) {
  const seed = seedPrices || []
  const full = seed.concat(prices)
  const seedLen = seed.length
  if (full.length < slow) return null
  function ema(data: (number | null)[], period: number): (number | null)[] {
    const result: (number | null)[] = new Array(full.length).fill(null)
    const k = 2 / (period + 1)
    let seedIdx = -1
    for (let start = 0; start <= full.length - period; start++) {
      const window = data.slice(start, start + period)
      if (window.every(v => v !== null && !isNaN(v))) {
        seedIdx = start + period - 1
        let sum = 0
        for (let j = start; j < start + period; j++) sum += data[j]!
        result[seedIdx] = sum / period
        break
      }
    }
    if (seedIdx < 0) return result
    for (let i = seedIdx + 1; i < full.length; i++) {
      const val = data[i]
      if (val === null || isNaN(val)) continue
      const prev = result[i - 1]
      if (prev === null) continue
      result[i] = (val - prev) * k + prev
    }
    return result
  }
  const emaF = ema(full, fast)
  const emaS = ema(full, slow)
  const difFull: (number | null)[] = emaF.map((v, i) => v !== null && emaS[i] !== null ? v - emaS[i]! : null)
  const deaFull = ema(difFull, signal)
  const histFull: (number | null)[] = difFull.map((v, i) => v !== null && deaFull[i] !== null ? 2 * (v - deaFull[i]!) : null)
  return { dif: difFull.slice(seedLen), dea: deaFull.slice(seedLen), hist: histFull.slice(seedLen) }
}

/** 旧 calcMACD（DailyReplay.vue——朴素 EMA，种子=首值；**已废弃口径**） */
function legacyNaiveMACD(close: number[], fast = 12, slow = 26, signal = 9) {
  function ema(data: number[], n: number): number[] {
    const result: number[] = []
    const k = 2 / (n + 1)
    for (let i = 0; i < data.length; i++) {
      if (i === 0) result.push(data[i])
      else result.push(data[i] * k + result[i - 1] * (1 - k))
    }
    return result
  }
  const ema12 = ema(close, fast)
  const ema26 = ema(close, slow)
  const dif = ema12.map((v, i) => v - ema26[i])
  const dea = ema(dif, signal)
  const macd = dif.map((v, i) => 2 * (v - dea[i]))
  return { dif, dea, macd }
}

/** 旧 calculateMA（PlansKlineChart.vue——MA 保留两位小数；**已废弃口径**） */
function legacyRoundedMA(data: number[], period: number): (number | null)[] {
  return data.map((_, i) =>
    i < period - 1
      ? null
      : parseFloat((data.slice(i - period + 1, i + 1).reduce((a, b) => a + b, 0) / period).toFixed(2)),
  )
}

// ────────────────────────────────────────────────────────────────────────────
// 重构前实测输出快照（固定序列上的取值）
// ────────────────────────────────────────────────────────────────────────────
const RECORDED = {
  ma5: { 4: 100.506, 5: 100.914, 19: 102.314, 31: 105.03399999999999, 45: 105.38, 59: 100.458 },
  ma20: { 19: 101.667, 20: 101.80850000000001, 45: 104.60999999999999, 59: 103.27950000000001 },
  ma60Last: 102.90199999999997,
  bollUpper: { 19: 103.8632977940161, 20: 103.6230002066685, 40: 106.09062477167987, 41: 106.26016385587937, 59: 107.31584227983704 },
  bollLower: { 19: 99.4707022059839, 20: 99.99399979333153, 40: 101.64237522832013, 59: 99.24315772016298 },
  macdDif: { 25: 0.418516440953951, 26: 0.4463274114668536, 33: 0.9247845852830068, 45: 0.7483914129148133, 59: -0.9316601334436712 },
  macdDea: { 33: 0.7498639484451594, 39: 0.698970741967386, 45: 0.6647570037634591, 59: -0.4662140912040361 },
  macdHist: { 33: 0.34984127367569484, 39: -0.1492355115635171, 45: 0.16726881830270823, 59: -0.9308920844792701 },
  rsi14: { 14: 68.83259911894274, 15: 71.7781528076097, 25: 63.62273944570591, 40: 54.32579997869457, 59: 35.995442896435236 },
  bias20: { 19: -0.5085, 20: -0.0083, 33: 1.2245, 45: 1.9023, 59: -2.5847 },
  roc20: { 20: 2.8595, 33: 1.6736, 45: 3.035, 59: -3.9614 },
  seedDif: { 5: -0.19718690570840636, 13: 0.11933137752320988, 33: 0.8016363746001929, 59: -0.9496179439810675 },
  seedDea: { 13: -0.010369604338481823, 33: 0.6260968625094887, 59: -0.49221502828887953 },
  seedHist: { 13: 0.2594019637233834, 33: 0.35107902418140835, 59: -0.9148058313843759 },
  naiveDif: { 0: 0, 59: -0.9214356358359623 },
  roundedMa20At19: 101.67,
}

/** 断言「共享实现 vs 旧实现」全数组逐点一致（null 也需一致） */
function expectSameArray(actual: (number | null)[], legacy: (number | null)[]) {
  expect(actual.length).toBe(legacy.length)
  actual.forEach((v, i) => {
    if (legacy[i] === null) {
      expect(v).toBeNull()
    } else {
      expect(v).toBeCloseTo(legacy[i] as number, 10)
    }
  })
}

// ────────────────────────────────────────────────────────────────────────────
describe('utils/indicators — MA/BOLL 等价性', () => {
  it('calcMA 与旧实现逐点一致（5/10/20/60 日）', () => {
    for (const d of [5, 10, 20, 60]) {
      expectSameArray(calcMA(SERIES, d), legacyMA(SERIES, d))
    }
  })

  it('calcMA 与重构前快照一致（含前导 null 与末值）', () => {
    const ma5 = calcMA(SERIES, 5)
    const ma20 = calcMA(SERIES, 20)
    const ma60 = calcMA(SERIES, 60)
    for (const [i, v] of Object.entries(RECORDED.ma5)) expect(ma5[+i]).toBeCloseTo(v, 10)
    for (const [i, v] of Object.entries(RECORDED.ma20)) expect(ma20[+i]).toBeCloseTo(v, 10)
    expect(ma5.slice(0, 4)).toEqual([null, null, null, null])
    expect(ma20.slice(0, 19).every(v => v === null)).toBe(true)
    expect(ma60.slice(0, 59).every(v => v === null)).toBe(true)
    expect(ma60[59]).toBeCloseTo(RECORDED.ma60Last, 10)
  })

  it('calcMA 数据不足时全 null', () => {
    expect(calcMA([1, 2], 5)).toEqual([null, null])
    expect(calcMA([], 5)).toEqual([])
  })

  it('calcBOLL 与旧实现逐点一致（mid 等于 MA20）', () => {
    const boll = calcBOLL(SERIES)
    const legacy = legacyBOLL(SERIES)
    expectSameArray(boll.mid, legacy.mid)
    expectSameArray(boll.upper, legacy.upper)
    expectSameArray(boll.lower, legacy.lower)
  })

  it('calcBOLL 与重构前快照一致', () => {
    const boll = calcBOLL(SERIES)
    for (const [i, v] of Object.entries(RECORDED.bollUpper)) expect(boll.upper[+i]).toBeCloseTo(v, 10)
    for (const [i, v] of Object.entries(RECORDED.bollLower)) expect(boll.lower[+i]).toBeCloseTo(v, 10)
    expect(boll.mid[19]).toBeCloseTo(RECORDED.ma20[19], 10)
  })

  it('calcBOLL 数据不足时三线全 null；自定义 k 生效', () => {
    const short = calcBOLL([1, 2, 3], 20, 2)
    expect(short.upper).toEqual([null, null, null])
    expect(short.mid).toEqual([null, null, null])
    expect(short.lower).toEqual([null, null, null])
    // k 放大一倍 → 轨道间距翻倍
    const boll2 = calcBOLL(SERIES, 20, 2)
    const boll4 = calcBOLL(SERIES, 20, 4)
    expect((boll4.upper[59]! - boll4.mid[59]!)).toBeCloseTo((boll2.upper[59]! - boll2.mid[59]!) * 2, 10)
  })
})

describe('utils/indicators — MACD（日线，窗口种子 EMA）/ RSI / BIAS / ROC', () => {
  it('calcMACD 与旧实现（KlineChart 基准版）逐点一致', () => {
    const macd = calcMACD(SERIES)
    const legacy = legacyMACD(SERIES)
    expectSameArray(macd.dif, legacy.dif)
    expectSameArray(macd.dea, legacy.dea)
    expectSameArray(macd.macd, legacy.macd)
  })

  it('calcMACD 与重构前快照一致（hist 为 2×(DIF-DEA)）', () => {
    const { dif, dea, macd } = calcMACD(SERIES)
    for (const [i, v] of Object.entries(RECORDED.macdDif)) expect(dif[+i]).toBeCloseTo(v, 10)
    for (const [i, v] of Object.entries(RECORDED.macdDea)) expect(dea[+i]).toBeCloseTo(v, 10)
    for (const [i, v] of Object.entries(RECORDED.macdHist)) expect(macd[+i]).toBeCloseTo(v, 10)
    expect(dif.slice(0, 25).every(v => v === null)).toBe(true)   // slow-1 = 25
    expect(dea.slice(0, 33).every(v => v === null)).toBe(true)   // slow+signal-2 = 33
    expect(macd[33]).toBeCloseTo(2 * (dif[33]! - dea[33]!), 10)
  })

  it('calcMACD 数据不足（< slow）时全 null', () => {
    expect(calcMACD([1, 2, 3])).toEqual({
      dif: [null, null, null],
      dea: [null, null, null],
      macd: [null, null, null],
    })
  })

  it('calcRSI 与旧实现逐点一致 + 快照一致（Wilder 平滑）', () => {
    const rsi = calcRSI(SERIES, 14)
    expectSameArray(rsi, legacyRSI(SERIES, 14))
    for (const [i, v] of Object.entries(RECORDED.rsi14)) expect(rsi[+i]).toBeCloseTo(v, 10)
    expect(rsi.slice(0, 14).every(v => v === null)).toBe(true)
  })

  it('calcRSI 边界：数据不足全 null；连续上涨 avgLoss=0 → 100', () => {
    expect(calcRSI([1, 2, 3], 14)).toEqual([null, null, null])
    const mono = Array.from({ length: 16 }, (_, i) => i + 1)
    const r = calcRSI(mono, 14)
    expect(r[14]).toBe(100)
    expect(r[15]).toBe(100)
  })

  it('calcBIAS 与旧实现逐点一致 + 快照一致（保留 4 位小数）', () => {
    const bias = calcBIAS(SERIES, 20)
    expectSameArray(bias, legacyBIAS(SERIES, 20))
    for (const [i, v] of Object.entries(RECORDED.bias20)) expect(bias[+i]).toBe(v)
    expect(bias.slice(0, 19).every(v => v === null)).toBe(true)
  })

  it('calcROC 与旧实现逐点一致 + 快照一致（保留 4 位小数）', () => {
    const roc = calcROC(SERIES, 20)
    expectSameArray(roc, legacyROC(SERIES, 20))
    for (const [i, v] of Object.entries(RECORDED.roc20)) expect(roc[+i]).toBe(v)
    expect(roc.slice(0, 20).every(v => v === null)).toBe(true)
  })
})

describe('utils/indicators — calcMACDWithSeed（分时口径）', () => {
  const seed = SERIES.slice(0, 20)

  it('与旧实现（utils/intraday.ts + IntradayReplay.vue）逐点一致', () => {
    const macd = calcMACDWithSeed(SERIES, seed)!
    const legacy = legacyMACDSeed(SERIES, seed)!
    expectSameArray(macd.dif, legacy.dif)
    expectSameArray(macd.dea, legacy.dea)
    expectSameArray(macd.hist, legacy.hist)
  })

  it('与重构前快照一致，且长度对齐今日数据（切掉种子区）', () => {
    const macd = calcMACDWithSeed(SERIES, seed)!
    expect(macd.dif.length).toBe(SERIES.length)
    expect(macd.dea.length).toBe(SERIES.length)
    expect(macd.hist.length).toBe(SERIES.length)
    for (const [i, v] of Object.entries(RECORDED.seedDif)) expect(macd.dif[+i]).toBeCloseTo(v, 10)
    for (const [i, v] of Object.entries(RECORDED.seedDea)) expect(macd.dea[+i]).toBeCloseTo(v, 10)
    for (const [i, v] of Object.entries(RECORDED.seedHist)) expect(macd.hist[+i]).toBeCloseTo(v, 10)
  })

  it('无种子可用时返回 null（合并序列不足 slow）', () => {
    expect(calcMACDWithSeed([1, 2, 3], undefined)).toBeNull()
  })

  it('种子与日线口径的差异：种子使前段立即有值（分时图首屏即有 MACD）', () => {
    const seeded = calcMACDWithSeed(SERIES, seed)!
    const daily = calcMACD(SERIES)
    expect(seeded.dif[5]).not.toBeNull()
    expect(daily.dif[5]).toBeNull()
    // 后段在种子足够长时收敛到日线口径附近（同一递推、仅初始条件不同）
    expect(seeded.dif[59]).toBeCloseTo(daily.dif[59]!, 1)
  })
})

// ────────────────────────────────────────────────────────────────────────────
// 行为变化显式记录（本来就不一致的两处，合并后以 KlineChart 基准口径为准）
// ────────────────────────────────────────────────────────────────────────────
describe('utils/indicators — 合并前后行为变化（不掩盖差异）', () => {
  it('DailyReplay 旧朴素 EMA 与统一口径不同：前 25 根由「有值」变为 null', () => {
    const naive = legacyNaiveMACD(SERIES)
    const unified = calcMACD(SERIES)
    // 旧实现：从第 0 根就有 DIF/MACD（种子=首值）
    expect(naive.dif[0]).toBe(0)
    expect(naive.macd[0]).toBe(0)
    // 统一后：与后端口径对齐，窗口不足段为 null
    expect(unified.dif[0]).toBeNull()
    expect(unified.macd[0]).toBeNull()
    // 末值已收敛到接近（差异来自初始条件），但并非逐点相等
    expect(naive.dif[59]).toBeCloseTo(RECORDED.naiveDif[59], 10)
    expect(unified.dif[59]).not.toBeCloseTo(naive.dif[59], 3)
  })

  it('PlansKlineChart 旧 MA 保留两位与统一口径不同（不再四舍五入）', () => {
    const rounded = legacyRoundedMA(SERIES, 20)
    const unified = calcMA(SERIES, 20)
    expect(rounded[19]).toBe(RECORDED.roundedMa20At19)   // 101.67
    expect(unified[19]).toBeCloseTo(RECORDED.ma20[19], 10) // 101.667
    expect(rounded[19]).not.toBe(unified[19])
  })
})

// ────────────────────────────────────────────────────────────────────────────
// 重复实现消除守卫（防止后续再长出第 2 份内联实现）
// ────────────────────────────────────────────────────────────────────────────
describe('utils/indicators — 重复实现已消除', () => {
  const here = dirname(fileURLToPath(import.meta.url))
  const srcDir = resolve(here, '..', '..')
  const read = (p: string) => readFileSync(join(srcDir, p), 'utf-8')

  const consumers: Array<[string, RegExp]> = [
    ['components/chart/KlineChart.vue', /from '@\/utils\/indicators'/],
    ['components/chart/BacktestChart.vue', /from '@\/utils\/indicators'/],
    ['components/chart/PlansKlineChart.vue', /from '@\/utils\/indicators'/],
    ['components/training/DailyReplay.vue', /from '@\/utils\/indicators'/],
    ['components/training/IntradayReplay.vue', /from '@\/utils\/indicators'/],
    ['utils/intraday.ts', /from '\.\/indicators'/],
  ]

  it.each(consumers)('%s 从共享指标库导入', (file, pattern) => {
    expect(read(file)).toMatch(pattern)
  })

  it.each(consumers)('%s 不再内联定义指标函数', (file) => {
    const src = read(file)
    for (const name of ['calcMA', 'calcBOLL', 'calcMACD', 'calcRSI', 'calcBIAS', 'calcROC', 'calcMACDWithSeed', 'calculateMA']) {
      expect(src).not.toContain(`function ${name}(`)
    }
  })

  it('共享库导出的函数覆盖全部被消除的重复实现', () => {
    const src = read('utils/indicators.ts')
    for (const name of ['calcMA', 'calcBOLL', 'calcMACD', 'calcMACDWithSeed', 'calcRSI', 'calcBIAS', 'calcROC']) {
      expect(src).toContain(`export function ${name}(`)
    }
  })
})
