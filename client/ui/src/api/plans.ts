import { get, post } from './client'
import type { PlanItem, MarketEnv, PlanPreviewEdit, PlanFlowConfirm } from '@/types'

/** 查询交易计划列表（缺省=当前生效计划 status=active，每股一份跨日持续可见），data 包含 plans 数组和 market_env */
export function getPlans(params: { plan_date?: string; status?: string; limit?: number } = {}) {
  return get<{ plans: PlanItem[]; market_env: MarketEnv }>(
    '/api/local/plans', params)
}

/** 流转计划状态（仅 active 可流转）：executed=标记已执行 / cancelled=作废 */
export function updatePlanStatus(code: string, status: 'executed' | 'cancelled',
                                 planVersionId: number | null, planId: number) {
  return post<{ stock_code: string; status: string }>(
    `/api/local/plans/${encodeURIComponent(code)}/status`,
    { status, plan_version_id: planVersionId, plan_id: planId },
  )
}

/** 启动交易计划工作流（SSE）：返回 Response 用于流式读取 confirm/done 事件 */
export function startPlanFlow(
  stockCode: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<Response> {
  return fetch('/api/agent/trade-plan/flow', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ stock_code: stockCode, session_id: sessionId }),
    signal,
  })
}

/** 确认/修改/取消交易计划确认门 */
export interface PlanFlowDecision {
  execution_id: string
  interrupt_id: string
  status: 'confirmed' | 'cancelled'
  session_id: string
  preview_edited?: PlanPreviewEdit
}

export type PlanFlowResult = Partial<PlanFlowConfirm> & {
  pending: boolean
  status?: 'pending' | 'confirmed' | 'cancelled' | 'expired' | 'failed'
  save_status?: 'saved' | 'failed' | null
  plan_version_id?: number | null
  error?: string | null
  expires_at?: string
}

export function confirmPlanFlow(payload: PlanFlowDecision) {
  return post<PlanFlowResult>('/api/agent/trade-plan/confirm', payload)
}

/** 恢复当前确认卡，或按原会话、执行和预览凭据核对提交结果。 */
export function getPlanFlowPending(sessionId: string, executionId?: string, interruptId?: string) {
  return get<PlanFlowResult>('/api/agent/trade-plan/pending', {
    session_id: sessionId, execution_id: executionId, interrupt_id: interruptId,
  })
}

/** 交易计划 TriggerFlow 发起前预校验 */
export interface PlanFlowEligibility {
  eligible: boolean
  reasons: string[]
  warnings: string[]
  checked_at: string
}

export function getPlanFlowEligibility() {
  return get<PlanFlowEligibility>('/api/agent/trade-plan/flow/eligibility')
}
