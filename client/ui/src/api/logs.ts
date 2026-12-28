import { get } from './client'

export interface LogResult {
  lines: string[]
  next: number
  total: number
}

export async function fetchLogs(params: {
  after?: number
  level?: string
  keyword?: string
  limit?: number
} = {}): Promise<LogResult> {
  const resp = await get<LogResult>('/api/local/logs', params)
  return resp.data
}
