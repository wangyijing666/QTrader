import type { ApiResponse, SessionSummary, MessageItem, ClarifyRequest, ChatImageReceipt } from '@/types'

const CHAT_URL = '/api/agent/chat-stream'

/** SSE 流式聊天：使用原生 fetch，返回 Response 用于流式读取 */
export async function chatStream(message: string, sessionId?: string, signal?: AbortSignal,
  clarificationId?: string, images: (File | ChatImageReceipt)[] = []): Promise<Response> {
  const headers: Record<string, string> = { 'Idempotency-Key': crypto.randomUUID().replace(/-/g, '') }
  const slots = images.map(image => image instanceof File ? null
    : { source_trace_id: image.source_trace_id, image_index: image.image_index ?? 1 })
  let body: FormData | string
  if (images.some(image => image instanceof File)) {
    body = new FormData()
    for (const image of images) {
      if (image instanceof File) body.append('attachment', image)
    }
    if (slots.some(slot => slot !== null)) body.set('image_refs', JSON.stringify(slots))
    body.set('message', message)
    if (sessionId) body.set('session_id', sessionId)
  } else {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify({ message, session_id: sessionId, clarification_id: clarificationId,
      image_refs: slots.length ? slots : undefined })
  }
  const options: RequestInit = { method: 'POST', headers, body, signal }
  try {
    return await fetch(CHAT_URL, options)
  } catch (error) {
    if (signal?.aborted || !(error instanceof TypeError)) throw error
    return fetch(CHAT_URL, options)
  }
}

/** 请求后端停止本轮，最终结果由 SSE 回传。 */
export function requestTurnCancellation(sessionId: string, traceId: string): Promise<Response> {
  return fetch('/api/agent/turns/cancel', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: sessionId, trace_id: traceId }),
  })
}

/** 获取会话列表 */
export function fetchSessions(): Promise<ApiResponse<SessionSummary[]>> {
  return fetch('/api/agent/sessions').then(r => r.json())
}

/** 删除会话 */
export function deleteSession(sessionId: string): Promise<ApiResponse<null>> {
  return fetch(`/api/agent/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' }).then(r => r.json())
}

/** 重命名会话 */
export function renameSession(sessionId: string, title: string): Promise<ApiResponse<null>> {
  return fetch(`/api/agent/sessions/${encodeURIComponent(sessionId)}/title`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  }).then(r => r.json())
}

/** 获取会话消息列表 */
export function fetchSessionMessages(sessionId: string): Promise<ApiResponse<MessageItem[]> & { clarifications?: ClarifyRequest[] }> {
  return fetch(`/api/agent/sessions/${encodeURIComponent(sessionId)}/messages`).then(r => r.json())
}

/** 清空所有会话 */
export function clearAllSessions(): Promise<ApiResponse<null> & { deletedKeys?: string[]; failedCount?: number }> {
  return fetch('/api/agent/sessions/clear', { method: 'POST' }).then(r => r.json())
}

/** 等待所有删除回执。连接中断时结果未知，不自动重试。 */
export async function batchDeleteSessions(sessionIds: string[]): Promise<ApiResponse<null> & {
  deletedKeys?: string[]
  failedKeys?: string[]
}> {
  const results = await Promise.allSettled(sessionIds.map(deleteSession))
  const deletedKeys: string[] = []
  const failedKeys: string[] = []
  let failure: ApiResponse<null> | undefined
  results.forEach((result, index) => {
    if (result.status === 'fulfilled' && result.value.code === 200) {
      deletedKeys.push(sessionIds[index])
      return
    }
    failedKeys.push(sessionIds[index])
    failure ??= result.status === 'fulfilled'
      ? result.value
      : { code: 503, data: null, error: '连接中断，删除结果待核实，请刷新会话列表。' }
  })
  return failure ? { ...failure, deletedKeys, failedKeys } : { code: 200, data: null }
}
