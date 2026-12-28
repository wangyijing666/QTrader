import { describe, it, expect, vi, beforeEach } from 'vitest'

const getMock = vi.fn()

vi.mock('./client', () => ({
  default: { get: (...args: any[]) => getMock(...args) },
}))

describe('Patterns API（形态选股雷达）', () => {
  beforeEach(() => {
    getMock.mockReset()
  })

  it('fetchPatterns 请求 GET /api/local/market/patterns（默认无参，30s 超时）', async () => {
    const { fetchPatterns } = await import('@/api/patterns')
    getMock.mockResolvedValue({
      data: { code: 200, data: { date: '2026-08-11', total: 1, scanned: 10, patterns: [] } },
    })
    const r = await fetchPatterns()
    expect(getMock).toHaveBeenCalledWith('/api/local/market/patterns', {
      params: { date: undefined, refresh: undefined },
      timeout: 30000,
    })
    expect(r.data.scanned).toBe(10)
  })

  it('fetchPatterns 带 date 与 refresh 参数', async () => {
    const { fetchPatterns } = await import('@/api/patterns')
    getMock.mockResolvedValue({ data: { code: 200, data: { patterns: [] } } })
    await fetchPatterns('2026-08-10', true)
    expect(getMock).toHaveBeenCalledWith('/api/local/market/patterns', {
      params: { date: '2026-08-10', refresh: 1 },
      timeout: 30000,
    })
  })

  it('fetchPatternDetail 请求 GET /api/local/market/patterns/:func', async () => {
    const { fetchPatternDetail } = await import('@/api/patterns')
    getMock.mockResolvedValue({
      data: { code: 200, data: { func: 'CDLENGULFING', total: 0, items: [] } },
    })
    const r = await fetchPatternDetail('CDLENGULFING', '2026-08-10', true)
    expect(getMock).toHaveBeenCalledWith('/api/local/market/patterns/CDLENGULFING', {
      params: { date: '2026-08-10', refresh: 1 },
      timeout: 30000,
    })
    expect(r.data.func).toBe('CDLENGULFING')
  })

  it('导出 fetchPatterns / fetchPatternDetail', async () => {
    const api = await import('@/api/patterns')
    expect(typeof api.fetchPatterns).toBe('function')
    expect(typeof api.fetchPatternDetail).toBe('function')
  })
})
