/**
 * 研报知识库 RAG API（spec 89 §2.7）
 *
 *   POST /api/local/kb/search   混合检索（BM25 + 向量 + RRF + 重排）
 *   POST /api/local/kb/reindex  重建索引（后台线程，立即返回 run_id）
 *   GET  /api/local/kb/stats    索引统计 + last_run（前端轮询用）
 *
 * 注意 `search` 的 HTTP 400（query 为空）由后端返回，前端应先做空值校验，
 * 避免把 400 当异常抛到控制台。
 */
import { TIMEOUT, get, post } from '@/api/client'

/** 引用溯源信息（`type` 对应后端 `source_type`） */
export interface KbSource {
  type: string | null
  stock_code: string | null
  title: string | null
  url: string | null
  published_at: string | null
}

/** 单条检索命中 */
export interface KbItem {
  chunk_id: number
  text: string
  score: number
  rerank_score: number
  breadcrumb: string
  source: KbSource
}

/** 拒答子块（spec 90 §2.4）：能说清"放宽做了什么、为什么还是拒答" */
export interface KbAbstainTrace {
  t_low: number
  t_floor: number
  relax_rounds_used: number
  attempts: { strategy: string; query: string; min_score?: number; top1: number | null }[]
  missing_score?: boolean
  score_scale_warning?: boolean
  scale_mismatch?: boolean
}

/** 本次检索实际走的路径（面试可解释性的关键：九个字段一个不少） */
export interface KbTrace {
  bm25_n: number
  vector_n: number
  fused_n: number
  reranked_n: number
  provider: string
  reranker: string
  bm25_mode: string
  embedding_degraded: boolean
  abstain?: KbAbstainTrace
}

export interface KbSearchResult {
  ok: boolean
  verdict: 'answer' | 'abstain'
  items: KbItem[]
  trace: KbTrace
  /** `ok=false` 时的失败原因（链路故障，**不是**拒答 —— spec 90 §2.5） */
  error?: string
  note?: string
  /** `reason` 闭集由后端 `abstention.REASONS` 定义（spec 90 §2.4） */
  reason?: 'empty_results' | 'below_low' | 'below_floor' | 'config_disabled'
  best_score?: number | null
  /** 本结果是否经历过放宽重检 */
  relaxed?: boolean
  score_scale_warning?: boolean
}

export interface KbLastRun {
  run_id: number
  status: 'running' | 'finished' | 'failed'
  started_at: string | null
  finished_at: string | null
  docs: number
  chunks: number
  embedded: number
  skipped: number
  note: string
}

export interface KbStats {
  docs: number
  chunks: number
  embedded: number
  last_run: KbLastRun | null
}

export interface KbSearchParams {
  query: string
  top_k?: number
  stock_code?: string
  date_from?: string
}

/** 混合检索；空 query 直接返回结构化结果，不发请求（避免必然的 400） */
export async function searchKb(params: KbSearchParams) {
  return post<KbSearchResult>('/api/local/kb/search', params, TIMEOUT.SLOW)
}

/** 重建索引：后台线程执行，请求立即返回 run_id */
export async function reindexKb(payload: { source_types?: string[]; since?: string } = {}) {
  return post<{ run_id: number }>('/api/local/kb/reindex', payload, TIMEOUT.SLOW)
}

/** 索引统计（轮询 last_run.status 直到不是 running） */
export async function getKbStats() {
  return get<KbStats>('/api/local/kb/stats')
}
