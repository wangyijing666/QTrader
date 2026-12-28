import { get, post, del } from './client'

/** 自选股列表（MySQL trade_watchlist，按加入顺序） */
export function getWatchlist() {
  return get<{ codes: string[] }>('/api/local/watchlist')
}

/** 加入自选（重复加入幂等），返回最新全量 codes */
export function addWatchlist(stockCode: string) {
  return post<{ codes: string[] }>('/api/local/watchlist', { stock_code: stockCode })
}

/** 批量合并导入（localStorage 一次性迁移用），返回最新全量 codes */
export function importWatchlist(codes: string[]) {
  return post<{ codes: string[] }>('/api/local/watchlist/import', { codes })
}

/** 移除自选（不存在幂等成功），返回最新全量 codes */
export function removeWatchlist(stockCode: string) {
  return del<{ codes: string[] }>('/api/local/watchlist', { stock_code: stockCode })
}
