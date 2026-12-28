/**
 * useWatchlist 测试（v2：localStorage → MySQL 迁移）
 *
 * 覆盖：后端首载 / 遗留列表自动合并导入并清理旧 key / add-remove 走后端 /
 * 后端失败不修改本地状态 / 模块级单例共享。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const api = vi.hoisted(() => ({
  getWatchlist: vi.fn(),
  addWatchlist: vi.fn(),
  removeWatchlist: vi.fn(),
  importWatchlist: vi.fn(),
}))
vi.mock('@/api/watchlist', () => api)

// 模块级单例状态：每个用例 resetModules 后动态导入，保证互不污染
let useWatchlist: typeof import('../useWatchlist').useWatchlist

describe('useWatchlist（MySQL 后端存储）', () => {
  beforeEach(async () => {
    vi.resetModules()
    vi.clearAllMocks()
    localStorage.clear()
    api.getWatchlist.mockResolvedValue({ code: 200, data: { codes: [] } })
    api.addWatchlist.mockImplementation((c: string) =>
      Promise.resolve({ code: 200, data: { codes: [c] } }))
    api.removeWatchlist.mockResolvedValue({ code: 200, data: { codes: [] } })
    api.importWatchlist.mockImplementation((cs: string[]) =>
      Promise.resolve({ code: 200, data: { codes: cs } }))
    ;({ useWatchlist } = await import('../useWatchlist'))
  })

  it('首次加载从后端读取', async () => {
    api.getWatchlist.mockResolvedValue({ code: 200, data: { codes: ['600519.SH'] } })
    const wl = useWatchlist()
    await wl.ready
    expect(wl.codes.value).toEqual(['600519.SH'])
    expect(wl.isWatched('600519.SH')).toBe(true)
    expect(wl.isWatched('000850.SZ')).toBe(false)
  })

  it('localStorage 遗留列表自动合并导入并清理旧 key（一次性迁移）', async () => {
    localStorage.setItem('qtrader_watchlist', JSON.stringify(['000850.SZ']))
    api.getWatchlist.mockResolvedValue({ code: 200, data: { codes: ['600519.SH'] } })
    // 后端 /import 返回合并后全量（600519 已在库 + 导入 000850）
    api.importWatchlist.mockResolvedValue({
      code: 200, data: { codes: ['600519.SH', '000850.SZ'] },
    })
    const wl = useWatchlist()
    await wl.ready
    expect(api.importWatchlist).toHaveBeenCalledWith(['000850.SZ'])
    expect(wl.codes.value).toEqual(['600519.SH', '000850.SZ'])
    expect(localStorage.getItem('qtrader_watchlist')).toBeNull()
  })

  it('后端不可用时保持空列表且不抛错（下次重试）', async () => {
    api.getWatchlist.mockRejectedValue(new Error('down'))
    const wl = useWatchlist()
    await wl.ready
    expect(wl.codes.value).toEqual([])
  })

  it('add 调后端并以返回的全量列表为准', async () => {
    const wl = useWatchlist()
    await wl.ready
    await wl.add('600519.SH')
    expect(api.addWatchlist).toHaveBeenCalledWith('600519.SH')
    expect(wl.codes.value).toEqual(['600519.SH'])
  })

  it('remove 调后端并以返回的全量列表为准', async () => {
    api.getWatchlist.mockResolvedValue({
      code: 200, data: { codes: ['600519.SH', '000850.SZ'] },
    })
    const wl = useWatchlist()
    await wl.ready
    api.removeWatchlist.mockResolvedValue({ code: 200, data: { codes: ['000850.SZ'] } })
    await wl.remove('600519.SH')
    expect(wl.codes.value).toEqual(['000850.SZ'])
  })

  it('toggle 已加→移除返回 false，未加→加入返回 true', async () => {
    api.getWatchlist.mockResolvedValue({ code: 200, data: { codes: ['600519.SH'] } })
    const wl = useWatchlist()
    await wl.ready
    expect(wl.isWatched('600519.SH')).toBe(true)
    api.removeWatchlist.mockResolvedValue({ code: 200, data: { codes: [] } })
    expect(await wl.toggle('600519.SH')).toBe(false)   // 已加 → 移除
    expect(api.removeWatchlist).toHaveBeenCalledWith('600519.SH')
    api.addWatchlist.mockResolvedValue({ code: 200, data: { codes: ['600519.SH'] } })
    expect(await wl.toggle('600519.SH')).toBe(true)    // 未加 → 加入
    expect(api.addWatchlist).toHaveBeenCalledWith('600519.SH')
  })

  it('后端失败时不修改本地状态，并向调用方抛错', async () => {
    const wl = useWatchlist()
    await wl.ready
    api.addWatchlist.mockRejectedValue(new Error('down'))
    await expect(wl.add('600519.SH')).rejects.toThrow('down')
    expect(wl.codes.value).toEqual([])
  })

  it('模块级共享：两次 useWatchlist 是同一份状态', async () => {
    const a = useWatchlist()
    const b = useWatchlist()
    await a.ready
    expect(b.codes).toBe(a.codes)
  })
})
