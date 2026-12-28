import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  batchDeleteSessions, chatStream, clearAllSessions, fetchSessionMessages, fetchSessions,
  renameSession, requestTurnCancellation,
} from './chat'

const fetchMock = vi.fn<typeof fetch>()

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
}

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => vi.unstubAllGlobals())

describe('聊天与证据归属的 HTTP 契约', () => {
  it('续答只发送指定会话和澄清标识，保留真实 SSE 响应和取消信号', async () => {
    const { signal } = new AbortController()
    const wire = new Response('event: done\ndata: {"reason":"stop"}\n\n', {
      headers: { 'Content-Type': 'text/event-stream' },
    })
    fetchMock.mockResolvedValue(wire)

    await expect(chatStream('600519', 'session-value', signal, 'clarification-value')).resolves.toBe(wire)
    expect(fetchMock.mock.calls).toEqual([['/api/agent/chat-stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{32}$/) },
      body: JSON.stringify({ message: '600519', session_id: 'session-value', clarification_id: 'clarification-value' }),
      signal,
    }]])
  })

  it('新图以原文件随消息发送；历史图只传所属会话与原消息引用', async () => {
    const file = new File(['original'], '表头.png', { type: 'image/png' })
    fetchMock.mockResolvedValue(new Response())
    await chatStream('读图', 'current', undefined, undefined, [file])
    const upload = fetchMock.mock.calls[0][1]!
    const fields = upload.body as FormData
    expect(fields.get('attachment')).toBe(file)
    expect(fields.get('message')).toBe('读图')
    expect(fields.get('session_id')).toBe('current')
    expect(new Headers(upload.headers).has('Content-Type')).toBe(false)

    const image = { session_id: 'current', source_trace_id: 'origin', filename: '表头.png',
      media_type: 'image/png', size_bytes: 8, sha256: 'a'.repeat(64) }
    await chatStream('再看一遍', 'current', undefined, undefined, [image])
    expect(JSON.parse(fetchMock.mock.calls[1][1]!.body as string)).toEqual({
      message: '再看一遍', session_id: 'current', image_refs: [{ source_trace_id: 'origin', image_index: 1 }],
    })
  })

  it('新图和历史图混排保留提交顺序', async () => {
    const a = new File(['a'], '相同.png', { type: 'image/png' })
    const b = new File(['b'], '相同.png', { type: 'image/png' })
    const previous = { session_id: 'current', source_trace_id: 'prior', image_index: 3, filename: '上轮.png',
      media_type: 'image/png', size_bytes: 1, sha256: 'a'.repeat(64) }
    fetchMock.mockResolvedValue(new Response())
    await chatStream('对照三张', 'current', undefined, undefined, [a, previous, b])
    const fields = fetchMock.mock.calls[0][1]!.body as FormData
    expect(fields.getAll('attachment')).toEqual([a, b])
    expect(JSON.parse(fields.get('image_refs') as string)).toEqual([null, { source_trace_id: 'prior', image_index: 3 }, null])
  })

  it('连接丢失后重连复用同一请求标识', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('连接中断')).mockResolvedValueOnce(new Response())
    await chatStream('核对行情')
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(fetchMock.mock.calls[0][1]).toBe(fetchMock.mock.calls[1][1])
  })

  it('停止发送回合身份并交回服务端实际结果', async () => {
    const response = new Response(null, { status: 409 })
    fetchMock.mockResolvedValue(response)

    await expect(requestTurnCancellation('session-value', 'trace-value')).resolves.toBe(response)
    expect(fetchMock).toHaveBeenCalledWith('/api/agent/turns/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: 'session-value', trace_id: 'trace-value' }),
    })
  })

  it('历史会话保留回复的执行标识和待续答项', async () => {
    const sessions = { code: 200, data: [{ key: 'session-value', title: '复合任务' }] }
    const history = {
      code: 200,
      data: [{ role: 'assistant', content: '需补标的', trace_id: 'first-turn' }],
      clarifications: [{ id: 'pending-item', origin_trace_id: 'first-turn', task_id: 2 }],
    }
    fetchMock.mockResolvedValueOnce(jsonResponse(sessions)).mockResolvedValueOnce(jsonResponse(history))

    await expect(fetchSessions()).resolves.toEqual(sessions)
    await expect(fetchSessionMessages('session-value')).resolves.toEqual(history)
    expect(fetchMock.mock.calls).toEqual([
      ['/api/agent/sessions'],
      ['/api/agent/sessions/session-value/messages'],
    ])
  })

  it('会话管理仅使用会话接口，批量删除的失败保留原状态码', async () => {
    const ok = { code: 200, data: null }
    fetchMock
      .mockResolvedValueOnce(jsonResponse(ok))
      .mockResolvedValueOnce(jsonResponse(ok))
      .mockResolvedValueOnce(jsonResponse({ code: 409, data: null }))
      .mockResolvedValueOnce(jsonResponse(ok))

    await expect(renameSession('first', '新标题')).resolves.toEqual(ok)
    await expect(batchDeleteSessions(['first', 'busy'])).resolves.toMatchObject({
      code: 409, data: null, deletedKeys: ['first'], failedKeys: ['busy'],
    })
    await expect(clearAllSessions()).resolves.toEqual(ok)
    await expect(batchDeleteSessions([])).resolves.toEqual(ok)
    expect(fetchMock.mock.calls).toEqual([
      ['/api/agent/sessions/first/title', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"title":"新标题"}',
      }],
      ['/api/agent/sessions/first', { method: 'DELETE' }],
      ['/api/agent/sessions/busy', { method: 'DELETE' }],
      ['/api/agent/sessions/clear', { method: 'POST' }],
    ])
  })
  it('整批等待所有响应，网络中断也保留已确认的处理结果', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('断开'))
      .mockResolvedValueOnce(jsonResponse({ code: 200, data: null }))
    await expect(batchDeleteSessions(['lost', 'done'])).resolves.toMatchObject({
      code: 503, deletedKeys: ['done'], failedKeys: ['lost'],
    })
  })
})
