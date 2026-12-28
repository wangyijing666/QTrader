import { AxiosError, CanceledError } from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const requests = vi.hoisted(() => ({
  evidenceGet: vi.fn(),
  get: vi.fn(),
  put: vi.fn(),
}))

vi.mock('./client', () => ({
  default: { get: requests.evidenceGet },
  get: requests.get,
  put: requests.put,
}))

import {
  executionError, executionMissing, getExecution, getExecutionEvents, getExecutionPayload,
  getExecutionClarifications, getExecutionSpans, getObservabilityStatus, listExecutions, updateObservability,
} from './observability'

const base = '/api/local/observability/executions'

function observedError(status: number, msg?: string): AxiosError {
  return Object.assign(new AxiosError('执行证据读取失败'), {
    response: { status, data: { code: status, msg } },
  })
}

beforeEach(() => {
  vi.resetAllMocks()
})

describe('执行证据 API', () => {
  it('按任务历史和游标读取摘要并传递取消信号', async () => {
    const { signal } = new AbortController()
    const filters = { task_run_id: 217, status: 'cancelled', cursor: 'page-key', limit: 10 }
    const result = { items: [{ trace_id: 'a11', status: 'cancelled' }], next_cursor: null }
    requests.evidenceGet.mockResolvedValue({ data: { code: 200, data: result } })

    await expect(listExecutions(filters, signal)).resolves.toBe(result)
    expect(requests.evidenceGet).toHaveBeenCalledWith(base, { params: filters, signal })
  })

  it('根、节点、事件和正文请求分别携带自己的游标与身份', async () => {
    const { signal } = new AbortController()
    const id = 'trace/id'
    const path = `${base}/trace%2Fid`
    const root = { trace_id: id, evidence_state: 'partial', record_version: 2 }
    const spans = { items: [{ span_id: 'span-source' }], next_cursor: null }
    const events = { items: [{ seq: 26, payload_id: 'source/response' }], next_after_seq: 26 }
    const clarifications = { items: [{ seq: 29, peer_trace_id: 'another' }], next_after_seq: 29 }
    const body = { text: '实际模型返回', chunk_index: 1, next_chunk: 2 }
    for (const data of [root, spans, events, clarifications, body]) {
      requests.evidenceGet.mockResolvedValueOnce({ data: { code: 200, data } })
    }

    await expect(getExecution(id, signal)).resolves.toBe(root)
    await expect(getExecutionSpans(id, 'span-key', signal)).resolves.toBe(spans)
    await expect(getExecutionEvents(id, 25, 'span-source', signal)).resolves.toBe(events)
    await expect(getExecutionClarifications(id, 28, signal)).resolves.toBe(clarifications)
    await expect(getExecutionPayload(id, 'source/response', 1, signal)).resolves.toBe(body)
    expect(requests.evidenceGet.mock.calls).toEqual([
      [path, { params: undefined, signal }],
      [`${path}/spans`, { params: { cursor: 'span-key', limit: 100 }, signal }],
      [`${path}/events`, { params: { after_seq: 25, span_id: 'span-source', limit: 100 }, signal }],
      [`${path}/clarifications`, { params: { after_seq: 28, limit: 25 }, signal }],
      [`${path}/payloads/source%2Fresponse`, { params: { chunk: 1 }, signal }],
    ])
  })

  it('传递取消，拒绝把异常响应外壳当成有效证据', async () => {
    const cancelled = new CanceledError('已切换会话')
    requests.evidenceGet
      .mockRejectedValueOnce(cancelled)
      .mockResolvedValueOnce({ data: { code: 503, data: null, msg: '证据服务未就绪' } })
      .mockResolvedValueOnce({ data: { code: 200, data: null } })

    await expect(getExecutionEvents('a11')).rejects.toBe(cancelled)
    await expect(getExecution('a11')).rejects.toThrow('证据服务未就绪')
    await expect(getExecutionPayload('a11', 'body', 0)).rejects.toThrow('执行证据接口返回无效数据')
    expect(requests.evidenceGet).toHaveBeenNthCalledWith(1, `${base}/a11/events`, {
      params: { after_seq: 0, span_id: undefined, limit: 100 }, signal: undefined,
    })
  })

  it.each([
    [404, '执行不存在', true],
    [404, '正文不存在', false],
    [403, '执行证据不属于当前主体', false],
    [503, '执行证据数据库不可用', false],
  ])('HTTP %d 的“%s”按服务端事实选择显示路径', (status, msg, legacy) => {
    const error = observedError(status, msg)
    expect(executionMissing(error)).toBe(legacy)
    expect(executionError(error, '加载失败')).toBe(msg)
  })

  it('缺少响应时仍能提供可读错误，取消和其他异常不触发历史兼容', () => {
    const cancelled = new CanceledError('已切换')
    const error = new Error('响应无法解析')
    expect(executionMissing(cancelled)).toBe(false)
    expect(executionMissing(error)).toBe(false)
    expect(executionError(cancelled, '加载失败')).toBe('加载失败')
    expect(executionError(error, '加载失败')).toBe('响应无法解析')
    expect(executionError(undefined, '加载失败')).toBe('加载失败')
  })

  it('观测设置继续调用原查询和更新接口', async () => {
    const status = { tracing: { enabled: true }, metrics: { enabled: false } }
    const changes = { tracing_enabled: false, metrics_enabled: true }
    requests.get.mockResolvedValue(status)
    requests.put.mockResolvedValue({ code: 200, msg: '配置已保存' })

    await expect(getObservabilityStatus()).resolves.toBe(status)
    await expect(updateObservability(changes)).resolves.toMatchObject({ code: 200 })
    expect(requests.get).toHaveBeenCalledWith('/api/local/agent/observability')
    expect(requests.put).toHaveBeenCalledWith('/api/local/agent/observability', changes)
  })
})
