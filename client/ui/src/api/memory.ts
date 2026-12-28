/**
 * Agent 记忆知识库 API（spec 43 §3.6）
 *
 *   GET    /api/local/memory?kind=&stock_code=&page=&page_size=
 *   GET    /api/local/memory/search?q=&top_k=&stock_code=
 *   DELETE /api/local/memory/<id>
 *   POST   /api/local/memory/archive?limit=
 *
 * 与 `api/kb.ts` 的区别：这里检索的是**用户自己的**历史结论与规则；
 * `api/kb.ts` 检索的是外部研报与资讯。
 */
import { del, get, post } from '@/api/client'

/** 知识类型闭集（后端非法值归 summary） */
export type KnowledgeKind = 'insight' | 'rule' | 'lesson' | 'summary'

export interface KnowledgeItem {
  id: number
  kind: KnowledgeKind
  content: string
  stock_code: string | null
  tags: string
  source: string
  source_session: string
  created_at: string | null
  expires_at?: string | null
  fact_scope?: string
}

export interface KnowledgeList {
  total: number
  page: number
  page_size: number
  items: KnowledgeItem[]
}

export interface ArchiveResult {
  archived: number
  embedded: number
  purged?: number
}

export async function getKnowledge(params: {
  kind?: string
  stock_code?: string
  page?: number
  page_size?: number
} = {}): Promise<KnowledgeList> {
  const resp = await get<KnowledgeList>('/api/local/memory', params)
  return resp.data
}

export async function searchKnowledge(
  q: string,
  topK = 20,
  stockCode = '',
): Promise<KnowledgeItem[]> {
  const resp = await get<{ items: KnowledgeItem[] }>('/api/local/memory/search', {
    q,
    top_k: topK,
    stock_code: stockCode,
  })
  return resp.data?.items ?? []
}

export async function deleteKnowledge(id: number): Promise<void> {
  await del(`/api/local/memory/${id}`)
}

export async function archiveMemory(limit = 1): Promise<ArchiveResult> {
  const resp = await post<ArchiveResult>(`/api/local/memory/archive?limit=${limit}`)
  return resp.data
}
