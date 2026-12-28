/**
 * taskFormat 单测（spec 17 布局整改）
 *
 * 锁住三组行为，防止"数字格式/状态语义"回归：
 * 1. 时间与耗时格式化：毫秒→人话（不再出现 `耗时 451979`）、紧凑时间（表格列不断行）
 * 2. 结果结构化：千分位、0 值弱化、失败/中断告警
 * 3. 状态三态分离：completed 但 failed>0 → 「部分失败」而非「成功」
 */
import { describe, it, expect } from 'vitest'
import type { TaskHistoryItem, TaskItem } from '@/types'
import {
  durText, fmtFullTime, fmtInt, histDuration, historyStatusMeta,
  logLineKind, resultItems, statusMeta,
} from '../taskFormat'

function task(over: Partial<TaskItem> = {}): TaskItem {
  return {
    key: 'kline', name: '全市场日K采集', desc: 'desc', schedule: '15:30', source: 'qmt_shared',
    running: false, last_started_at: null, last_run_at: null, last_result: null,
    last_error: null, cancel_requested: false, cancelled: false, log: [],
    ...over,
  }
}

function hist(over: Partial<TaskHistoryItem> = {}): TaskHistoryItem {
  return {
    id: 1, task_key: 'kline', task_name: '全市场日K采集', status: 'completed',
    started_at: '2026-09-23 17:28:26', finished_at: '2026-09-23 17:35:58',
    result: null, error: null,
    ...over,
  }
}

describe('taskFormat · 格式化', () => {
  it('毫秒耗时转人话（修复 耗时 451979 裸毫秒）', () => {
    expect(durText(451_979)).toBe('7分32秒')
    expect(durText(45_000)).toBe('45 秒')
    expect(durText(120_000)).toBe('2 分钟')
    expect(durText(3_930_000)).toBe('1小时5分')
    expect(durText(Number.NaN)).toBe('—')
    expect(durText(-1)).toBe('—')
  })

  it('完整时间保留秒，空值显示占位', () => {
    expect(fmtFullTime('2026-09-23T17:28:26')).toBe('2026-09-23 17:28:26')
    expect(fmtFullTime(null)).toBe('—')
    expect(fmtInt(4818224)).toBe('4,818,224')
  })

  it('历史耗时 = 结束 - 开始', () => {
    expect(histDuration({ started_at: '2026-09-23 17:28:26', finished_at: '2026-09-23 17:35:58' }))
      .toBe('7分32秒')
    expect(histDuration({ started_at: '2026-09-23 17:28:26', finished_at: null })).toBe('—')
  })
})

describe('taskFormat · 结果结构化', () => {
  it('耗时键转人话、数字千分位、0 值弱化、失败告警', () => {
    const chips = resultItems({ collected: 13758, failed: 63, skipped: 0, elapsed_ms: 451979 })
    const by = Object.fromEntries(chips.map((c) => [c.key, c]))
    expect(by.collected.value).toBe('13,758')
    expect(by.collected.kind).toBe('normal')
    expect(by.failed.value).toBe('63')
    expect(by.failed.kind).toBe('warn')
    expect(by.skipped.kind).toBe('zero')
    expect(by.elapsed_ms.value).toBe('7分32秒')
  })

  it('cancelled=false 过滤，null/undefined 跳过', () => {
    expect(resultItems({ cancelled: false })).toHaveLength(0)
    expect(resultItems({ collected: null, skipped: undefined })).toHaveLength(0)
    expect(resultItems(null)).toHaveLength(0)
  })

  it('分别展示同一报告期的入库标的数和报告期变化', () => {
    for (const period of [{ report_period_advanced: false }, { no_new_report: true }]) {
      expect(resultItems({ collected: 348, latest_report_date: '2026-09-30', ...period }))
        .toContainEqual({ key: 'report_period_advanced', label: '报告期', value: '未推进', kind: 'normal' })
    }
  })

})

describe('taskFormat · 状态三态分离', () => {
  it('运行中/停止中优先于历史结果', () => {
    expect(statusMeta(task({ running: true })).label).toBe('运行中')
    expect(statusMeta(task({ running: true })).cls).toBe('st-running')
    expect(statusMeta(task({ running: true, cancel_requested: true })).label).toBe('停止中')
  })

  it('无历史显示暂无记录，保留失败与中断的原因', () => {
    expect(statusMeta(task(), null).label).toBe('暂无记录')
    expect(statusMeta(task(), hist({ status: 'failed', error: 'boom' })).label).toBe('失败')
    expect(statusMeta(task(), hist({ status: 'failed', error: 'boom' })).hint).toBe('boom')
    expect(statusMeta(task(), hist({ status: 'cancelled' })).label).toBe('已中断')
  })

  it('completed 但有失败项 → 部分失败（修复"失败 63 标成功"误导）', () => {
    const meta = statusMeta(task(), hist({ status: 'completed', result: { collected: 13758, failed: 63 } }))
    expect(meta.label).toBe('部分失败')
    expect(meta.cls).toBe('st-warn')
    expect(meta.hint).toContain('63')
  })

  it('completed 且无失败 → 成功；有中断计数 → 部分中断', () => {
    expect(statusMeta(task(), hist({ result: { collected: 10, failed: 0 } })).label).toBe('成功')
    expect(statusMeta(task(), hist({ result: { collected: 10, cancelled: 2 } })).label).toBe('部分中断')
  })

  it('历史条目单独判定（历史列表用），running 记录提示可能异常退出', () => {
    expect(historyStatusMeta(hist({ status: 'running' })).label).toBe('运行中')
    expect(historyStatusMeta(hist({ status: 'completed', result: { failed: 1 } })).label).toBe('部分失败')
  })

  it('整轮跳过和跳过部分标的分别展示', () => {
    const skipped = historyStatusMeta(hist({
      result: { skipped: true, reason: '等待通达信日线下载完成' },
    }))
    expect(skipped.label).toBe('已跳过')
    expect(skipped.hint).toBe('等待通达信日线下载完成')
    expect(historyStatusMeta(hist({
      status: 'skipped', result: { reason: '通达信未运行，未启动导入' },
    }))).toMatchObject({ label: '已跳过', hint: '通达信未运行，未启动导入' })
    expect(historyStatusMeta(hist({ result: { collected: 1, skipped: 1 } })).label).toBe('成功')
  })

  it('旧版宏观任务的负数采集结果不显示为成功', () => {
    const meta = historyStatusMeta(hist({
      task_key: 'macro',
      result: { cpi: -1, ppi: -1, pmi: -1, m2: -1, social_financing: -1, lpr: -1, bond_yield: -1 },
    }))
    expect(meta.label).toBe('失败')
    expect(meta.hint).toContain('7')
  })

  it('源端未就绪 → 已推迟（不是失败）', () => {
    const meta = historyStatusMeta(hist({
      status: 'postponed',
      error: '源端未就绪：抽样 200 只中 200 只无当天真实数据',
    }))
    expect(meta.label).toBe('已推迟')
    expect(meta.cls).toBe('st-warn')
    expect(meta.hint).toContain('源端未就绪')
  })
})

describe('taskFormat · 日志着色', () => {
  it('按关键词粗判级别，不改内容', () => {
    expect(logLineKind('采集失败 3 只')).toBe('error')
    expect(logLineKind('已请求中断')).toBe('warn')
    expect(logLineKind('采集完成，共 13758 条')).toBe('ok')
    expect(logLineKind('财经日历采集 10/38 天')).toBe('normal')
  })
})
