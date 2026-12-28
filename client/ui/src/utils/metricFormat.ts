/**
 * 指标看板数值格式化（所有数值出口统一走这里）
 *
 * 硬约束：null / undefined / NaN 一律变成 `--`，页面任何位置不得出现
 * `NaN` / `undefined` 字面量。
 */
import type { MetricQuantiles } from '@/api/metrics'

/** 分位载荷的最小形状（TTFT 与三类延迟共用） */
export type QuantileLike = Pick<MetricQuantiles, 'note' | 'p95' | 'samples' | 'buckets'>

/** 秒值：保留 3 位小数 */
export function fmtSeconds(v: number | null | undefined, digits = 3): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--'
  return v.toFixed(digits)
}

/** 整数（token / 样本数）：千分位 */
export function fmtInt(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--'
  // 手写千分位（不用 toLocaleString：避免 node/happy-dom 的 ICU 差异影响断言）
  return String(Math.round(v)).replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}

/** 成本：6 位小数（与后端 round(x, 6) 口径一致） */
export function fmtCost(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--'
  return v.toFixed(6)
}

/** 比率：0.032 → 3.2%；null → `--` */
export function fmtRate(v: number | null | undefined, digits = 1): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--'
  return `${(v * 100).toFixed(digits)}%`
}

/** 小数（平均轮次等）：保留 1 位；null → `--` */
export function fmtDecimal(v: number | null | undefined, digits = 1): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--'
  return v.toFixed(digits)
}

/** 样本数（缺失按 0） */
export function sampleCount(v: number | null | undefined): number {
  return v !== null && v !== undefined && Number.isFinite(v) ? v : 0
}

/** note 非空 → 数值位显示 `--`（接口已明说这批数不可信） */
export function p95Text(q: QuantileLike | null): string {
  if (!q || q.note) return '--'
  return fmtSeconds(q.p95)
}

/** 样本不足时同时说明当前数量和最低样本要求。 */
export function lowSampleText(q: QuantileLike | null): string {
  return `样本不足（${fmtInt(sampleCount(q?.samples))} 个，至少需 20 个），分位仅供参考`
}

/** 明确标注 P95 超过统计上限。 */
export function cappedText(q: QuantileLike | null): string {
  const buckets = q && Array.isArray(q.buckets) ? q.buckets : []
  const maxBucket = buckets.length > 0 ? buckets[buckets.length - 1] : null
  const limit = maxBucket === null ? '' : `（${maxBucket} 秒）`
  return `P95 已超过统计上限${limit}，实际耗时更长`
}

/** 窗口数据不完整提示 */
export function truncatedText(): string {
  return '窗口数据不完整：进程启动时间短于所选窗口，或样本量超过内存上限'
}

const conversationOutcomes: Record<string, string> = {
  stop: '已返回回复',
  cancelled: '本轮已停止',
  error: '失败',
  partial: '结果不完整',
  waiting_clarification: '待澄清',
  waiting_confirmation: '待确认',
}

/** 将归档中的对话结束原因转换为中文。 */
export function conversationOutcomeText(value: string | null | undefined): string | undefined {
  return value ? conversationOutcomes[value] : undefined
}
