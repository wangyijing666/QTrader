import axios from 'axios'
import type { ApiResponse } from '@/types'

// ── 超时分级策略（性能修复 #9） ──
export const TIMEOUT = {
  FAST: 5000,      // 快速 API（搜索、单股查询）
  NORMAL: 15000,   // 普通 API（默认）
  SLOW: 60000,     // 慢速 API（全市场扫描、图表数据）
  COLLECT: 300000, // 采集任务（宏数据、财务采集）
} as const

const client = axios.create({
  baseURL: '/',
  timeout: TIMEOUT.NORMAL,
  headers: { 'Content-Type': 'application/json' },
})

// 路由切换时取消旧页面的只读请求。QMT 无响应时，多个 6~15 秒请求会占满浏览器
// 对同一 origin 的连接池，连懒加载的新页面 chunk 都会排队；取消旧 GET 可立即释放连接。
const pendingReads = new Set<AbortController>()

export function abortPendingReads(): void {
  for (const controller of pendingReads) controller.abort()
  pendingReads.clear()
}

// 响应拦截器：统一取 data
client.interceptors.response.use(
  (resp) => resp,
  (error) => {
    if (!axios.isCancel(error)) console.error('API 请求失败:', error.message)
    return Promise.reject(error)
  },
)

/** 顶栏与启动自检跨页面存在，不随单个路由取消。 */
export async function getGlobal<T>(url: string, params?: Record<string, unknown>): Promise<ApiResponse<T>> {
  const resp = await client.get<ApiResponse<T>>(url, { params })
  return resp.data
}

/** 页面内 GET 请求 */
export async function get<T>(url: string, params?: Record<string, any>, timeout?: number): Promise<ApiResponse<T>> {
  const controller = new AbortController()
  pendingReads.add(controller)
  try {
    const resp = await client.get<ApiResponse<T>>(url, {
      params,
      signal: controller.signal,
      ...(timeout ? { timeout } : {}),
    })
    return resp.data
  } finally {
    pendingReads.delete(controller)
  }
}

/** 通用 POST 请求 */
export async function post<T>(url: string, data?: any, timeout?: number): Promise<ApiResponse<T>> {
  const resp = await client.post<ApiResponse<T>>(url, data, {
    ...(timeout ? { timeout } : {}),
  })
  return resp.data
}

/** 通用 PUT 请求 */
export async function put<T>(url: string, data?: any): Promise<ApiResponse<T>> {
  const resp = await client.put<ApiResponse<T>>(url, data)
  return resp.data
}

/** 通用 DELETE 请求 */
export async function del<T>(url: string, params?: Record<string, any>): Promise<ApiResponse<T>> {
  const resp = await client.delete<ApiResponse<T>>(url, { params })
  return resp.data
}

export default client
