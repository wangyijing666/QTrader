/**
 * memory API 单元测试（spec 43 §3.6）
 *
 * 页面测试把 `@/api/memory` 整体 mock，URL / 参数写错不会变红；
 * 本文件锁住路径、参数形状与薄壳透传。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const getMock = vi.fn()
const postMock = vi.fn()
const delMock = vi.fn()

vi.mock('./client', () => ({
  get: (...args: any[]) => getMock(...args),
  post: (...args: any[]) => postMock(...args),
  del: (...args: any[]) => delMock(...args),
}))

describe('Memory API（记忆知识库）', () => {
  beforeEach(() => {
    getMock.mockReset()
    postMock.mockReset()
    delMock.mockReset()
  })

  it('getKnowledge 请求 GET /api/local/memory 并透传分页参数', async () => {
    const { getKnowledge } = await import('@/api/memory')
    const payload = { total: 1, page: 1, page_size: 20, items: [] }
    getMock.mockResolvedValue({ code: 200, data: payload })

    const r = await getKnowledge({ kind: 'rule', page: 1, page_size: 20 })
    expect(getMock).toHaveBeenCalledWith('/api/local/memory', {
      kind: 'rule',
      page: 1,
      page_size: 20,
    })
    expect(r).toBe(payload)
  })

  it('searchKnowledge 请求 /search，参数为 q / top_k / stock_code', async () => {
    const { searchKnowledge } = await import('@/api/memory')
    getMock.mockResolvedValue({ code: 200, data: { items: [{ id: 1 }] } })

    const items = await searchKnowledge('仓位', 10, '600519.SH')
    expect(getMock).toHaveBeenCalledWith('/api/local/memory/search', {
      q: '仓位',
      top_k: 10,
      stock_code: '600519.SH',
    })
    expect(items).toHaveLength(1)
  })

  it('searchKnowledge 在 data 为 null 时返回空数组', async () => {
    const { searchKnowledge } = await import('@/api/memory')
    getMock.mockResolvedValue({ code: 200, data: null })
    await expect(searchKnowledge('x')).resolves.toEqual([])
  })

  it('deleteKnowledge 请求 DELETE /api/local/memory/<id>', async () => {
    const { deleteKnowledge } = await import('@/api/memory')
    delMock.mockResolvedValue({ code: 200 })

    await deleteKnowledge(7)
    expect(delMock).toHaveBeenCalledWith('/api/local/memory/7')
  })

  it('archiveMemory 请求 POST /archive?limit=N', async () => {
    const { archiveMemory } = await import('@/api/memory')
    postMock.mockResolvedValue({ code: 200, data: { archived: 2, embedded: 2 } })

    const r = await archiveMemory(3)
    expect(postMock).toHaveBeenCalledWith('/api/local/memory/archive?limit=3')
    expect(r).toEqual({ archived: 2, embedded: 2 })
  })
})
