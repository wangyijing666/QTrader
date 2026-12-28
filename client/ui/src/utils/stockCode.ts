/**
 * 股票代码规范化（前端）
 *
 * 与后端 `client/services/data_source.py::normalize_stock_code` 同表实现，
 * 避免前后端后缀推断规则漂移（六轮全量审查 P1-7：北交所 92/8/4 开头曾被
 * 拼成 .SH/.SZ 导致跳错标的、详情页空白）。
 *
 * 规则（长前缀优先）：
 *   已带 `.XX` 后缀 → 原样大写
 *   92 / 8 / 4 开头 → .BJ（北交所，须先于 "9" 的沪市判断）
 *   60 / 68 / 5 / 9 / 11 开头 → .SH
 *   00 / 30 / 20 / 12 / 15 / 16 / 17 / 18 / 31 开头 → .SZ
 *   其余（名称、非法位数等）→ 空串（调用方不应据此跳转）
 */

/** 沪市前缀（顺序无关，均为 1~2 位定长前缀） */
const SH_PREFIXES = ['60', '68', '5', '9', '11'] as const
/** 深市前缀 */
const SZ_PREFIXES = ['00', '30', '20', '12', '15', '16', '17', '18', '31'] as const
/** 北交所前缀（92 为长前缀，须先匹配） */
const BJ_PREFIXES = ['92', '8', '4'] as const

/**
 * 6 位代码 / 完整代码 → 带市场后缀的完整格式；无法识别返回空串。
 */
export function normalizeStockCode(input: string | null | undefined): string {
  const q = (input ?? '').trim()
  // 已带后缀：仅规范化大小写（如 600519.sh → 600519.SH）
  if (/^\d{6}\.[A-Za-z]{2}$/.test(q)) return q.toUpperCase()
  if (/^\d{6}$/.test(q)) {
    if (BJ_PREFIXES.some(p => q.startsWith(p))) return `${q}.BJ`
    if (SH_PREFIXES.some(p => q.startsWith(p))) return `${q}.SH`
    if (SZ_PREFIXES.some(p => q.startsWith(p))) return `${q}.SZ`
  }
  return ''
}
