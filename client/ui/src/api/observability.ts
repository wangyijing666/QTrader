import { isAxiosError } from 'axios'
import client, { get, put } from './client'
import type { ApiResponse } from '@/types'

const executions = '/api/local/observability/executions'

/** 可观测性状态 */
export interface ObservabilityStatus {
  tracing: {
    enabled: boolean
    initialized: boolean
    endpoint: string
    sample_rate: number
  }
  metrics: {
    enabled: boolean
    available: boolean
    endpoint: string
  }
}

/** 查询可观测性状态。 */
export function getObservabilityStatus() {
  return get<ObservabilityStatus>('/api/local/agent/observability')
}

/** 更新可观测性配置。 */
export function updateObservability(data: { tracing_enabled?: boolean; metrics_enabled?: boolean }) {
  return put<{ msg: string }>('/api/local/agent/observability', data)
}

export interface ExecutionSummary {
  trace_id: string
  entrypoint: string
  record_version: number
  session_id: string | null
  origin_trace_id: string | null
  task_run_id: number | null
  index_run_id: number | null
  plan_execution_id: string | null
  status: string
  outcome: string | null
  evidence_state: string
  error_code: string | null
  started_at: string
  heartbeat_at: string
  finished_at: string | null
}

export interface ExecutionDetail extends ExecutionSummary {
  code_version: string | null
  config_fingerprint: string
  otel_trace_id: string | null
  otel_span_id: string | null
  missing: Array<{ reason: string; event_type?: string; span_id?: string | null; payload_id?: string | null }>
  calls?: {
    model_requests: number
    model_attempts: number
    model_attempts_unconfirmed: number
    tool_executions: number
    tool_executions_unconfirmed: number
    tool_consumptions: number
  }
}

export interface ExecutionSpan {
  span_id: string
  parent_span_id: string | null
  parent_missing: boolean
  name: string
  kind: string
  owner: string
  task_id: string | null
  logical_request_id: string | null
  attempt_index: number | null
  response_id: string | null
  response_presence: string | null
  status: string
  error_code: string | null
  started_at: string
  finished_at: string | null
  duration_ms: number | null
  input_payload_id: string | null
  output_payload_id: string | null
}

export interface ExecutionEvent {
  seq: number
  event_id: string
  event_type: string
  span_id: string | null
  occurred_at: string
  data: Record<string, unknown> | null
  payload_id: string | null
  payload_label: string | null
  expired_at: string | null
}

export interface ExecutionPayload {
  payload_id: string
  trace_id: string
  label: string
  source_trace_id: string | null
  source_payload_id: string | null
  format: string
  sha256: string
  redacted: boolean
  capture_complete: boolean
  producer_complete: boolean | null
  original_bytes: number
  stored_bytes: number
  chunk_index: number
  chunk_count: number
  next_chunk: number | null
  text: string
}

export interface ExecutionFilters {
  entrypoint?: string
  session_id?: string
  task_run_id?: number
  status?: string
  cursor?: string
  limit?: number
}

interface Page<T> {
  items: T[]
  next_cursor: string | null
}

export interface ClarificationLink {
  seq: number
  peer_trace_id: string
  direction: 'origin' | 'continuation'
  clarification_id: string
  task_id: string | null
  started_at: string
}

interface SequencePage<T> {
  items: T[]
  next_after_seq: number | null
}

async function read<T>(
  url: string, params?: Record<string, string | number | undefined>, signal?: AbortSignal,
): Promise<T> {
  const response = await client.get<ApiResponse<T>>(url, { params, signal })
  if (response.data.code !== 200 || response.data.data == null) {
    throw new Error(response.data.msg || '执行证据接口返回无效数据')
  }
  return response.data.data
}

/** 只查询执行摘要。 */
export function listExecutions(filters: ExecutionFilters, signal?: AbortSignal): Promise<Page<ExecutionSummary>> {
  return read(executions, { ...filters }, signal)
}

export function getExecution(traceId: string, signal?: AbortSignal): Promise<ExecutionDetail> {
  return read(`${executions}/${encodeURIComponent(traceId)}`, undefined, signal)
}

export function getExecutionSpans(traceId: string, cursor?: string, signal?: AbortSignal): Promise<Page<ExecutionSpan>> {
  return read(`${executions}/${encodeURIComponent(traceId)}/spans`, { cursor, limit: 100 }, signal)
}

export function getExecutionEvents(
  traceId: string, afterSeq = 0, spanId?: string, signal?: AbortSignal,
): Promise<SequencePage<ExecutionEvent>> {
  return read(`${executions}/${encodeURIComponent(traceId)}/events`, {
    after_seq: afterSeq, span_id: spanId, limit: 100,
  }, signal)
}

export function getExecutionClarifications(
  traceId: string, afterSeq: number, signal?: AbortSignal,
): Promise<SequencePage<ClarificationLink>> {
  return read(`${executions}/${encodeURIComponent(traceId)}/clarifications`, { after_seq: afterSeq, limit: 25 }, signal)
}

export function getExecutionPayload(
  traceId: string, payloadId: string, chunk: number, signal?: AbortSignal,
): Promise<ExecutionPayload> {
  const url = `${executions}/${encodeURIComponent(traceId)}/payloads/${encodeURIComponent(payloadId)}`
  return read(url, { chunk }, signal)
}

/** 只有证据服务明确返回执行不存在时，才允许查看旧版材料。 */
export function executionMissing(error: unknown): boolean {
  return isAxiosError<ApiResponse<null>>(error) && error.response?.status === 404
    && error.response.data?.msg === '执行不存在'
}

export function executionError(error: unknown, message: string): string {
  if (isAxiosError<ApiResponse<null>>(error)) return error.response?.data?.msg || message
  return error instanceof Error ? error.message : message
}
