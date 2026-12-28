/**
 * 定时任务展示层格式化（spec 17 布局整改）
 *
 * 集中处理三件事，避免各组件重复实现并漂移：
 * 1. 数值/时间格式：毫秒→人话、千分位、完整时间和执行耗时
 * 2. 执行结果 → 结构化 chips（失败/中断单列 warn，0 值弱化）
 * 3. 状态三态分离：运行态（运行中/停止中）∪ 结果态（成功/部分失败/失败/已中断/空闲）
 *    —— 修复"失败 63 却标成功"的误导
 */
import type { CollectionScope, CollectionScopeOption, TaskHistoryItem, TaskItem } from '@/types'

/** 执行结果字段 → 中文标签（后端 result JSON 的键） */
export const RESULT_LABELS: Record<string, string> = {
  collected: '采集', skipped: '跳过', failed: '失败', cancelled: '中断',
  status: '状态', generated: '生成', saved: '保存', done: '完成',
  total: '总数', elapsed_ms: '耗时',
  published: '来源发布', recommend: '新增评级', forecast: '预测更新',
  window_start: '核对起日', window_end: '核对止日',
  checked_days: '已核对天数', empty_days: '无事件天数', failed_days: '未核对天数', actual_events: '含公布值的事件',
  sources_ok: '已核对来源', sources_failed: '失败来源', retired: '归档排期',
  latest_report_date: '最新报告期', report_period_advanced: '报告期',
  records_written: '写入或更新报告期',
  ready: '缓存就绪', sampled: '抽样标的', real_ratio: '真实数据占比',
  downloaded: '补下载标的', repair_supported: '支持程序化补下载', target_date: '目标交易日',
  date: '报告日期', advancers: '上涨', decliners: '下跌', picks: '关注池', pushed: '飞书推送', archived: '已归档',
  reviewed: '复盘计划', stocks_reviewed: '复盘个股', market_tone: '市场定调', snapshot_saved: '净值快照',
  cpi: 'CPI', ppi: 'PPI', pmi: 'PMI', m2: 'M2',
  social_financing: '社融', lpr: 'LPR', bond_yield: '国债收益率',
}

export interface ResultChip {
  key: string
  label: string
  value: string
  /** zero=0 值弱化；warn=失败/中断等需要注意；normal=普通 */
  kind: 'zero' | 'warn' | 'normal'
}

export interface StatusMeta {
  label: string
  cls: string
  hint: string
}

/** 千分位整数 */
export function fmtInt(v: number): string {
  return v.toLocaleString('en-US')
}

/** 毫秒 → 人话（45 秒 / 7分32秒 / 1小时3分）；非法值返回 — */
export function durText(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return '—'
  const sec = Math.round(ms / 1000)
  if (sec < 60) return `${sec} 秒`
  const m = Math.floor(sec / 60)
  const rest = sec % 60
  if (m < 60) return rest ? `${m}分${rest}秒` : `${m} 分钟`
  const h = Math.floor(m / 60)
  const mm = m % 60
  return mm ? `${h}小时${mm}分` : `${h} 小时`
}

/** 完整时间 YYYY-MM-DD HH:MM:SS（title / 悬浮用） */
export function fmtFullTime(s?: string | null): string {
  if (!s) return '—'
  return s.replace('T', ' ').slice(0, 19)
}

function toDate(s?: string | null): Date | null {
  if (!s) return null
  const d = new Date(s.replace(' ', 'T'))
  return Number.isNaN(d.getTime()) ? null : d
}

/** 起止时间耗时（复用 durText，毫秒来源为两端时间差） */
export function histDuration(h: { started_at?: string | null; finished_at?: string | null }): string {
  const s = toDate(h.started_at)
  const e = toDate(h.finished_at)
  if (!s || !e) return '—'
  return durText(e.getTime() - s.getTime())
}

/** 将运行中的范围与历史范围按同一口径展示。 */
export function collectionScopeLabel(
  key: string, scope?: CollectionScope | null, options: CollectionScopeOption[] = [],
): string {
  if (scope) {
    if ('news_kind' in scope) {
      if (scope.news_kind === 'watch') return `关注快讯 · ${scope.trade_date}`
      const period = scope.start_date === scope.end_date ? scope.start_date : `${scope.start_date} 至 ${scope.end_date}`
      return `个股文章 · ${scope.stock_code ?? '全市场'} · ${period}`
    }
    if ('stock_code' in scope) return key === 'news' ? `单股 ${scope.stock_code} · 近期文章` : `单股 ${scope.stock_code}`
    if ('start_date' in scope) return `${scope.start_date} 至 ${scope.end_date}`
    if ('report_kind' in scope) return scope.report_kind === 'brief' ? '近 30 天盘前晨报' : '近 30 天盘后复盘'
    const value = 'indicator' in scope ? scope.indicator : scope.source
    return options.find(option => option.value === value)?.label ?? value
  }
  if (key === 'news') return '全市场 · 近期文章'
  if (['financial', 'report'].includes(key)) return '全市场'
  if (key === 'macro') return '全部指标'
  if (key === 'catalyst') return '全部机构'
  return ''
}

/** 执行结果 → chips（耗时转人话、数字千分位、0 值弱化、失败/中断告警）
 *  排序：告警项优先（失败/中断最先看到）→ 普通项 → 0 值项最后（列表窄处截断时先丢噪声） */
export function resultItems(result: Record<string, any> | null | undefined): ResultChip[] {
  if (!result) return []
  const out: ResultChip[] = []
  const rank: Record<ResultChip['kind'], number> = { warn: 0, normal: 1, zero: 2 }
  for (const [key, raw] of Object.entries(result)) {
    if (raw === undefined || raw === null) continue
    if (key === 'cancelled' && raw === false) continue
    if (key === 'no_new_report') {
      if (raw === true && typeof result.report_period_advanced !== 'boolean') {
        out.push({ key: 'report_period_advanced', label: '报告期', value: '未推进', kind: 'normal' })
      }
      continue
    }
    const label = RESULT_LABELS[key] || key
    let value: string
    if (key === 'elapsed_ms') value = durText(Number(raw))
    else if (key === 'report_period_advanced') value = raw === true ? '已推进' : '未推进'
    else if (key === 'real_ratio' && typeof raw === 'number') value = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 }).format(raw)
    else if (typeof raw === 'boolean') value = raw ? '是' : '否'
    else if (typeof raw === 'number') value = fmtInt(raw)
    else value = String(raw)

    let kind: ResultChip['kind'] = 'normal'
    if (typeof raw === 'number') {
      if ((key === 'failed' && raw > 0) || (key === 'cancelled' && raw > 0)) kind = 'warn'
      else if (raw === 0) kind = 'zero'
    }
    out.push({ key, label, value, kind })
  }
  return out.sort((a, b) => rank[a.kind] - rank[b.kind])
}

/**
 * 单条历史记录的结果态（不含"是否正在运行"的实时信息）。
 * completed 但 result.failed>0 → 「部分失败」（warn），不再误标成功。
 */
export function historyStatusMeta(h: TaskHistoryItem): StatusMeta {
  if (h.status === 'running') {
    return { label: '运行中', cls: 'st-running', hint: '历史记录仍标记为运行中（可能为异常退出）' }
  }
  if (h.status === 'cancelled' || (h.status === 'completed' && h.result?.cancelled === true)) {
    return { label: '已中断', cls: 'st-cancelled', hint: h.error || '本次采集被中断' }
  }
  if (h.status === 'postponed') {
    return { label: '已推迟', cls: 'st-warn', hint: h.error || '源端未就绪，本次未导入' }
  }
  if (h.status === 'skipped') {
    return { label: '已跳过', cls: 'st-warn', hint: h.result?.reason || h.error || '本轮未执行采集' }
  }
  if (h.status === 'completed' && h.result?.skipped === true) {
    return { label: '已跳过', cls: 'st-warn', hint: h.result.reason || '本轮未执行采集' }
  }
  if (h.status === 'completed' && h.task_key === 'financial' && h.result?.scope?.stock_code
      && h.result.skipped === 1) {
    return { label: '源端无财报', cls: 'st-idle', hint: 'QMT 缓存未返回这只股票的财报' }
  }
  if (h.task_key === 'macro' && h.result) {
    const values = ['cpi', 'ppi', 'pmi', 'm2', 'social_financing', 'lpr', 'bond_yield']
      .map(key => h.result?.[key]).filter((value) => typeof value === 'number')
    const failed = values.filter((value) => value === -1).length
    if (failed === values.length && failed > 0) {
      return { label: '失败', cls: 'st-error', hint: h.error || `${failed} 个宏观采集子项均失败` }
    }
    if (failed > 0) {
      return { label: '部分失败', cls: 'st-warn', hint: h.error || `${failed} 个宏观采集子项失败` }
    }
  }
  const failed = ['failed', 'failed_days', 'sources_failed', 'failed_codes']
    .reduce((total, key) => total + Math.max(0, Number(h.result?.[key]) || 0), 0)
  const collected = ['done', 'collected', 'checked_days', 'sources_ok', 'saved', 'rows_inserted']
    .some(key => Number(h.result?.[key]) > 0)
  if (failed && (collected || h.status === 'completed')) {
    return { label: '部分失败', cls: 'st-warn', hint: h.error || h.result?.reason || `本次采集有 ${fmtInt(failed)} 项失败` }
  }
  if (h.status === 'failed' || failed || h.result?.rate_limited === true) {
    return { label: '失败', cls: 'st-error', hint: h.error || h.result?.reason || '本次采集失败' }
  }
  const cancelled = Number(h.result?.cancelled ?? 0)
  if (cancelled > 0) {
    return { label: '部分中断', cls: 'st-warn', hint: `本次采集有 ${fmtInt(cancelled)} 项中断` }
  }
  if (h.status === 'completed') return { label: '成功', cls: 'st-ok', hint: '本次采集成功' }
  return { label: '待核实', cls: 'st-idle', hint: '无法识别该次采集的结果' }
}

/**
 * 任务状态元信息：运行态优先（实时），否则取最近一次历史的结果态。
 */
export function statusMeta(t: Pick<TaskItem, 'running' | 'cancel_requested'>, last?: TaskHistoryItem | null): StatusMeta {
  if (t.running) {
    return t.cancel_requested
      ? { label: '停止中', cls: 'st-cancelled', hint: '已请求停止，等待当前批次退出' }
      : { label: '运行中', cls: 'st-running', hint: '正在执行，日志实时刷新' }
  }
  if (!last) return { label: '暂无记录', cls: 'st-idle', hint: '暂无已结束的采集记录' }
  return historyStatusMeta(last)
}

/** 日志行级别（按关键词粗判，仅用于着色，不改变内容） */
export function logLineKind(msg: string): 'error' | 'warn' | 'ok' | 'normal' {
  const s = msg || ''
  if (/失败|错误|异常|error|fail/i.test(s)) return 'error'
  if (/中断|跳过|警告|warn|cancel/i.test(s)) return 'warn'
  if (/完成|成功|已生成|done|ok/i.test(s)) return 'ok'
  return 'normal'
}
