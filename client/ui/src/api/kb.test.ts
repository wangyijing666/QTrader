/**
 * 研报知识库 API 模块测试（spec 89 §2.7）
 *
 * 锁住三个端点的**路径与超时**：路径写错会 404，超时用默认 15s 会让
 * 「混合检索」在真机上必然超时（内含 1 次 embedding + 1 次重排）。
 *
 * 命名必须是 `*.test.ts`（vitest.config.ts 的 include 只收 `*.test.ts`；
 * 写成 `.spec.ts` 会静默不执行 = 假绿）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}))

vi.mock('@/api/client', () => ({
  get: mocks.get,
  post: mocks.post,
  TIMEOUT: { FAST: 5000, NORMAL: 15000, SLOW: 60000, COLLECT: 300000 },
}))

import { TIMEOUT } from '@/api/client'
import { getKbStats, reindexKb, searchKb } from '@/api/kb'

beforeEach(() => {
  mocks.get.mockReset()
  mocks.post.mockReset()
  mocks.get.mockResolvedValue({ code: 200, data: null })
  mocks.post.mockResolvedValue({ code: 200, data: null })
})

describe('kb api', () => {
  it('searchKb 请求 POST /api/local/kb/search，带 query/top_k/stock_code/date_from', async () => {
    await searchKb({ query: '茅台营收', top_k: 3, stock_code: '600519.SH',
                     date_from: '2026-01-01' })
    expect(mocks.post).toHaveBeenCalledWith(
      '/api/local/kb/search',
      { query: '茅台营收', top_k: 3, stock_code: '600519.SH', date_from: '2026-01-01' },
      TIMEOUT.SLOW,
    )
  })

  it('searchKb 用 SLOW 超时（内含 embedding + 重排，默认 15s 不够）', async () => {
    await searchKb({ query: 'x' })
    expect(mocks.post.mock.calls[0][2]).toBe(TIMEOUT.SLOW)
  })

  it('reindexKb 请求 POST /api/local/kb/reindex', async () => {
    await reindexKb({ source_types: ['report'], since: '2026-08-01' })
    expect(mocks.post).toHaveBeenCalledWith(
      '/api/local/kb/reindex',
      { source_types: ['report'], since: '2026-08-01' },
      TIMEOUT.SLOW,
    )
  })

  it('reindexKb 无参时发空对象（后端按全部类型处理）', async () => {
    await reindexKb()
    expect(mocks.post.mock.calls[0][1]).toEqual({})
  })

  it('getKbStats 请求 GET /api/local/kb/stats', async () => {
    await getKbStats()
    expect(mocks.get).toHaveBeenCalledWith('/api/local/kb/stats')
  })
})
