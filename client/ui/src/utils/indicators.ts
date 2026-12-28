/**
 * 技术指标共享计算库（纯函数，无副作用）
 *
 * 背景（六轮审查 P2-5）：KlineChart / BacktestChart / IntradayReplay / DailyReplay /
 * PlansKlineChart 各自实现了一份逐行几乎相同的 calcMA/calcBOLL/calcMACD/calcRSI/
 * calcBIAS/calcROC（合计 ~187 行重复）。本文件以 **KlineChart.vue 原实现为基准**
 * 统一口径（其注释声明与后端口径对齐）：
 *   - MA：简单移动平均，前 days-1 根为 null
 *   - BOLL：mid=SMA(N)，上下轨 = mid ± k*总体标准差（除以 N，非样本 N-1）
 *   - MACD：EMA 种子 = 第一个不含 null 的完整窗口均值（对齐后端 indicators.ema），
 *           hist = 2 × (DIF - DEA)（A 股 2 倍口径），NaN-safe 指数递推
 *   - RSI：Wilder 平滑递推（非简单平均），对齐后端 indicators.rsi / bt.indicators.RSI
 *   - BIAS：(close - SMA) / SMA × 100，保留 4 位小数，对齐后端 indicators.sma
 *   - ROC：(close - close[N]) / close[N] × 100，保留 4 位小数，对齐后端 indicators.roc
 *
 * 另含分时专用 `calcMACDWithSeed`（前一交易日数据做 EMA 种子、返回 hist 字段），
 * 供 utils/intraday.ts 与 IntradayReplay.vue 共用——它与日线 `calcMACD` 语义不同
 * （多了 seed 段、返回字段名为 hist），故不作为同一个函数合并。
 *
 * 行为差异说明见 `__tests__/indicators.test.ts`（DailyReplay 朴素 EMA、
 * PlansKlineChart 两位小数 MA 已统一到本文件基准口径）。
 */

/** 计算 MA（简单移动平均）；前 days-1 根为 null */
export function calcMA(data: number[], days: number): (number | null)[] {
  const result: (number | null)[] = []
  for (let i = 0; i < data.length; i++) {
    if (i < days - 1) { result.push(null); continue }
    let sum = 0
    for (let j = i - days + 1; j <= i; j++) sum += data[j]
    result.push(sum / days)
  }
  return result
}

/** 计算 BOLL（布林带）：mid=SMA(days)，上下轨 = mid ± k×总体标准差 */
export function calcBOLL(close: number[], days = 20, k = 2): {
  upper: (number | null)[]
  mid: (number | null)[]
  lower: (number | null)[]
} {
  const mid = calcMA(close, days)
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

/**
 * 计算 MACD（日线口径）：返回 { dif, dea, macd }，macd 为 2×(DIF-DEA)
 * 对齐后端 indicators.ema：种子 = 第一个不含 NaN 的完整窗口均值，指数递推（NaN-safe）
 */
export function calcMACD(close: number[], fast = 12, slow = 26, signal = 9): {
  dif: (number | null)[]
  dea: (number | null)[]
  macd: (number | null)[]
} {
  // 对齐后端 indicators.ema：种子 = 第一个不含 NaN 的完整窗口均值，指数递推（NaN-safe）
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

/**
 * 计算分钟级 MACD（分时口径，带前一交易日种子）
 * - 拼接 seedPrices + prices 在合并序列上计算，只返回今日部分
 * - 返回字段名为 hist（兼容分时图/回放既有调用）
 * - 合并序列长度 < slow 时返回 null
 */
export function calcMACDWithSeed(
  prices: number[],
  seedPrices: number[] | undefined,
  fast = 12,
  slow = 26,
  signal = 9,
): { dif: (number | null)[]; dea: (number | null)[]; hist: (number | null)[] } | null {
  // 拼接种子数据 + 今日数据，在合并序列上算 MACD，只返回今日部分
  const seed = seedPrices || []
  const full = seed.concat(prices)
  const seedLen = seed.length

  if (full.length < slow) return null

  function ema(data: (number | null)[], period: number): (number | null)[] {
    const result: (number | null)[] = new Array(full.length).fill(null)
    const k = 2 / (period + 1)

    // 找第一个不含 null 的完整窗口作为种子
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
  const difFull: (number | null)[] = emaF.map((v, i) =>
    v !== null && emaS[i] !== null ? v - emaS[i]! : null,
  )
  const deaFull = ema(difFull, signal)
  const histFull: (number | null)[] = difFull.map((v, i) =>
    v !== null && deaFull[i] !== null ? 2 * (v - deaFull[i]!) : null,
  )

  // 只返回今日部分（切掉种子区）
  return {
    dif: difFull.slice(seedLen),
    dea: deaFull.slice(seedLen),
    hist: histFull.slice(seedLen),
  }
}

/** 计算 RSI（Wilder 平滑递推）；前 days 根为 null */
export function calcRSI(close: number[], days = 14): (number | null)[] {
  // 对齐后端 indicators.rsi / bt.indicators.RSI：Wilder 平滑递推（非简单平均）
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

/** 计算 BIAS（乖离率）；保留 4 位小数 */
export function calcBIAS(close: number[], days = 20): (number | null)[] {
  // 对齐后端 indicators.sma：乖离率 = (close - SMA) / SMA * 100
  const ma = calcMA(close, days)
  return close.map((c, i) => ma[i] == null ? null : +(((c - (ma[i] as number)) / (ma[i] as number)) * 100).toFixed(4))
}

/** 计算 ROC（变化率）；保留 4 位小数 */
export function calcROC(close: number[], days = 20): (number | null)[] {
  // 对齐后端 indicators.roc / bt.indicators.ROC100：ROC = (当前 - N日前) / N日前 * 100
  return close.map((c, i) => i < days ? null : +(((c - close[i - days]) / close[i - days]) * 100).toFixed(4))
}
