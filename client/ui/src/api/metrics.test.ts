/**
 * metrics API 单元测试（spec 92 §2.8）
 *
 * 为什么要单独测这里：`MetricsPage.test.ts` 把 `@/api/metrics` 整个 mock 掉了，
 * 于是**请求路径与查询参数**没有任何用例覆盖——URL 或参数名写错，页面测试仍全绿。
 * 本文件锁住三件事：
 *   1. 路径 `/api/local/metrics/quantiles` / `/api/local/metrics/tokens`（前缀不是根 `/metrics`）；
 *   2. 参数形状 `{ metric, window }` / `{ window }`，`window` 缺省为 `all`；
 *   3. 薄壳透传：返回 `resp.data` 原样（含 `data` 为 `null` 的空态，不抛不加工）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const getMock = vi.fn()
const postMock = vi.fn()

vi.mock('./client', () => ({
  get: (...args: any[]) => getMock(...args),
  post: (...args: any[]) => postMock(...args),
}))

describe('Metrics API（指标看板）', () => {
  beforeEach(() => {
    getMock.mockReset()
    postMock.mockReset()
  })

  it('getMetricQuantiles 请求 GET /api/local/metrics/quantiles，带 metric + window', async () => {
    const { getMetricQuantiles } = await import('@/api/metrics')
    const payload = { metric: 'tool', p95: 3.02, note: null }
    getMock.mockResolvedValue({ code: 200, ok: true, data: payload })

    const r = await getMetricQuantiles('tool')
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/quantiles', {
      metric: 'tool',
      window: 'all',
    })
    // 薄壳：原样返回 data（不在前端重算分位、不改字段名）
    expect(r).toBe(payload)
  })

  it('getMetricQuantiles 支持显式 window（本期仅 all，非法值由后端 400 拒绝）', async () => {
    const { getMetricQuantiles } = await import('@/api/metrics')
    getMock.mockResolvedValue({ code: 200, ok: true, data: { metric: 'agent', p95: null } })

    await getMetricQuantiles('agent', 'all')
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/quantiles', {
      metric: 'agent',
      window: 'all',
    })
  })

  it('getTokenUsage 请求 GET /api/local/metrics/tokens（只有 window 参数）', async () => {
    const { getTokenUsage } = await import('@/api/metrics')
    const payload = {
      window: 'all',
      currency: 'USD',
      totals: { total_tokens: 15000, total_cost: 0.00654, pricing_missing_models: [] },
      models: [],
      note: null,
    }
    getMock.mockResolvedValue({ code: 200, ok: true, data: payload })

    const r = await getTokenUsage()
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/tokens', { window: 'all' })
    expect(r.totals.total_cost).toBe(0.00654)
  })

  it('data 为 null（空态 / 异常返回）时原样返回 null，不在 API 层抛异常', async () => {
    const { getMetricQuantiles, getTokenUsage } = await import('@/api/metrics')
    getMock.mockResolvedValue({ code: 200, ok: true, data: null })

    // 页面据此渲染骨架 + `--`（spec §2.8 空数据不崩），而非整页空白
    await expect(getMetricQuantiles('llm')).resolves.toBeNull()
    await expect(getTokenUsage()).resolves.toBeNull()
  })

  it('getTraceTree 请求 GET /api/local/metrics/trace/<id>/tree', async () => {
    const { getTraceTree } = await import('@/api/metrics')
    const payload = { trace_id: 'abc', event_count: 2, span_count: 3, truncated: false, root: null }
    getMock.mockResolvedValue({ code: 200, ok: true, data: payload })

    const r = await getTraceTree('abc')
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/trace/abc/tree')
    expect(r).toBe(payload)
  })

  it('getAttribution 请求 GET /api/local/metrics/attribution，带 window', async () => {
    const { getAttribution } = await import('@/api/metrics')
    const payload = { window: 'all', by_trace: [], by_tool: [], by_round: [], total_cost: 0 }
    getMock.mockResolvedValue({ code: 200, ok: true, data: payload })

    const r = await getAttribution('24h')
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/attribution', { window: '24h' })
    expect(r).toBe(payload)
  })

  it('getAlerts 请求 GET /api/local/metrics/alerts，带 window', async () => {
    const { getAlerts } = await import('@/api/metrics')
    const payload = { window: '24h', alerts: [], insufficient_data: true }
    getMock.mockResolvedValue({ code: 200, ok: true, data: payload })

    const r = await getAlerts('24h')
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/alerts', { window: '24h' })
    expect(r).toBe(payload)
  })

  it('getEval 请求 GET /api/local/metrics/eval', async () => {
    const { getEval } = await import('@/api/metrics')
    const payload = { available: true, pass_rate: 1.0, note: null }
    getMock.mockResolvedValue({ code: 200, ok: true, data: payload })

    const r = await getEval()
    expect(getMock).toHaveBeenCalledWith('/api/local/metrics/eval')
    expect(r).toBe(payload)
  })

  it('指定报告、报告页和历史试次分别保留原始标识', async () => {
    const { getEval, getEvalHistory, getEvalTrace } = await import('@/api/metrics')
    const file = 'outcome report.json'
    const payload = { report_file: file, trace_id: 'previous/attempt' }
    getMock.mockResolvedValue({ code: 200, data: payload })

    await expect(getEval(file)).resolves.toBe(payload)
    await expect(getEvalHistory(42)).resolves.toBe(payload)
    await expect(getEvalTrace(file, 'previous/attempt')).resolves.toBe(payload)
    expect(getMock.mock.calls).toEqual([
      ['/api/local/metrics/eval', { report_file: file }],
      ['/api/local/metrics/eval/history', { offset: 42 }],
      ['/api/local/metrics/eval/outcome%20report.json/trace/previous%2Fattempt'],
    ])
  })

  it('清除统计只提交统计操作，历史回查继续使用同一标识', async () => {
    const { resetMetricsDashboard, getTrace, getTraceReview } = await import('@/api/metrics')
    const dashboard = { dashboard_since: '2026-11-18T09:00:00+08:00' }
    const archived = { trace_id: 'previous/attempt', event_count: 1 }
    postMock.mockResolvedValue({ code: 200, data: dashboard })
    getMock.mockResolvedValue({ code: 200, data: archived })

    await expect(resetMetricsDashboard()).resolves.toBe(dashboard)
    await expect(getTrace('previous/attempt')).resolves.toBe(archived)
    await expect(getTraceReview('previous/attempt')).resolves.toBe(archived)
    expect(postMock.mock.calls).toEqual([['/api/local/metrics/reset']])
    expect(getMock.mock.calls).toEqual([
      ['/api/local/metrics/trace/previous%2Fattempt'],
      ['/api/local/metrics/trace/previous%2Fattempt/review'],
    ])
  })

  it('看板聚合、首字、趋势和最近对话使用同一个统计窗口', async () => {
    const { getOverview, getTtft, getTimeseries, getQuality, getConversations } = await import('@/api/metrics')
    const payload = { window: '7d', count: 0, note: null }
    getMock.mockResolvedValue({ code: 200, data: payload })

    const results = await Promise.all([
      getOverview('7d'), getTtft('7d'), getTimeseries('requests', '7d'), getQuality('7d'), getConversations('7d', 20),
    ])
    expect(results.every((result) => result === payload)).toBe(true)
    expect(getMock.mock.calls).toEqual([
      ['/api/local/metrics/overview', { window: '7d' }],
      ['/api/local/metrics/ttft', { window: '7d' }],
      ['/api/local/metrics/timeseries', { metric: 'requests', window: '7d' }],
      ['/api/local/metrics/quality', { window: '7d' }],
      ['/api/local/metrics/conversations', { window: '7d', limit: 20 }],
    ])
  })

  it('导出 getMetricQuantiles / getTokenUsage / getTraceTree / getAttribution / getAlerts / getEval', async () => {
    const api = await import('@/api/metrics')
    expect(typeof api.getMetricQuantiles).toBe('function')
    expect(typeof api.getTokenUsage).toBe('function')
    expect(typeof api.getTraceTree).toBe('function')
    expect(typeof api.getAttribution).toBe('function')
    expect(typeof api.getAlerts).toBe('function')
    expect(typeof api.getEval).toBe('function')
  })
})
