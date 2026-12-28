import type { ApiResponse, ChatImageReceipt } from '@/types'
import { ref, shallowRef } from 'vue'
import { defineStore } from 'pinia'
import type { ChatDelivery, ChatMessage, ChatProgressEntry, ToolCallInfo, ChatEvent, SessionSummary, MessageItem, PlanFlowConfirm, PlanPreviewEdit, OrderProposal, ClarifyRequest } from '@/types'
import { chatStream, requestTurnCancellation, fetchSessions as apiFetchSessions, deleteSession as apiDeleteSession, renameSession as apiRenameSession, fetchSessionMessages, clearAllSessions as apiClearAllSessions, batchDeleteSessions as apiBatchDeleteSessions } from '@/api/chat'
import { parseInteractiveActions } from '@/utils/interactiveActions'
import { confirmPlanFlow, getPlanFlowPending } from '@/api/plans'
import type { PlanFlowDecision, PlanFlowResult } from '@/api/plans'

interface PlanLookup {
  execution_id: string
  interrupt_id: string
  decision?: PlanFlowDecision
}
import { useOperationStore } from '@/stores/operation'

import { TOOL_LABELS } from '@/utils/toolPresentation'

export { TOOL_LABELS }

export const useChatStore = defineStore('chat', () => {
  const sessionId = ref('')
  // AI 对话面板开关：提到 store，供个股详情页「分时分析」快捷入口主动打开面板
  const panelOpen = ref(typeof window === 'undefined' ? false : window.innerWidth > 1280)
  const messages = ref<ChatMessage[]>([])
  const toolInfos = ref<ToolCallInfo[]>([])
  const streaming = ref(false)
  const streamingContent = ref('')  // 当前流式输出的文本
  const turnProgress = ref('')
  const processEntries = ref<ChatProgressEntry[]>([])
  const planFlowConfirm = ref<PlanFlowConfirm | null>(null)  // TriggerFlow 交易计划三态确认门
  const planFlowBusy = ref(false)
  const planFlowError = ref('')
  const planFlowUnknown = ref(false)
  const planFlowRetryable = ref(false)
  const planLookup = ref<PlanLookup | null>(null)
  let sessionSwitch = 0
  let planOperation = 0
  const orderProposal = ref<OrderProposal | null>(null)  // 交易告警卡（下单/撤单仅提示，不执行）
  const clarifyRequest = ref<ClarifyRequest | null>(null)  // 意图澄清卡（后端判定意图模糊时）
  const clarifications = ref<ClarifyRequest[]>([])
  // 请求归会话管理，面板收起后仍接收本轮答复。
  const abortController = shallowRef<AbortController | null>(null)
  const activeTraceId = ref('')
  const stopping = ref(false)
  const stopError = ref('')

  // ── 操作状态栏（36-SPEC）──
  const opStore = useOperationStore()
  /** 使用后端调用标识定位同名并行工具对应的状态栏操作。 */
  const _opIds = new Map<string, string>()

  // ── 历史会话 ──
  const sessions = ref<SessionSummary[]>([])
  const loadingSessions = ref(false)
  const sessionError = ref('')
  const managingSessions = ref(false)
  let listVersion = 0
  const activeSessionKey = ref<string | null>(null)

  // ── 批量管理模式（spec 34：对话历史批量管理） ──
  const manageMode = ref(false)
  const selectedSessionKeys = ref<string[]>([])

  /** 打开 / 切换 AI 对话面板 */
  function openPanel() { panelOpen.value = true }
  function togglePanel() { panelOpen.value = !panelOpen.value }

  /** 切换批量管理模式（进入/退出时清空选中） */
  function toggleManageMode() {
    manageMode.value = !manageMode.value
    selectedSessionKeys.value = []
  }

  /** 勾选/取消勾选单个会话 */
  function toggleSessionSelected(key: string) {
    const idx = selectedSessionKeys.value.indexOf(key)
    if (idx >= 0) selectedSessionKeys.value.splice(idx, 1)
    else selectedSessionKeys.value.push(key)
  }

  /** 全选/取消全选（keys = 当前过滤列表的会话 key 列表） */
  function toggleSelectAllSessions(keys: string[]) {
    const allSelected = keys.length > 0 && keys.every(key => selectedSessionKeys.value.includes(key))
    selectedSessionKeys.value = allSelected ? [] : [...keys]
  }

  /** 清空选中（删除成功后调用） */
  function clearSelection() {
    selectedSessionKeys.value = []
  }

  /** 解析 AI 输出中的交互式按钮 JSON 块（实现见 utils/interactiveActions.ts） */

  function addMessage(role: 'user' | 'assistant', content: string, tools?: ToolCallInfo[], suppressActions = false, stats?: ChatMessage['stats'], traceId?: string, resumed?: ChatMessage['resumed_clarifications'], delivery?: ChatMessage['delivery']) {
    const msg: ChatMessage = { role, content, tool_infos: tools, stats, trace_id: traceId, resumed_clarifications: resumed, delivery }

    // 解析交互式按钮（suppressActions=true 时抑制：系统确认卡存在时避免双确认框）
    if (role === 'assistant') {
      const parsed = parseInteractiveActions(content)
      if (parsed) {
        msg.content = parsed.cleanContent
        if (!suppressActions) {
          msg.interactive_actions = parsed.actions
        }
      }
      // 系统确认卡存在时，正文默认折叠（确认卡为唯一完整展示，避免重复）
      if (suppressActions) {
        msg.collapseBody = true
      }
    }

    messages.value.push(msg)
    toolInfos.value = []
  }

  function setStreaming(val: boolean) {
    streaming.value = val
  }

  function addToolCall(info: ToolCallInfo) {
    toolInfos.value.push(info)
  }

  function pendingTool(name: string, taskId?: number, callId?: string) {
    for (let i = toolInfos.value.length - 1; i >= 0; i--) {
      const row = toolInfos.value[i]
      if (!row.done && (callId ? row.call_id === callId : row.name === name && row.task_id === taskId)) return row
    }
    return undefined
  }

  function updateToolResult(
    name: string, ok: boolean = true, summary: string = '', durationMs?: number, taskId?: number, event?: ChatEvent,
  ) {
    const row = pendingTool(name, taskId, event?.call_id)
    if (!row) return
    Object.assign(row, { done: true, ok, summary })
    if (durationMs !== undefined) row.duration_ms = durationMs
    if (event) {
      row.evidence_span_id = event.evidence_span_id
      row.attempts = event.attempts
      row.reason_code = event.reason_code
      row.reused = event.reused
    }
  }

  function newSession() {
    sessionSwitch++
    stopStream()
    sessionId.value = ''
    messages.value = []
    toolInfos.value = []
    planFlowConfirm.value = null
    resetPlanRecovery()
    orderProposal.value = null
    clarifyRequest.value = null
    clarifications.value = []
    activeSessionKey.value = null
  }

  /** 结束本轮或新建会话时释放本地流，主动取消另有独立请求。 */
  function stopStream() {
    if (abortController.value) {
      abortController.value.abort()
      abortController.value = null
    }
    streaming.value = false
    streamingContent.value = ''
    turnProgress.value = ''
    processEntries.value = []
    activeTraceId.value = ''
    stopping.value = false
    stopError.value = ''
    for (const id of _opIds.values()) opStore.complete(id, '已断开对话连接')
    _opIds.clear()
  }

  /** 发起主动停止，等待同一条 SSE 返回终态。 */
  async function cancelCurrentTurn() {
    const controller = abortController.value
    if (!controller || !sessionId.value || !activeTraceId.value || stopping.value) return
    stopping.value = true
    stopError.value = ''
    try {
      const response = await requestTurnCancellation(sessionId.value, activeTraceId.value)
      if (!response.ok) {
        const data = await response.json()
        if (abortController.value === controller) {
          stopError.value = data.error || `停止请求失败（HTTP ${response.status}）。`
          stopping.value = false
        }
      }
    } catch {
      if (abortController.value === controller) {
        stopError.value = '停止请求的结果未知，请等待本轮结果或重试。'
        stopping.value = false
      }
    }
  }

  function historyError(action: string, res?: ApiResponse): string {
    const reason = res?.error || res?.message || res?.msg
    return reason ? `${action}失败，${reason}` : `${action}失败，请刷新列表核实后重试。`
  }

  /** 仅接收最后一次请求，清空后到达的旧列表也不再生效。 */
  async function loadSessions(): Promise<boolean> {
    const version = ++listVersion
    loadingSessions.value = true
    sessionError.value = ''
    try {
      const res = await apiFetchSessions()
      if (version !== listVersion) return false
      if (res.code !== 200 || !Array.isArray(res.data)) {
        sessionError.value = historyError('加载会话列表', res)
        return false
      }
      const updated = (item: SessionSummary) => Date.parse(item.updated_at || item.created_at)
      sessions.value = [...res.data].sort((a, b) => updated(b) - updated(a))
      return true
    } catch {
      if (version === listVersion) sessionError.value = historyError('加载会话列表')
      return false
    } finally {
      if (version === listVersion) loadingSessions.value = false
    }
  }

  /** 只在首次打开时恢复最近会话，慢请求不能覆盖主动新建、切换或提问。 */
  async function restoreLastSession() {
    const untouched = () => !sessionSwitch && !streaming.value && !sessionId.value && !messages.value.length
    if (untouched() && await loadSessions() && untouched() && sessions.value.length) {
      await switchSession(sessions.value[0].key)
    }
  }

  /** 切换到指定会话 */
  async function switchSession(key: string): Promise<boolean> {
    if (streaming.value) return false
    const switchId = ++sessionSwitch
    sessionError.value = ''
    if (key === activeSessionKey.value) return true
    try {
      const res = await fetchSessionMessages(key)
      if (switchId !== sessionSwitch) return false
      if (res.code !== 200 || !Array.isArray(res.data)) {
        sessionError.value = historyError('打开会话', res)
        return false
      }
      const items: MessageItem[] = res.data

      // 将后端消息转换为前端 ChatMessage 格式
      const converted: ChatMessage[] = []
      for (const item of items) {
        // 处理所有角色：user、assistant和tool
        if (item.role === 'user' || item.role === 'assistant') {
          // 提取tool_calls信息（支持新的合并格式和旧的分离格式）
          const toolCalls = item.tool_calls || []
          const toolResults = new Map((item.tool_results || []).map(result => [result.tool_call_id, result]))

          // 构建tool_infos
          const toolInfos: ToolCallInfo[] = toolCalls.map((tc: any) => {
            const result = toolResults.get(tc.id)
            return {
              name: tc.function?.name || '',
              label: TOOL_LABELS[tc.function?.name || ''] || tc.function?.name || '',
              args: (() => { try { return JSON.parse(tc.function?.arguments || '{}') } catch { return {} } })(),
              done: true,
              ok: result?.success,
              task_id: result?.task_id,
              call_id: tc.id,
              evidence_span_id: result?.evidence_span_id,
              attempts: result?.attempts,
              reason_code: result?.reason_code,
              reused: result?.reused,
              duration_ms: result?.duration_ms,
              summary: result?.content?.slice(0, 120),
            }
          })


          converted.push({
            role: item.role as 'user' | 'assistant',
            content: item.content || '',
            images: item.images ?? (item.image ? [item.image] : undefined),
            trace_id: item.trace_id,
            resumed_clarifications: item.resumed_clarifications,
            stats: item.stats ?? undefined,
            delivery: item.completion,
            tool_infos: toolInfos.length > 0 ? toolInfos : undefined,
          })
        }
        // tool消息已经被包含在assistant消息的tool_results中，无需单独处理
      }

      // 合并：将连续的 assistant+tool_calls（无 content）合并到最终 assistant+content 消息
      // 流式对话中多轮工具调用保存为多条 assistant 消息，刷新后应合并为一个工具面板
      const merged: ChatMessage[] = []
      let pendingToolMessages: ChatMessage[] = []
      for (const msg of converted) {
        if (msg.role === 'assistant' && msg.tool_infos?.length && !msg.content && !msg.delivery?.process) {
          pendingToolMessages.push(msg)
        } else {
          for (const pending of pendingToolMessages) {
            if (msg.role === 'assistant' && pending.trace_id === msg.trace_id) {
              msg.tool_infos = [...(msg.tool_infos || []), ...pending.tool_infos!]
            } else {
              merged.push(pending)
            }
          }
          pendingToolMessages = []
          merged.push(msg)
        }
      }
      merged.push(...pendingToolMessages)
      messages.value = merged
      clarifyRequest.value = null
      clarifications.value = res.clarifications ?? []
      sessionId.value = key
      activeSessionKey.value = key
      streamingContent.value = ''
      planFlowConfirm.value = null
      resetPlanRecovery()
      orderProposal.value = null
      await restorePlanFlow(key)
      return switchId === sessionSwitch
    } catch {
      if (switchId === sessionSwitch) sessionError.value = historyError('打开会话')
      return false
    }
  }

  /** 只移除已经确认删除的记录，刷新失败时也不能继续显示已删除的对话。 */
  async function reconcileDeleted(keys: string[]) {
    const removed = new Set(keys)
    const currentRemoved = removed.has(sessionId.value) || removed.has(activeSessionKey.value || '')
    if (currentRemoved) newSession()
    else sessionSwitch++  // 取消删除前尚未完成的历史读取，避免重新打开已删除会话
    sessions.value = sessions.value.filter(item => !removed.has(item.key))
    selectedSessionKeys.value = selectedSessionKeys.value.filter(key => !removed.has(key))
    const switchId = sessionSwitch
    if (await loadSessions() && currentRemoved && switchId === sessionSwitch && sessions.value.length) {
      await switchSession(sessions.value[0].key)
    }
  }

  /** 执行会话管理操作，防止重复提交。 */
  async function manageSessions(action: string, operation: () => Promise<boolean>) {
    if (managingSessions.value) return false
    managingSessions.value = true
    sessionError.value = ''
    try {
      return await operation()
    } catch {
      sessionError.value = historyError(action)
      return false
    } finally {
      managingSessions.value = false
    }
  }

  function removeSession(key: string) {
    return manageSessions('删除会话', async () => {
      const res = await apiDeleteSession(key)
      if (res.code !== 200) {
        sessionError.value = historyError('删除会话', res)
        return false
      }
      await reconcileDeleted([key])
      return true
    })
  }

  function renameSessionById(key: string, title: string) {
    return manageSessions('重命名', async () => {
      const res = await apiRenameSession(key, title)
      if (res.code !== 200) {
        sessionError.value = historyError('重命名', res)
        return false
      }
      await loadSessions()
      return true
    })
  }

  async function batchRemoveSessions(keys: string[]) {
    if (keys.length === 0) return true
    return manageSessions('批量删除', async () => {
      const res = await apiBatchDeleteSessions(keys)
      const deleted = res.code === 200 ? keys : res.deletedKeys || []
      if (deleted.length) await reconcileDeleted(deleted)
      if (res.code !== 200) {
        const detail = historyError('批量删除', res)
        sessionError.value = `已删除 ${deleted.length} 条，${keys.length - deleted.length} 条未确认删除。${detail}${sessionError.value}`
        return false
      }
      clearSelection()
      return true
    })
  }

  function clearAll() {
    return manageSessions('清空会话', async () => {
      const res = await apiClearAllSessions()
      if (res.code !== 200) {
        const deleted = res.deletedKeys || []
        if (deleted.length) await reconcileDeleted(deleted)
        const progress = res.failedCount != null
          ? `已删除 ${deleted.length} 条，${res.failedCount} 条未完成。` : ''
        sessionError.value = progress + historyError('清空会话', res) + sessionError.value
        return false
      }
      listVersion++
      loadingSessions.value = false
      sessions.value = []
      manageMode.value = false
      clearSelection()
      newSession()
      return true
    })
  }

  function planStorageKey(session: string): string {
    return `qtrader.plan-decision.${session}`
  }

  function resetPlanRecovery(): void {
    planOperation++
    planFlowBusy.value = false
    planLookup.value = null
    planFlowUnknown.value = false
    planFlowRetryable.value = false
    planFlowError.value = ''
  }

  function applyPlanResult(session: string, result: PlanFlowResult): void {
    if (session !== sessionId.value) return
    const message = result.save_status === 'saved' && result.plan_version_id
      ? `交易计划已保存（版本 ${result.plan_version_id}），可在「交易计划」页查看。`
      : result.save_status === 'failed'
        ? result.error || '交易计划保存失败，请重新生成。'
        : result.status === 'cancelled' ? '已取消本次交易计划，未落库。'
          : result.status === 'expired' ? '交易计划确认已过期，请重新生成。' : ''
    if (message) {
      localStorage.removeItem(planStorageKey(session))
      planFlowConfirm.value = null
      resetPlanRecovery()
      addMessage('assistant', message)
      return
    }
    if (result.pending && result.execution_id && result.interrupt_id && result.preview) {
      planFlowConfirm.value = { ...result, session_id: session, execution_id: result.execution_id,
        interrupt_id: result.interrupt_id, preview: result.preview }
    }
  }

  async function restorePlanFlow(session: string): Promise<void> {
    if (!session || session !== sessionId.value || planFlowBusy.value) return
    const operation = ++planOperation
    let responseCode: number | undefined
    planFlowBusy.value = true
    try {
      const raw = localStorage.getItem(planStorageKey(session))
      if (raw && !planLookup.value) {
        const saved = JSON.parse(raw) as PlanLookup
        if (!saved.execution_id || !saved.interrupt_id) throw new Error('确认凭据不完整')
        if (saved.decision && (saved.decision.session_id !== session ||
            saved.decision.execution_id !== saved.execution_id ||
            saved.decision.interrupt_id !== saved.interrupt_id)) {
          delete saved.decision
        }
        planLookup.value = saved
      }
      const lookup = planLookup.value
      if (lookup) {
        planFlowUnknown.value = true
        planFlowRetryable.value = !!lookup.decision
      }
      const r = await getPlanFlowPending(session, lookup?.execution_id, lookup?.interrupt_id)
      responseCode = r.code
      if (r.code !== 200 || !r.data) throw new Error('无法查询交易计划状态')
      if (session === sessionId.value && operation === planOperation) {
        planFlowUnknown.value = !!lookup
        planFlowError.value = ''
        applyPlanResult(session, r.data)
      }
    } catch (error: unknown) {
      if (session === sessionId.value && operation === planOperation) {
        const status = responseCode ?? (error as { response?: { status?: number } } | null)?.response?.status
        const readOnlyHistory = status === 403 && !planLookup.value && !planFlowConfirm.value
        planFlowUnknown.value = !readOnlyHistory
        planFlowError.value = readOnlyHistory ? '' : '暂时无法核对确认状态，请稍后查询。'
      }
    } finally {
      if (operation === planOperation) planFlowBusy.value = false
    }
  }

  async function submitPlanFlow(payload: PlanFlowDecision): Promise<void> {
    if (planFlowBusy.value || payload.session_id !== sessionId.value) return
    const operation = ++planOperation
    planFlowBusy.value = true
    planFlowError.value = ''
    try {
      const lookup = { execution_id: payload.execution_id, interrupt_id: payload.interrupt_id, decision: payload }
      try {
        localStorage.setItem(planStorageKey(payload.session_id), JSON.stringify(lookup))
      } catch {
        planFlowError.value = '浏览器无法保留原提交凭据，本次未提交。'
        return
      }
      planLookup.value = lookup
      planFlowUnknown.value = true
      planFlowRetryable.value = true
      const r = await confirmPlanFlow(payload)
      if (r.code !== 200 || !r.data) throw new Error('无法确认提交结果')
      if (operation === planOperation) applyPlanResult(payload.session_id, r.data)
    } catch (e: unknown) {
      if (payload.session_id !== sessionId.value || operation !== planOperation) return
      const response = (e as { response?: { status?: number; data?: { msg?: string; data?: PlanFlowResult } } }).response
      if (response?.status === 400) {
        localStorage.removeItem(planStorageKey(payload.session_id))
        resetPlanRecovery()
        planFlowError.value = response.data?.msg || '提交字段无效，请修改后再确认。'
      } else {
        planFlowError.value = response?.data?.msg || '提交未返回确定结果。'
      }
    } finally {
      if (operation === planOperation) planFlowBusy.value = false
    }
    if (planFlowUnknown.value && payload.session_id === sessionId.value) {
      await restorePlanFlow(payload.session_id)
    }
  }

  function confirmPlanFlowCard(edited?: PlanPreviewEdit): Promise<void> | undefined {
    const p = planFlowConfirm.value
    if (!p || planFlowUnknown.value) return
    return submitPlanFlow({ execution_id: p.execution_id, session_id: p.session_id,
      interrupt_id: p.interrupt_id, status: 'confirmed', ...(edited ? { preview_edited: edited } : {}) })
  }

  function cancelPlanFlowCard(): Promise<void> | undefined {
    const p = planFlowConfirm.value
    if (!p || planFlowUnknown.value) return
    return submitPlanFlow({ execution_id: p.execution_id, session_id: p.session_id,
      interrupt_id: p.interrupt_id, status: 'cancelled' })
  }

  function retryPlanFlow(): Promise<void> | undefined {
    const decision = planLookup.value?.decision
    if (planFlowUnknown.value && decision) return submitPlanFlow(decision)
  }

  async function sendMessage(text: string, clarificationId?: string, images: (File | ChatImageReceipt)[] = []) {
    if ((!text.trim() && !images.length) || streaming.value) return
    sessionSwitch++
    addMessage('user', text)
    const userMessage = messages.value[messages.value.length - 1]
    streaming.value = true
    orderProposal.value = null
    clarifyRequest.value = null

    const controller = new AbortController()
    abortController.value = controller
    const signal = controller.signal
    let fullResponse = ''
    let traceId: string | undefined
    let terminal = false
    let turnHasPlanConfirmation = false

    function interruptedDelivery(): ChatDelivery | undefined {
      if (!processEntries.value.length) return undefined
      const entries = processEntries.value.map(entry => entry.state === 'running'
        ? { ...entry, state: 'unconfirmed' as const, summary: '尚未收到该步骤的结果。' }
        : entry)
      return { process: { entries } }
    }

    try {
      const resp = images.length
        ? await chatStream(text, sessionId.value || undefined, signal, undefined, images)
        : clarificationId
        ? await chatStream(text, sessionId.value || undefined, signal, clarificationId)
        : await chatStream(text, sessionId.value || undefined, signal)
      if (signal.aborted) return
      if (!resp.ok) {
        const detail = await resp.json().catch(() => null)
        const error = detail?.error
        if (signal.aborted) return
        if (resp.status === 409 && detail?.session_id && detail?.trace_id) {
          sessionId.value = detail.session_id
          traceId = detail.trace_id
        }
        addMessage('assistant', error || `请求失败: HTTP ${resp.status}`, undefined, true, undefined, traceId)
        if (clarificationId && resp.status === 409 && sessionId.value) {
          const current = await fetchSessionMessages(sessionId.value)
          if (!signal.aborted && current.code === 200) clarifications.value = current.clarifications ?? []
        }
        return
      }

      const reader = resp.body!.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      let evt = ''

      while (true) {
        const { done, value } = await reader.read()
        if (signal.aborted) return
        if (done) break
        buf += decoder.decode(value, { stream: true })
        const lines = buf.split('\n')
        buf = lines.pop() || ''

        for (const line of lines) {
          if (line.startsWith('event: ')) {
            evt = line.slice(7).trim()
          } else if (line.startsWith('data: ')) {
            const raw = line.slice(6).trim()
            try {
              const o: ChatEvent = JSON.parse(raw)
              const toolKey = o.call_id || `${o.task_id ?? ''}:${o.name ?? ''}`
              if (o.progress && ['turn_progress', 'tool', 'tool_progress', 'tool_result'].includes(evt)) {
                const index = processEntries.value.findIndex(entry => entry.id === o.progress?.id)
                if (index === -1) processEntries.value.push(o.progress)
                else processEntries.value[index] = o.progress
                turnProgress.value = [o.progress.title, o.progress.summary].filter(Boolean).join('。')
              } else if ((evt === 'turn_progress' || evt === 'tool_progress') && o.summary) {
                turnProgress.value = o.summary
              }
              if (evt === 'meta' && o.session_id) {
                if (o.images || o.image) userMessage.images = o.images ?? [o.image!]
                sessionId.value = o.session_id
                activeSessionKey.value = o.session_id
                traceId = o.trace_id
                activeTraceId.value = traceId || ''
              } else if (evt === 'tool') {
                const toolLabel = o.label || TOOL_LABELS[o.name || ''] || o.name || ''
                const stepDesc = o.steps || ''
                addToolCall({
                  name: o.name || '',
                  task_id: o.task_id,
                  call_id: o.call_id,
                  label: toolLabel,
                  args: o.args || {},
                  done: false,
                  steps: stepDesc || undefined,
                })
                // 操作状态栏：开始（含内部步骤描述）
                const subject = o.args?.code ? ` · ${o.args.code}` : ''
                const opMsg = `正在执行${toolLabel}${subject}${stepDesc ? `（${stepDesc}）` : ''}`
                const opId = opStore.start(opMsg, 'ai')
                _opIds.set(toolKey, opId)
              } else if (evt === 'circuit_break') {
                addMessage('assistant', o.message || 'AI 暂时不可用，请稍后重试', [...toolInfos.value], true, undefined, traceId)
              } else if (evt === 'tool_result') {
                updateToolResult(o.name || '', o.ok !== false, o.summary || '', o.duration_ms, o.task_id, o)
                if (o.plan_confirmation) {
                  planFlowConfirm.value = o.plan_confirmation
                  turnHasPlanConfirmation = true
                }
                // 交易告警卡：place_order / cancel_order 只展示人工处理提示
                if (o.order_proposal) orderProposal.value = o.order_proposal
                // 操作状态栏：完成/失败
                const opId = _opIds.get(toolKey)
                if (opId) {
                  if (o.ok === false) {
                    opStore.fail(opId, o.summary || `${o.name} 执行失败`)
                  } else {
                    opStore.complete(opId)
                  }
                  _opIds.delete(toolKey)
                }
              } else if (evt === 'tool_progress') {
                // 更新工具调用的步骤信息（实时显示工具执行进度）
                const opId = _opIds.get(toolKey)
                const row = pendingTool(o.name || '', o.task_id, o.call_id)
                if (opId) {
                  const subject = row?.args.code ? ` · ${row.args.code}` : ''
                  opStore.updateProgress(opId, o.step || '', o.detail || `${row?.label || ''}${subject}`)
                }
                if (row) {
                  row.steps = o.detail || o.step || ''
                  row.attempts = o.attempt
                  row.reason_code = o.reason_code
                }
              } else if (evt === 'chunk') {
                fullResponse += o.content || ''
                streamingContent.value = fullResponse
              } else if (evt === 'clarify') {
                // 意图模糊：展示候选方向供点选，输入框仍可自由作答
                clarifyRequest.value = {
                  question: o.question || '你想了解哪方面？',
                  options: o.options || [],
                  allow_free_input: o.allow_free_input !== false,
                }
              } else if (evt === 'done') {
                terminal = true
                if (o.clarifications) clarifications.value = o.clarifications
                const delivery = { coverage: o.coverage, process: o.process ?? interruptedDelivery()?.process, chart: o.chart, outcomes: o.outcomes,
                  presentation: o.presentation }
                // 澄清轮没有正文：不插入空消息（卡片由 clarifyRequest 单独渲染）
                if (o.reason === 'cancelled') {
                  clarifyRequest.value = null
                  orderProposal.value = null
                  for (const id of _opIds.values()) opStore.complete(id, '本轮已停止')
                  _opIds.clear()
                  addMessage('assistant', o.message || '本轮已停止。', toolInfos.value.filter(tool => tool.done),
                    true, undefined, traceId, undefined, delivery)
                } else if (o.reason === 'error' || o.reason === 'circuit_break') {
                  const reply = messages.value[messages.value.length - 1]
                  if (reply?.role === 'assistant' && reply.trace_id === traceId) reply.delivery = delivery
                } else if (fullResponse || !clarifyRequest.value || traceId) {
                  addMessage('assistant', fullResponse, [...toolInfos.value], turnHasPlanConfirmation, o.stats,
                    traceId, o.resumed_clarifications, delivery)
                }
                fullResponse = ''
                streamingContent.value = ''
                turnProgress.value = ''
              } else if (evt === 'error') {
                addMessage('assistant', `错误: ${o.message || '未知错误'}`, [...toolInfos.value], true, undefined, traceId)
                // 操作状态栏：标记所有正在运行的操作为失败
                for (const [_name, opId] of _opIds) {
                  opStore.fail(opId, o.message || '请求失败')
                }
                _opIds.clear()
              }
            } catch { /* skip parse errors */ }
          }
        }
      }
      if (!terminal) {
        addMessage('assistant', '对话连接已中断，请打开历史会话查看本轮结果。', undefined, true,
          undefined, traceId, undefined, interruptedDelivery())
      }
    } catch (err: any) {
      if (signal.aborted || err.name === 'AbortError') return
      addMessage('assistant', `请求失败: ${err.message}`, [...toolInfos.value], true,
        undefined, traceId, undefined, interruptedDelivery())
    } finally {
      if (images.length && !userMessage.images?.length) {
        const unsentIndex = messages.value.indexOf(userMessage)
        if (unsentIndex !== -1) messages.value.splice(unsentIndex, 1)
      }
      if (abortController.value === controller) {
        stopStream()
        loadSessions()
      }
    }
    return Boolean(userMessage.images?.length)
  }

  return {
    sessionId, messages, toolInfos, streaming, streamingContent, turnProgress, processEntries, activeTraceId, stopping, stopError,
    planFlowConfirm, planFlowBusy, planFlowError, planFlowUnknown, planFlowRetryable, orderProposal, clarifyRequest, clarifications,
    panelOpen, openPanel, togglePanel,
    sessions, loadingSessions, sessionError, managingSessions, activeSessionKey,
    manageMode, selectedSessionKeys,
    toggleManageMode, toggleSessionSelected, toggleSelectAllSessions, clearSelection,
    addMessage, setStreaming, addToolCall, updateToolResult, newSession,
    stopStream, cancelCurrentTurn, sendMessage, confirmPlanFlowCard, cancelPlanFlowCard, restorePlanFlow, retryPlanFlow,
    loadSessions, restoreLastSession, switchSession, removeSession, renameSessionById,
    batchRemoveSessions, clearAll,
  }
})
