import type { DataInventoryTask } from '@/types'

/** 只列已能从现有数据库存查询的采集项。 */
export const datasets = [
  { key: 'tdx_import', label: '日 K', dateLabel: '最新交易日' },
  { key: 'financial', label: '财务', dateLabel: '最新报告期' },
  { key: 'news', label: '新闻', dateLabel: '最新发布日期' },
  { key: 'macro', label: '宏观', dateLabel: '最新指标日期' },
  { key: 'report', label: '研报', dateLabel: '最新评级发布日期' },
  { key: 'calendar', label: '财经日历', dateLabel: '最远事件日' },
  { key: 'catalyst', label: '催化剂', dateLabel: '最远事件日' },
] as const

export type Dataset = (typeof datasets)[number]

export function pendingCollectionDate(row?: DataInventoryTask): string | null {
  if (!row || row.error || !['warn', 'stale'].includes(row.fresh)) return null
  return row.expected_date
}

export function dataDate(row?: DataInventoryTask): string {
  return row?.data_max_period || row?.data_max_date || '—'
}

export function rowCount(row?: DataInventoryTask): string {
  if (row?.row_count == null) return '—'
  return `${row.row_count_estimated ? '≈' : ''}${row.row_count.toLocaleString('zh-CN')}`
}
