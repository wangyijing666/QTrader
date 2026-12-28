/**
 * useWatchlist - 自选股管理（MySQL `trade_watchlist`，跨页面/跨地址/跨浏览器共享）
 *
 * v2（2026-10）：从 localStorage 迁移到后端存储。旧方案按"协议+域名+端口"隔离，
 * 换端口访问（如 5173 → 5858）即"丢"自选；现统一存 MySQL，浏览器遗留列表在
 * 首次加载时自动合并导入并删除旧 key（幂等，可重放）。
 *
 * - 模块级共享同一份 codes ref：所有调用方看到同一列表（顺带修 H-frontend M11
 *   "各持独立 ref、靠手动 sync"的缺陷）
 * - 对外接口：codes / isWatched / toggle / add / remove / sync
 *   （写操作失败时保持后端真源并向调用方抛错，不再静默修改本地列表）
 */
import { ref, computed } from 'vue'
import {
  getWatchlist, addWatchlist, removeWatchlist, importWatchlist,
} from '@/api/watchlist'

const WATCHLIST_KEY = 'qtrader_watchlist'   // v1 遗留 key：仅用于一次性迁移

// ── 模块级共享状态（单例） ──
const codes = ref<string[]>([])
let loadPromise: Promise<void> | null = null

function loadLegacy(): string[] {
  try {
    const raw = localStorage.getItem(WATCHLIST_KEY)
    const arr = raw ? JSON.parse(raw) : []
    return Array.isArray(arr) ? arr.filter((c: unknown) => typeof c === 'string') : []
  } catch { return [] }
}

function mergeUnique(a: string[], b: string[]): string[] {
  return [...new Set([...a, ...b])]
}

/** 首次调用时从后端加载 + 迁移浏览器遗留列表；失败不缓存 Promise（下次重试） */
function ensureLoaded(): Promise<void> {
  if (loadPromise) return loadPromise
  loadPromise = (async () => {
    let serverCodes: string[] | null = null
    try {
      const r = await getWatchlist()
      if (r.code === 200 && Array.isArray(r.data?.codes)) serverCodes = r.data.codes
    } catch { /* 后端不可用 → 保持空列表，下次进入页面重试 */ }
    if (serverCodes === null) { loadPromise = null; return }

    const legacy = loadLegacy()
    if (legacy.length) {
      try {
        const r2 = await importWatchlist(legacy)
        codes.value = (r2.code === 200 && Array.isArray(r2.data?.codes))
          ? r2.data.codes : mergeUnique(serverCodes, legacy)
        localStorage.removeItem(WATCHLIST_KEY)   // 迁移完成，清理旧 key
      } catch {
        codes.value = serverCodes                // 导入失败先用服务端的，旧 key 留待重试
      }
    } else {
      codes.value = serverCodes
    }
  })()
  return loadPromise
}

/**
 * 获取自选股管理能力（模块级单例状态）
 * - codes / count：响应式读取（首次访问自动从后端加载）
 * - ready：首载完成 Promise（需要 codes 就绪后再拉行情/分时的调用方 await 它）
 * - isWatched(code)：判断某代码是否在自选
 * - toggle(code)：加入/移除（async）
 * - add(code) / remove(code)：单向操作（async）
 * - sync()：从后端重新拉取（切回页面时调用）
 */
export function useWatchlist() {
  void ensureLoaded()

  const count = computed(() => codes.value.length)

  function isWatched(code: string): boolean {
    return codes.value.includes(code)
  }

  async function add(code: string) {
    const c = (code || '').trim().toUpperCase()
    if (!c || codes.value.includes(c)) return
    const r = await addWatchlist(c)
    if (r.code !== 200 || !Array.isArray(r.data?.codes)) {
      throw new Error(r.msg || '加入自选失败')
    }
    codes.value = r.data.codes
  }

  async function remove(code: string) {
    const c = (code || '').trim().toUpperCase()
    const r = await removeWatchlist(c)
    if (r.code !== 200 || !Array.isArray(r.data?.codes)) {
      throw new Error(r.msg || '移除自选失败')
    }
    codes.value = r.data.codes
  }

  async function toggle(code: string): Promise<boolean> {
    if (isWatched(code)) { await remove(code); return false }
    await add(code); return true
  }

  async function sync() {
    loadPromise = null
    await ensureLoaded()
  }

  return {
    codes,
    count,
    ready: ensureLoaded(),
    isWatched,
    add,
    remove,
    toggle,
    sync,
  }
}
