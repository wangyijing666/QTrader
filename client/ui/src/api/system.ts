import client, { get, post } from './client'
import type { ApiResponse } from '@/types'

/** 数据源降级状态（spec 95 §2.5） */
export interface DataSourceStatus {
  /** 当前数据源名，如 qmt_shared（心跳未跑过时可能为空串） */
  source: string
  connected: boolean
  /** true = 用户手动停用了 QMT，后台不会发起任何 QMT 请求 */
  disabled: boolean
  /** true = 数据源不可用，实时行情/账户不可用（历史数据可能仍可走 MySQL 兜底） */
  degraded: boolean
  reason: string
  checked_at: string
  fallbacks?: {
    tdx?: {
      enabled: boolean
      available: boolean
      detail_deferred: boolean
    }
  }
}

/**
 * 服务健康（GET /api/health）
 *
 * 注意：该端点是**扁平结构**（`{status, python, data_source}`），**不是**
 * `{code, data}` 信封，故不能走 `get<T>()`（它取 `resp.data`）。
 * 且 `status` 语义是「**服务本身**是否健康」——数据源断开时它仍是 `ok`，
 * 降级信息只体现在 `data_source.degraded`。
 */
export interface ServiceHealth {
  status: string
  python: string
  data_source: DataSourceStatus
}

export async function getHealth(): Promise<ServiceHealth> {
  const resp = await client.get<ServiceHealth>('/api/health')
  return resp.data
}

/** 单个体检项（spec 53） */
export interface SystemHealthItem {
  item: string
  label: string
  /** ok | warn | error | unknown */
  status: string
  value: string | null
  detail: string | null
}

/** 系统体检报告（GET /api/local/system/health） */
export interface SystemHealthReport {
  checked_at: string
  overall: string
  summary: Record<string, number>
  items: SystemHealthItem[]
}

/** 组件体检：MySQL/QMT/数据源/调度器/数据新鲜度/告警/LLM/日志/WS */
export function getSystemHealth(): Promise<ApiResponse<SystemHealthReport>> {
  return get<SystemHealthReport>('/api/local/system/health')
}

/** 体检并把异常项经告警路由推送（无异常时不推送） */
export function notifySystemHealth(): Promise<ApiResponse<{
  checked: number
  overall: string
  notified: boolean
  error_items: string[]
}>> {
  return post<{ checked: number; overall: string; notified: boolean; error_items: string[] }>(
    '/api/local/system/health/notify',
  )
}
