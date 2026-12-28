import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useChatStore } from './chat'

const mocks = vi.hoisted(() => ({
  confirmPlanFlow: vi.fn(),
  getPlanFlowPending: vi.fn(),
  chatStream: vi.fn(),
}))

vi.mock('@/api/plans', () => ({
  confirmPlanFlow: mocks.confirmPlanFlow,
  getPlanFlowPending: mocks.getPlanFlowPending,
}))
vi.mock('@/api/chat', () => ({
  chatStream: mocks.chatStream,
  fetchSessions: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  deleteSession: vi.fn(), renameSession: vi.fn(), fetchSessionMessages: vi.fn(),
  clearAllSessions: vi.fn(), batchDeleteSessions: vi.fn(),
}))

const PREVIEW = {
  action: 'reduce' as const, confidence: 70, reason: '冲高', risk: '回撤',
  plan: { target_weight: '10%', take_profit: [], stop_loss: [], add_plan: [] },
}

function sseResponse() {
  const body = [
    'event: meta\ndata: {"session_id":"session-1"}\n\n',
    'event: tool_result\ndata: ' + JSON.stringify({
      name: 'generate_trade_plan', ok: true,
      plan_confirmation: { execution_id: 'exec-1', interrupt_id: 'int-1',
        session_id: 'session-1', stock_code: '600519.SH', preview: PREVIEW },
    }) + '\n\n',
    'event: chunk\ndata: {"content":"请确认、修改或取消"}\n\nevent: done\ndata: {}\n\n',
  ].join('')
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
}

describe('chat store TriggerFlow 计划确认', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
    mocks.chatStream.mockImplementation(async () => sseResponse())
    mocks.confirmPlanFlow.mockResolvedValue({ code: 200, data: {
      pending: false, status: 'confirmed', save_status: 'saved', plan_version_id: 11,
    } })
    mocks.getPlanFlowPending.mockResolvedValue({ code: 200, data: { pending: false } })
  })

  it('对话经统一入口接收正式三态卡', async () => {
    const store = useChatStore()
    await store.sendMessage('帮我生成 600519.SH 的交易计划')

    expect(mocks.chatStream).toHaveBeenCalledWith('帮我生成 600519.SH 的交易计划', undefined, expect.any(AbortSignal))
    expect(store.planFlowConfirm?.preview.action).toBe('reduce')
    expect(store.messages[store.messages.length - 1]?.content).toContain('请确认、修改或取消')
  })

  it('确认修改后提交 preview_edited，并在数据库返回版本后显示已保存', async () => {
    const store = useChatStore()
    await store.sendMessage('生成 600519 交易计划')
    const edited = { ...PREVIEW, confidence: 88, reason: '修改后' }
    await store.confirmPlanFlowCard(edited)

    expect(mocks.confirmPlanFlow).toHaveBeenCalledWith(expect.objectContaining({
      execution_id: 'exec-1', interrupt_id: 'int-1', session_id: 'session-1', status: 'confirmed',
      preview_edited: edited,
    }))
    expect(store.planFlowConfirm).toBeNull()
    expect(store.messages[store.messages.length - 1]?.content).toContain('已保存')
  })

  it('取消不落库并清理确认卡', async () => {
    const store = useChatStore()
    mocks.confirmPlanFlow.mockResolvedValueOnce({ code: 200, data: { pending: false, status: 'cancelled' } })
    await store.sendMessage('制定 600519 交易计划')
    await store.cancelPlanFlowCard()

    expect(mocks.confirmPlanFlow).toHaveBeenCalledWith({
      execution_id: 'exec-1', interrupt_id: 'int-1', session_id: 'session-1', status: 'cancelled',
    })
    expect(store.planFlowConfirm).toBeNull()
    expect(store.messages[store.messages.length - 1]?.content).toContain('未落库')
  })

  it('保存失败时显示失败并要求重新生成', async () => {
    const store = useChatStore()
    mocks.confirmPlanFlow.mockResolvedValueOnce({ code: 200, data: { pending: false, save_status: 'failed' } })
    await store.sendMessage('生成 600519 交易计划')
    await store.confirmPlanFlowCard()

    expect(store.planFlowConfirm).toBeNull()
    expect(store.messages[store.messages.length - 1]?.content).toBe('交易计划保存失败，请重新生成。')
  })
})
