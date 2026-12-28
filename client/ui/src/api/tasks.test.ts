import { describe, it, expect, vi, beforeEach } from 'vitest'

const getMock = vi.fn()
const postMock = vi.fn()

vi.mock('./client', () => ({
  get: (...args: any[]) => getMock(...args),
  getGlobal: (...args: any[]) => getMock(...args),
  post: (...args: any[]) => postMock(...args),
}))

describe('Tasks API（定时任务中心）', () => {
  beforeEach(() => {
    getMock.mockReset()
    postMock.mockReset()
  })

  it('listTasks 请求 GET /api/local/tasks', async () => {
    const { listTasks } = await import('@/api/tasks')
    getMock.mockResolvedValue({ code: 200, data: { tasks: [] } })
    const r = await listTasks()
    expect(getMock).toHaveBeenCalledWith('/api/local/tasks')
    expect(r.data.tasks).toEqual([])
  })

  it('triggerTask 请求 POST /api/local/tasks/:key/trigger', async () => {
    const { triggerTask } = await import('@/api/tasks')
    postMock.mockResolvedValue({ code: 200, data: { triggered: true, key: 'kline' } })
    const r = await triggerTask('kline')
    expect(postMock).toHaveBeenCalledWith('/api/local/tasks/kline/trigger')
    expect(r.data).toEqual({ triggered: true, key: 'kline' })
  })

  it('stopTask 请求 POST /api/local/tasks/:key/stop', async () => {
    const { stopTask } = await import('@/api/tasks')
    postMock.mockResolvedValue({ code: 200, data: { stopped: true, key: 'kline' } })
    const r = await stopTask('kline')
    expect(postMock).toHaveBeenCalledWith('/api/local/tasks/kline/stop')
    expect(r.data).toEqual({ stopped: true, key: 'kline' })
  })

  it('getTaskHistory 请求 GET /api/local/tasks/history 并带过滤参数', async () => {
    const { getTaskHistory } = await import('@/api/tasks')
    getMock.mockResolvedValue({ code: 200, data: { history: [] } })
    await getTaskHistory('kline')
    expect(getMock).toHaveBeenCalledWith('/api/local/tasks/history', { key: 'kline', limit: 50 })
  })

  it('getDataGaps 请求 GET /api/local/tasks/gaps（数据补充告警，spec 46）', async () => {
    const { getDataGaps } = await import('@/api/tasks')
    const report = { checked_at: '2026-09-23 17:25:00', expected_date: '2026-09-23',
      has_gap: true, gap_count: 1, gaps: [], message: 'x' }
    getMock.mockResolvedValue({ code: 200, data: report })
    const r = await getDataGaps()
    expect(getMock).toHaveBeenCalledWith('/api/local/tasks/gaps')
    expect(r.data.has_gap).toBe(true)
  })

  it('getTaskInventory 请求 GET /api/local/tasks/inventory（数据完整性看板，spec 47）', async () => {
    const { getTaskInventory } = await import('@/api/tasks')
    const inv = { checked_at: '2026-09-23 18:10:00', expected_date: '2026-09-23',
      summary: { total: 7, fresh: 2, warn: 5, stale: 0, idle: 0, unknown: 0 }, tasks: [] }
    getMock.mockResolvedValue({ code: 200, data: inv })
    const r = await getTaskInventory()
    expect(getMock).toHaveBeenCalledWith('/api/local/tasks/inventory')
    expect(r.data.summary.fresh).toBe(2)
  })

  it('导出 listTasks / triggerTask / stopTask / getTaskHistory / getDataGaps / getTaskInventory', async () => {
    const api = await import('@/api/tasks')
    expect(typeof api.listTasks).toBe('function')
    expect(typeof api.triggerTask).toBe('function')
    expect(typeof api.stopTask).toBe('function')
    expect(typeof api.getTaskHistory).toBe('function')
    expect(typeof api.getDataGaps).toBe('function')
    expect(typeof api.getTaskInventory).toBe('function')
  })
})
