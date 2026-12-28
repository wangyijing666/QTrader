import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useChatStore, TOOL_LABELS } from '@/stores/chat'
import { fetchSessions, fetchSessionMessages, batchDeleteSessions, clearAllSessions, chatStream } from '@/api/chat'
import { confirmPlanFlow, getPlanFlowPending } from '@/api/plans'
import type { SessionSummary } from '@/types'

// ── Mock API（批量管理流程测试需要拦截网络调用） ──
vi.mock('@/api/chat', () => ({
  chatStream: vi.fn(),
  fetchSessions: vi.fn(),
  deleteSession: vi.fn(),
  renameSession: vi.fn(),
  fetchSessionMessages: vi.fn(),
  clearAllSessions: vi.fn(),
  batchDeleteSessions: vi.fn(),
}))

vi.mock('@/api/plans', () => ({ confirmPlanFlow: vi.fn(), getPlanFlowPending: vi.fn() }))

const pendingPlan = {
  pending: true, status: 'pending' as const, session_id: 'plan-session', execution_id: 'run', interrupt_id: 'preview',
  expires_at: '2026-11-13T21:20:00', preview: { action: 'hold' as const, confidence: 70, reason: '原预览', risk: '' },
}

/** 后端已注册的全部工具名（与 client/tools/ ActionManager 注册同步，防新增工具漏配中文标签） */
const ALL_TOOL_NAMES = [
  'get_qmt_daily_bars', 'get_index_daily_bars', 'get_limit_break_events', 'get_leaderboard_record',
  'get_daily_fund_flow', 'get_sector_intraday', 'get_large_trade_samples', 'get_disclosure_text',
  'query_trading_day', 'calculate_expression', 'fin_base_stock_indicator_query', 'get_5day_intraday', 'get_intraday_tactics', 'get_market_overview',
  'fin_base_market_indicator_query', 'fin_base_oper_indicator_query', 'query_company_event_progress',
  'query_etf_holdings_comparison',
  'query_stock_unlock_reduction',
  'query_company_ir_activity',
  'stock_select', 'explain_stock_move',
  'get_stock_news', 'get_market_status', 'get_sector', 'get_sector_list',
  'get_intraday_data', 'analyze_intraday', 'search_memory', 'save_memory',
  'get_sector_members', 'get_sector_sentiment', 'get_sector_rotation',
  'get_macro_indicators', 'get_report_data',
  'get_calendar_events', 'get_catalyst_events',
  'scan_market_patterns',
  'get_portfolio', 'get_today_orders', 'get_today_deals', 'place_order', 'cancel_order',
  'query_strategy',
  // 2026-09-28：选股器重建为 strategy_scanner.scan_market 后，scan_strategy 恢复注册
  'scan_strategy',
  'backtest_strategy',
  'review_signal', 'backtest_review',
  // spec 62：4 个纯读诊断工具（原第 5 个 check_strategy_health 已随"参数优化 + 验证"下线）
  'get_morning_brief', 'get_post_market_review', 'get_factor_research_report', 'get_news_sentiment', 'get_data_health',
  'get_system_health',
  // spec 74：Ump 边裁相似交易检索
  'get_similar_trades',
  // spec 78：相似K线走势检索
  'get_similar_history',
  // spec 89：研报知识库 RAG 混合检索
  'search_research_kb',
  'list_stock_files', 'read_stock_file', 'write_stock_file',
  'get_trade_plan', 'web_search', 'search_deepseek_news',
]

describe('chatStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.mocked(confirmPlanFlow).mockReset()
    vi.mocked(getPlanFlowPending).mockReset().mockResolvedValue({ code: 200, data: { pending: false } })
  })

  it('刷新后按会话恢复同一预览和到期时间', async () => {
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })
    vi.mocked(getPlanFlowPending).mockResolvedValueOnce({ code: 200, data: pendingPlan })
    const store = useChatStore()
    await store.switchSession(pendingPlan.session_id)
    expect(getPlanFlowPending).toHaveBeenCalledWith(pendingPlan.session_id, undefined, undefined)
    expect(store.planFlowConfirm).toMatchObject(pendingPlan)
    expect(store.planFlowUnknown).toBe(false)
  })

  it('只读会话无提交凭据时正常打开，403 不显示计划待核对', async () => {
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [
      { role: 'assistant', content: '历史行情数据已经核对。' },
    ] })
    vi.mocked(getPlanFlowPending).mockRejectedValueOnce({ response: { status: 403 } })
    const store = useChatStore()

    expect(await store.switchSession('public-history')).toBe(true)

    expect(store.planFlowUnknown).toBe(false)
    expect(store.planFlowError).toBe('')
    expect(store.messages[0].content).toBe('历史行情数据已经核对。')
  })

  it('服务端拒绝查询已有凭据时保留待核对状态', async () => {
    localStorage.setItem('qtrader.plan-decision.plan-session', JSON.stringify({ execution_id: 'run', interrupt_id: 'preview' }))
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })
    vi.mocked(getPlanFlowPending).mockRejectedValueOnce({ response: { status: 403 } })
    const store = useChatStore()

    await store.switchSession('plan-session')

    expect(store.planFlowUnknown).toBe(true)
    expect(store.planFlowError).toContain('无法核对')
  })

  it('确认卡只折叠创建它的回复，新一轮行情答复完整显示', async () => {
    const stream = (...events: [string, Record<string, unknown>][]) => new Response(sseStream(
      ...events.map(([name, data]) => 'event: ' + name + '\ndata: ' + JSON.stringify(data) + '\n\n'),
    ))
    vi.mocked(chatStream).mockResolvedValueOnce(stream(
      ['meta', { session_id: 'plan-session', trace_id: 'plan-trace' }],
      ['tool_result', { name: 'get_trade_plan', ok: true, plan_confirmation: pendingPlan }],
      ['chunk', { content: '计划草案' }],
      ['done', { reason: 'stop' }],
    )).mockResolvedValueOnce(stream(
      ['meta', { session_id: 'plan-session', trace_id: 'market-trace' }],
      ['chunk', { content: '最低开盘出现在 11 月 26 日。价差为 18 分。' }],
      ['done', { reason: 'stop' }],
    ))
    const store = useChatStore()

    await store.sendMessage('生成计划')
    await store.sendMessage('查看历史行情')

    expect(store.planFlowConfirm).toMatchObject(pendingPlan)
    expect(store.messages[1]).toMatchObject({ trace_id: 'plan-trace', collapseBody: true })
    expect(store.messages[3]).toMatchObject({ trace_id: 'market-trace', content: '最低开盘出现在 11 月 26 日。价差为 18 分。' })
    expect(store.messages[3].collapseBody).toBeUndefined()
  })

  it('响应丢失后刷新仍锁定，回查待确认时只能用同一载荷重试', async () => {
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })
    vi.mocked(getPlanFlowPending).mockResolvedValue({ code: 200, data: pendingPlan })
    vi.mocked(confirmPlanFlow).mockRejectedValueOnce(new Error('断线'))
    const first = useChatStore()
    await first.switchSession(pendingPlan.session_id)
    const edited = { action: 'reduce' as const, confidence: 60, reason: '用户编辑', risk: '', plan: {} }
    await first.confirmPlanFlowCard(edited)
    const original = vi.mocked(confirmPlanFlow).mock.calls[0][0]
    expect(first.planFlowUnknown).toBe(true)
    expect(first.planFlowRetryable).toBe(true)

    setActivePinia(createPinia())
    const restored = useChatStore()
    await restored.switchSession(pendingPlan.session_id)
    expect(getPlanFlowPending).toHaveBeenLastCalledWith(pendingPlan.session_id, 'run', 'preview')
    expect(restored.planFlowUnknown).toBe(true)
    await restored.confirmPlanFlowCard({ ...edited, reason: '禁止改写' })
    expect(confirmPlanFlow).toHaveBeenCalledTimes(1)

    vi.mocked(confirmPlanFlow).mockResolvedValueOnce({ code: 200, data: {
      pending: false, status: 'confirmed', save_status: 'saved', plan_version_id: 23,
    } })
    await restored.retryPlanFlow()
    expect(confirmPlanFlow).toHaveBeenLastCalledWith(original)
    expect(restored.messages[restored.messages.length - 1]?.content).toContain('版本 23')
    expect(restored.planFlowUnknown).toBe(false)
  })

  it('有待核对凭据但丢失原载荷时只允许查结果', async () => {
    localStorage.setItem('qtrader.plan-decision.plan-session', JSON.stringify({ execution_id: 'run', interrupt_id: 'preview' }))
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })
    vi.mocked(getPlanFlowPending).mockResolvedValueOnce({ code: 200, data: pendingPlan })
    const store = useChatStore()
    await store.switchSession(pendingPlan.session_id)
    expect(store.planFlowUnknown).toBe(true)
    expect(store.planFlowRetryable).toBe(false)
    await store.retryPlanFlow()
    expect(confirmPlanFlow).not.toHaveBeenCalled()
  })

  it('TOOL_LABELS 覆盖全部后端工具名（中文展示防漏配）', () => {
    for (const name of ALL_TOOL_NAMES) {
      expect(TOOL_LABELS[name], `缺少工具 ${name} 的中文标签`).toBeTruthy()
    }
    expect(Object.keys(TOOL_LABELS).length).toBeGreaterThanOrEqual(ALL_TOOL_NAMES.length)
  })

  it('初始状态正确', () => {
    const store = useChatStore()
    expect(store.sessionId).toBe('')
    expect(store.messages).toEqual([])
    expect(store.streaming).toBe(false)
    expect(store.toolInfos).toEqual([])
  })

  it('addMessage 添加用户消息', () => {
    const store = useChatStore()
    store.addMessage('user', 'hello')
    expect(store.messages.length).toBe(1)
    expect(store.messages[0].role).toBe('user')
    expect(store.messages[0].content).toBe('hello')
  })

  it('addMessage 添加助手消息（含工具调用）', () => {
    const store = useChatStore()
    store.addMessage('assistant', '分析结果', [{ name: 'get_market_quote', label: '实时行情', args: { code: '600519.SH' }, done: true }])
    expect(store.messages.length).toBe(1)
    expect(store.messages[0].role).toBe('assistant')
    expect(store.messages[0].tool_infos?.length).toBe(1)
  })

  it('setStreaming 控制流式状态', () => {
    const store = useChatStore()
    expect(store.streaming).toBe(false)
    store.setStreaming(true)
    expect(store.streaming).toBe(true)
  })

  it('addToolCall 添加工具调用', () => {
    const store = useChatStore()
    store.addToolCall({ name: 'get_market_quote', label: '实时行情', args: { code: '600519.SH' }, done: false })
    expect(store.toolInfos.length).toBe(1)
    expect(store.toolInfos[0].done).toBe(false)
  })

  it('updateToolResult 更新工具状态', () => {
    const store = useChatStore()
    store.addToolCall({ name: 'get_market_quote', label: '实时行情', args: { code: '600519.SH' }, done: false })
    store.updateToolResult('get_market_quote')
    expect(store.toolInfos[0].done).toBe(true)
  })

  it('newSession 清空所有状态', () => {
    const store = useChatStore()
    store.setStreaming(true)
    store.addMessage('user', 'hello')
    store.addToolCall({ name: 'test', label: 'test', args: {}, done: false })
    store.newSession()
    expect(store.sessionId).toBe('')
    expect(store.messages).toEqual([])
    expect(store.streaming).toBe(false)
    expect(store.toolInfos).toEqual([])
  })

  // ── 确认卡存在时抑制消息内按钮（避免双确认框） ──

  const WITH_BLOCK = `预览内容

\`\`\`json
{"interactive_actions": [{"type": "button", "label": "✓ 确认写入", "command": "确认写入 000063.SZ", "style": "primary"}]}
\`\`\`
`

  it('未抑制时解析出消息内按钮', () => {
    const store = useChatStore()
    store.addMessage('assistant', WITH_BLOCK)
    const msg = store.messages[0]
    expect(msg.interactive_actions?.length).toBe(1)
    expect(msg.content).toContain('预览内容')
    expect(msg.content).not.toContain('interactive_actions')
  })

  it('suppressActions=true 时按钮被抑制（确认卡唯一）', () => {
    const store = useChatStore()
    store.addMessage('assistant', WITH_BLOCK, [], true)
    const msg = store.messages[0]
    expect(msg.interactive_actions).toBeUndefined()
    expect(msg.content).toContain('预览内容')
  })

  it('suppressActions=true 时正文标记折叠（确认卡为唯一完整展示）', () => {
    const store = useChatStore()
    store.addMessage('assistant', WITH_BLOCK, [], true)
    expect(store.messages[0].collapseBody).toBe(true)
    store.addMessage('assistant', '普通回复', [], false)
    expect(store.messages[1].collapseBody).toBeUndefined()
  })

  it('无确认卡时正文不折叠（未抑制）', () => {
    const store = useChatStore()
    store.addMessage('assistant', WITH_BLOCK)
    expect(store.messages[0].collapseBody).toBeUndefined()
    expect(store.messages[0].interactive_actions?.length).toBe(1)
  })

  it('不含按钮块的正常消息不受抑制影响', () => {
    const store = useChatStore()
    store.addMessage('assistant', '普通回复', [], true)
    expect(store.messages[0].interactive_actions).toBeUndefined()
    expect(store.messages[0].content).toBe('普通回复')
  })
})

// ── spec 34：对话历史批量管理 ──

const SESSION_A: SessionSummary = { key: 's1', title: '会话A', created_at: '2026-08-01T00:00:00', updated_at: '2026-08-01T12:00:00', msg_count: 1 }
const SESSION_B: SessionSummary = { key: 's2', title: '会话B', created_at: '2026-08-02T00:00:00', updated_at: '2026-08-02T12:00:00', msg_count: 2 }

describe('chatStore 批量管理（spec 34）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('manageMode / selectedSessionKeys 初始状态', () => {
    const store = useChatStore()
    expect(store.manageMode).toBe(false)
    expect(store.selectedSessionKeys).toEqual([])
  })

  it('较慢的列表响应不能覆盖新列表，也不能复活已经清空的会话', async () => {
    const store = useChatStore()
    let resolve!: (v: any) => void
    vi.mocked(fetchSessions).mockReturnValueOnce(new Promise(r => { resolve = r }))
      .mockResolvedValueOnce({ code: 200, data: [SESSION_B] })
    const slow = store.loadSessions()
    await store.loadSessions()
    resolve({ code: 200, data: [SESSION_A] })
    await slow
    expect(store.sessions).toEqual([SESSION_B])
    vi.mocked(fetchSessions).mockReturnValueOnce(new Promise(r => { resolve = r }))
    const beforeClear = store.loadSessions()
    vi.mocked(clearAllSessions).mockResolvedValueOnce({ code: 200, data: null })
    await store.clearAll()
    resolve({ code: 200, data: [SESSION_A] })
    await beforeClear
    expect(store.sessions).toEqual([])
    expect(store.loadingSessions).toBe(false)
  })

  it('同数异项的全选会替换为当前页面可见项', () => {
    const store = useChatStore()
    store.selectedSessionKeys = ['s1']
    store.toggleSelectAllSessions(['s2'])
    expect(store.selectedSessionKeys).toEqual(['s2'])
  })

  it('删除部分失败时核实剩余项，退出已删除的当前会话，只保留未成功的勾选', async () => {
    const store = useChatStore()
    store.sessions = [SESSION_A, SESSION_B]
    store.selectedSessionKeys = ['s1', 's2']
    store.sessionId = 's1'
    store.activeSessionKey = 's1'
    vi.mocked(batchDeleteSessions).mockResolvedValueOnce({
      code: 409, error: '会话正在回复', data: null, deletedKeys: ['s1'], failedKeys: ['s2'],
    })
    vi.mocked(fetchSessions).mockResolvedValueOnce({ code: 200, data: [SESSION_B] })
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [] })
    expect(await store.batchRemoveSessions(['s1', 's2'])).toBe(false)
    expect(store.sessions).toEqual([SESSION_B])
    expect(store.sessionId).toBe('s2')
    expect(store.selectedSessionKeys).toEqual(['s2'])
    expect(store.sessionError).toContain('会话正在回复')
  })

  it('读取失败保留当前会话，随后选择同一会话也会撤销未完成的切换', async () => {
    const store = useChatStore()
    store.activeSessionKey = 's1'
    store.sessionId = 's1'
    let resolve!: (v: any) => void
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 404, error: '会话不存在', data: [] })
      .mockReturnValueOnce(new Promise(r => { resolve = r }))
    await store.switchSession('s2')
    expect(store.sessionError).toContain('会话不存在')
    const slow = store.switchSession('s2')
    await store.switchSession('s1')
    resolve({ code: 200, data: [] })
    await slow
    expect(store.sessionId).toBe('s1')
  })

  it('toggleManageMode 切换模式并清空选中', () => {
    const store = useChatStore()
    store.manageMode = true
    store.selectedSessionKeys = ['s1']
    store.toggleManageMode()
    expect(store.manageMode).toBe(false)
    expect(store.selectedSessionKeys).toEqual([])
    store.toggleManageMode()
    expect(store.manageMode).toBe(true)
    expect(store.selectedSessionKeys).toEqual([])
  })

  it('toggleSessionSelected 勾选/取消勾选单个会话', () => {
    const store = useChatStore()
    store.toggleSessionSelected('s1')
    store.toggleSessionSelected('s2')
    expect(store.selectedSessionKeys).toEqual(['s1', 's2'])
    store.toggleSessionSelected('s1')
    expect(store.selectedSessionKeys).toEqual(['s2'])
  })

  it('toggleSelectAllSessions 全选/取消全选（含空列表边界）', () => {
    const store = useChatStore()
    store.toggleSelectAllSessions(['s1', 's2'])
    expect(store.selectedSessionKeys).toEqual(['s1', 's2'])
    store.toggleSelectAllSessions(['s1', 's2'])
    expect(store.selectedSessionKeys).toEqual([])
    // 部分选中时再次全选 → 全选
    store.toggleSessionSelected('s1')
    store.toggleSelectAllSessions(['s1', 's2'])
    expect(store.selectedSessionKeys).toEqual(['s1', 's2'])
    // 空列表边界：不误判为"已全选"
    store.toggleSelectAllSessions([])
    expect(store.selectedSessionKeys).toEqual([])
  })

  it('clearSelection 清空选中', () => {
    const store = useChatStore()
    store.selectedSessionKeys = ['s1', 's2']
    store.clearSelection()
    expect(store.selectedSessionKeys).toEqual([])
  })

  it('batchRemoveSessions 空列表直接成功且不调 API', async () => {
    const store = useChatStore()
    const ok = await store.batchRemoveSessions([])
    expect(ok).toBe(true)
    expect(vi.mocked(batchDeleteSessions)).not.toHaveBeenCalled()
  })

  it('batchRemoveSessions 成功：调 API、刷新列表、清空选中', async () => {
    vi.mocked(fetchSessions).mockResolvedValue({ code: 200, data: [SESSION_B] })
    vi.mocked(batchDeleteSessions).mockResolvedValue({ code: 200, data: null })
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })

    const store = useChatStore()
    store.sessions = [SESSION_A, SESSION_B]
    store.manageMode = true
    store.selectedSessionKeys = ['s1', 's2']

    const ok = await store.batchRemoveSessions(['s1', 's2'])
    expect(ok).toBe(true)
    expect(vi.mocked(batchDeleteSessions)).toHaveBeenCalledWith(['s1', 's2'])
    expect(store.selectedSessionKeys).toEqual([])
    // 列表已刷新（API 返回只剩 s2）
    expect(store.sessions.map(s => s.key)).toEqual(['s2'])
  })

  it('batchRemoveSessions 删除当前会话后自动切换到最新会话', async () => {
    vi.mocked(fetchSessions).mockResolvedValue({ code: 200, data: [SESSION_A] })
    vi.mocked(batchDeleteSessions).mockResolvedValue({ code: 200, data: null })
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })

    const store = useChatStore()
    store.sessions = [SESSION_A, SESSION_B]
    store.sessionId = 's2'
    store.activeSessionKey = 's2'

    const ok = await store.batchRemoveSessions(['s2'])
    expect(ok).toBe(true)
    // 当前会话 s2 已被删 → 自动切到刷新后列表首个会话 s1
    expect(store.sessionId).toBe('s1')
    expect(vi.mocked(fetchSessionMessages)).toHaveBeenCalledWith('s1')
  })

  it('batchRemoveSessions 失败：返回 false 且不改列表、不清选中', async () => {
    vi.mocked(batchDeleteSessions).mockResolvedValue({ code: 500, data: null })
    const store = useChatStore()
    store.sessions = [SESSION_A]
    store.selectedSessionKeys = ['s1']
    const ok = await store.batchRemoveSessions(['s1'])
    expect(ok).toBe(false)
    expect(store.sessions.map(s => s.key)).toEqual(['s1'])
    expect(store.selectedSessionKeys).toEqual(['s1'])
  })

  it('已删除的目标晚到消息不能再打开该会话', async () => {
    const store = useChatStore()
    store.sessionId = 's1'
    store.activeSessionKey = 's1'
    store.sessions = [SESSION_A, SESSION_B]
    let resolve!: (result: any) => void
    vi.mocked(fetchSessionMessages).mockReturnValueOnce(new Promise(r => { resolve = r }))
    const reading = store.switchSession('s2')
    vi.mocked(batchDeleteSessions).mockResolvedValueOnce({ code: 200, data: null })
    vi.mocked(fetchSessions).mockResolvedValueOnce({ code: 200, data: [SESSION_A] })
    await store.batchRemoveSessions(['s2'])
    resolve({ code: 200, data: [] })
    await reading
    expect(store.sessionId).toBe('s1')
  })

  it('清空部分成功时核对存留会话，显示失败原因和数量', async () => {
    const store = useChatStore()
    store.sessionId = 's1'
    store.activeSessionKey = 's1'
    store.sessions = [SESSION_A, SESSION_B]
    store.selectedSessionKeys = ['s1', 's2']
    vi.mocked(clearAllSessions).mockResolvedValueOnce({
      code: 500, data: null, error: '文件被占用', deletedKeys: ['s1'], failedCount: 1,
    })
    vi.mocked(fetchSessions).mockResolvedValueOnce({ code: 200, data: [SESSION_B] })
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [] })
    expect(await store.clearAll()).toBe(false)
    expect(store.sessionId).toBe('s2')
    expect(store.sessions).toEqual([SESSION_B])
    expect(store.selectedSessionKeys).toEqual(['s2'])
    expect(store.sessionError).toContain('已删除 1 条')
    expect(store.sessionError).toContain('文件被占用')
  })

  it('clearAll 成功：调 API、清空列表、退出管理模式', async () => {
    vi.mocked(clearAllSessions).mockResolvedValue({ code: 200, data: null })
    const store = useChatStore()
    store.sessions = [SESSION_A, SESSION_B]
    store.sessionId = 's1'
    store.manageMode = true
    store.selectedSessionKeys = ['s1']

    const ok = await store.clearAll()
    expect(ok).toBe(true)
    expect(vi.mocked(clearAllSessions)).toHaveBeenCalledTimes(1)
    expect(store.sessions).toEqual([])
    expect(store.sessionId).toBe('')
    expect(store.manageMode).toBe(false)
    expect(store.selectedSessionKeys).toEqual([])
  })

  it('clearAll 失败：返回 false 且保持列表', async () => {
    vi.mocked(clearAllSessions).mockResolvedValue({ code: 500, data: null })
    const store = useChatStore()
    store.sessions = [SESSION_A, SESSION_B]
    const ok = await store.clearAll()
    expect(ok).toBe(false)
    expect(store.sessions.length).toBe(2)
  })
})

// ── 意图澄清（clarify 事件） ──

function sseStream(...chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder()
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })
}

const CLARIFY_SSE = [
  'event: clarify\ndata: ' + JSON.stringify({
    question: '你想了解哪方面？',
    options: [
      { label: '大盘走势', command: '看一下今天大盘和板块' },
      { label: '我的持仓', command: '分析我的持仓表现' },
    ],
    allow_free_input: true,
  }) + '\n\n',
  'event: done\ndata: {"reason":"clarify","stats":{"llm_calls":1,"tool_calls":0}}\n\n',
].join('')

describe('chatStore 意图澄清', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(chatStream).mockReset()
  })

  it('取消时保存同一份分析过程，旧格式原文片段不写进答复', async () => {
    const store = useChatStore()
    const process = { steps: ['已核对分时。'], sources: ['QMT · 分时行情'] }
    const frames = [
      ['meta', { session_id: 'history', trace_id: 'trace-parallel' }],
      ['agent_reasoning', { id: 'sub-2', delta: '原文' }],
      ['turn_progress', { summary: '正在核对分时。' }],
      ['done', { reason: 'cancelled', process }],
    ].map(([evt, data]) => 'event: ' + evt + '\ndata: ' + JSON.stringify(data) + '\n\n')
    vi.mocked(chatStream).mockResolvedValueOnce(new Response(sseStream(...frames)))
    await store.sendMessage('分析')
    expect(store.messages[1]).toMatchObject({ content: '本轮已停止。', delivery: { process } })
    expect(store.messages[1]).not.toHaveProperty('agent_reasoning')
    expect(store.turnProgress).toBe('')
  })

  it('结束帧和历史使用相同的过程与图表，换轮时保持归属', async () => {
    const store = useChatStore()
    const outcomes = [{ kind: 'analysis', status: 'completed' }]
    const process = { steps: ['已核对同日开收。'], sources: ['通达信日线'] }
    const chart = {
      type: 'bar' as const, title: '对照', date: '2026-11-21', basis: '当日收盘相对开盘',
      unit: '%' as const, labels: ['甲', '乙'], series: [{ name: '涨跌幅', values: [1, -2] }],
    }
    vi.mocked(chatStream).mockResolvedValueOnce(new Response(sseStream(
      'event: meta\ndata: {"session_id":"s","trace_id":"chart-trace"}\n\n',
      'event: chunk\ndata: {"content":"走势分化"}\n\n',
      'event: done\ndata: ' + JSON.stringify({ reason: 'stop', process, chart, outcomes }) + '\n\n',
    )))
    await store.sendMessage('核对')
    expect(store.messages[1]).toMatchObject({ content: '走势分化', delivery: { process, chart, outcomes } })
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'assistant', content: '旧记录' },
      { role: 'assistant', content: '核对完毕', completion: { process, chart, outcomes } },
    ] })
    await store.switchSession('another')
    expect(store.messages[0].delivery).toBeUndefined()
    expect(store.messages[1].delivery).toEqual({ process, chart, outcomes })
  })

  it('同名工具并行返回时，重试和终态只更新对应调用', async () => {
    const frames = [
      ['meta', { session_id: 'quotes', trace_id: 'trace-quotes' }],
      ['turn_progress', { stage: 'evidence', summary: '正在核对两个指数的分时。' }],
      ['thinking', { content: 'legacy internal data' }],
      ['tool', { name: 'get_intraday_data', task_id: 1, call_id: 'first', args: { code: '000905.SH' } }],
      ['tool', { name: 'get_intraday_data', task_id: 1, call_id: 'second', args: { code: '399005.SZ' } }],
      ['tool_progress', { name: 'get_intraday_data', task_id: 1, call_id: 'first', attempt: 2,
        step: '正在重试', summary: '分时读取正在进行第 2 次调用。' }],
      ['tool_result', { name: 'get_intraday_data', task_id: 1, call_id: 'first', ok: true, attempts: 2,
        evidence_span_id: 'evidence-first' }],
      ['tool_result', { name: 'get_intraday_data', task_id: 1, call_id: 'second', ok: false, attempts: 1,
        summary: '399005.SZ 未取得分时', evidence_span_id: 'evidence-second' }],
      ['chunk', { content: '本轮分析' }],
      ['done', { reason: 'stop', process: { steps: ['分时读取曾重试。'], sources: [] } }],
    ].map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`)
    vi.mocked(chatStream).mockResolvedValue(new Response(sseStream(...frames)))

    const store = useChatStore()
    await store.sendMessage('比较两个指数的分时')

    expect(store.messages[store.messages.length - 1]?.tool_infos).toMatchObject([
      { args: { code: '000905.SH' }, done: true, ok: true, attempts: 2, evidence_span_id: 'evidence-first' },
      { args: { code: '399005.SZ' }, done: true, ok: false, attempts: 1, summary: '399005.SZ 未取得分时' },
    ])
    expect(store.messages[store.messages.length - 1]?.delivery?.process?.steps).toEqual(['分时读取曾重试。'])
    expect(store.turnProgress).toBe('')
  })

  it('重放失败回合时保留已记录的摘要，下一轮独立接收', async () => {
    const saved = { steps: ['已读取行情。'], sources: [] }
    const meta = { session_id: 's1', trace_id: 'replayed', replayed: true }
    vi.mocked(chatStream).mockResolvedValueOnce(new Response(sseStream(
      `event: meta\ndata: ${JSON.stringify(meta)}\n\n`,
      'event: error\ndata: {"message":"本轮读取失败。"}\n\nevent: done\ndata: ' + JSON.stringify({ reason: 'error', process: saved }) + '\n\n',
    )))
    const store = useChatStore()
    await store.sendMessage('核对行情')
    expect(store.messages[1]).toMatchObject({ trace_id: meta.trace_id, delivery: { process: saved } })

    vi.mocked(chatStream).mockResolvedValueOnce(new Response(sseStream(
      'event: meta\ndata: {"session_id":"s1","trace_id":"next"}\n\n',
      'event: chunk\ndata: {"content":"第二轮答复"}\n\nevent: done\ndata: {"reason":"stop"}\n\n',
    )))
    await store.sendMessage('继续')
    expect(store.messages[3].delivery?.process).toBeUndefined()
  })

  it('中途断连时保留已知过程，并把没有返回的调用留作待核对', async () => {
    vi.mocked(chatStream).mockResolvedValueOnce(new Response(sseStream(
      'event: meta\ndata: {"session_id":"s1","trace_id":"interrupted"}\n\n',
      'event: tool\ndata: {"name":"get_market_quote","progress":{"id":"quote-1","title":"实时行情","state":"running","tool":{"name":"get_market_quote"}}}\n\n',
      'event: turn_progress\ndata: {"progress":{"id":"scope-1","title":"确认问题","state":"done"}}\n\n',
    )))
    const store = useChatStore()
    await store.sendMessage('查询行情')
    expect(store.messages[1].delivery?.process?.entries).toMatchObject([
      { id: 'quote-1', state: 'unconfirmed' },
      { id: 'scope-1', state: 'done' },
    ])
    expect(store.processEntries).toEqual([])
  })

  it('当前轮发送后，迟到的历史响应不覆盖提问或会话标识', async () => {
    let resolveHistory!: (result: Awaited<ReturnType<typeof fetchSessionMessages>>) => void
    vi.mocked(fetchSessionMessages).mockImplementationOnce(() => new Promise(resolve => { resolveHistory = resolve }))
    vi.mocked(chatStream).mockResolvedValue(new Response(sseStream(
      'event: meta\ndata: {"session_id":"active-turn","trace_id":"current-trace"}\n\n',
      'event: chunk\ndata: {"content":"当前答复"}\n\nevent: done\ndata: {"reason":"stop"}\n\n',
    )))
    const store = useChatStore()
    const previous = store.switchSession('historical-session')

    await store.sendMessage('当前提问')
    resolveHistory({ code: 200, data: [{ role: 'user', content: '历史提问' }] })
    await previous

    expect(store.sessionId).toBe('active-turn')
    expect(store.messages.map(message => message.content)).toEqual(['当前提问', '当前答复'])
  })

  it('从历史恢复卡片，分块读取续接状态并清除已经答复的卡片', async () => {
    const card = { id: 'clarification-1', question: '请补充股票代码', options: [], allow_free_input: true }
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [], clarifications: [card] })
    const store = useChatStore()
    await store.switchSession('session-1')
    expect(store.clarifications).toEqual([card])

    vi.mocked(chatStream).mockResolvedValue(new Response(sseStream(
      'event: chunk\ndata: {"content":"已查询"}\n\nevent: done\n',
      'data: {"reason":"stop","clarifications":[]}\n\n',
    )))
    await store.sendMessage('600519', card.id)
    expect(chatStream).toHaveBeenCalledWith('600519', 'session-1', expect.any(AbortSignal), card.id)
    expect(store.clarifications).toEqual([])
    expect(store.messages[store.messages.length - 1]?.content).toBe('已查询')
  })

  it('同一请求仍在运行时保留服务器签发的会话编号', async () => {
    vi.mocked(chatStream).mockResolvedValue(new Response(JSON.stringify({
      session_id: 'original-session', trace_id: 'original-trace', error: '原回合已受理',
    }), { status: 409 }))
    const store = useChatStore()
    await store.sendMessage('查行情')
    expect(store.sessionId).toBe('original-session')
    expect(store.messages[store.messages.length - 1]).toMatchObject({
      content: '原回合已受理', trace_id: 'original-trace',
    })
  })

  it('收到 clarify 事件时挂起澄清请求', async () => {
    vi.mocked(chatStream).mockResolvedValue({
      ok: true,
      body: sseStream(CLARIFY_SSE),
    } as any)

    const store = useChatStore()
    await store.sendMessage('看看情况')

    expect(store.clarifyRequest).not.toBeNull()
    expect(store.clarifyRequest!.question).toBe('你想了解哪方面？')
    expect(store.clarifyRequest!.options).toHaveLength(2)
    expect(store.clarifyRequest!.allow_free_input).toBe(true)
  })

  it('澄清轮不插入空的助手消息', async () => {
    vi.mocked(chatStream).mockResolvedValue({
      ok: true,
      body: sseStream(CLARIFY_SSE),
    } as any)

    const store = useChatStore()
    await store.sendMessage('看看情况')

    const assistants = store.messages.filter(m => m.role === 'assistant')
    expect(assistants).toHaveLength(0)
  })

  it('发出新消息时清空上一轮的澄清请求', async () => {
    vi.mocked(chatStream).mockResolvedValue({
      ok: true,
      body: sseStream(CLARIFY_SSE),
    } as any)

    const store = useChatStore()
    await store.sendMessage('看看情况')
    expect(store.clarifyRequest).not.toBeNull()

    vi.mocked(chatStream).mockResolvedValue({
      ok: true,
      body: sseStream('event: chunk\ndata: {"content":"好的"}\n\nevent: done\ndata: {"reason":"stop"}\n\n'),
    } as any)
    await store.sendMessage('看一下今天大盘和板块')

    expect(store.clarifyRequest).toBeNull()
  })

  it('未收到 clarify 事件时保持为空', async () => {
    vi.mocked(chatStream).mockResolvedValue({
      ok: true,
      body: sseStream('event: chunk\ndata: {"content":"直接回答"}\n\nevent: done\ndata: {"reason":"stop"}\n\n'),
    } as any)

    const store = useChatStore()
    await store.sendMessage('茅台多少钱')

    expect(store.clarifyRequest).toBeNull()
    expect(store.messages.some(m => m.role === 'assistant')).toBe(true)
  })
})
