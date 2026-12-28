import { get, getGlobal, post } from './client'
import type { RotationGroup, RotationMetric } from './sectorRotation'
import type { ApiResponse, CollectionScope, CollectionStatus, DataGapReport, DataInventory, TaskHistoryItem, TaskItem } from '@/types'

/** 全部定时任务清单（含实时状态，spec 17） */
export function listTasks(): Promise<ApiResponse<{ tasks: TaskItem[] }>> {
  return get<{ tasks: TaskItem[] }>('/api/local/tasks')
}

/** 只读取一个后台任务的状态和实时进度。 */
export function getTaskState(key: string): Promise<ApiResponse<TaskItem>> {
  return get<TaskItem>(`/api/local/tasks/${key}`)
}

/** 任务执行历史（按 id 倒序，可按任务过滤；含开始/结束时间与状态） */
export function getTaskHistory(key?: string, limit = 50): Promise<ApiResponse<{ history: TaskHistoryItem[] }>> {
  return get<{ history: TaskHistoryItem[] }>('/api/local/tasks/history', { key, limit })
}

/** 总览读取实时状态和最新终态，不重复查库存。 */
export function getCollectionStatus(): Promise<ApiResponse<{ tasks: CollectionStatus[] }>> {
  return get<{ tasks: CollectionStatus[] }>('/api/local/tasks/collection-status')
}

/** 手动触发指定任务（后台执行，立即返回；同 key 运行中返回 triggered=false） */
export function triggerTask(
  key: string, params?: { mode: 'daily'; gap_month?: string } | { target_date: string } | { start_date: string }
    | { scope: CollectionScope } | { month?: string; target_date?: string; group?: RotationGroup; metric?: RotationMetric },
): Promise<ApiResponse<{ triggered: boolean; key: string; reason?: string }>> {
  const url = `/api/local/tasks/${key}/trigger`
  return params ? post(url, params) : post(url)
}

/** 请求停止正在运行的任务（采集器在下一批/下一只提前退出） */
export function stopTask(key: string): Promise<ApiResponse<{ stopped: boolean; key: string; reason?: string }>> {
  return post<{ stopped: boolean; key: string; reason?: string }>(`/api/local/tasks/${key}/stop`)
}

/** 数据缺口自检报告（数据补充告警，spec 46）：软件重启后告知手动补充 */
export function getDataGaps(): Promise<ApiResponse<DataGapReport>> {
  return getGlobal<DataGapReport>('/api/local/tasks/gaps')
}

/** 数据完整性看板（spec 47）：7 张采集表的清单与新鲜度矩阵 */
export function getTaskInventory(): Promise<ApiResponse<DataInventory>> {
  return get<DataInventory>('/api/local/tasks/inventory')
}
