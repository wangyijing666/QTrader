import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, h } from 'vue'
import type { SessionSummary } from '@/types'

// ── Mock DOMPurify ──
vi.mock('dompurify', () => ({
  default: { sanitize: (s: string) => s },
}))

// ── Mock Modal component (render-function based so slots work without template compiler) ──
vi.mock('@/components/common/Modal.vue', () => ({
  default: {
    name: 'Modal',
    props: ['show', 'title'],
    emits: ['update:show'],
    setup(props: { show: boolean }, { slots }: { slots: Record<string, () => any> }) {
      return () =>
        props.show
          ? h('div', { class: 'modal-stub' }, [
              slots.header ? slots.header() : null,
              slots.default ? slots.default() : null,
            ])
          : null
    },
  },
}))

// ── Mock API modules ──
vi.mock('@/api/chat', () => ({
  chatStream: vi.fn(),
  requestTurnCancellation: vi.fn(),
  fetchSessions: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  deleteSession: vi.fn().mockResolvedValue({ code: 200, data: null }),
  renameSession: vi.fn().mockResolvedValue({ code: 200, data: null }),
  fetchSessionMessages: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  clearAllSessions: vi.fn().mockResolvedValue({ code: 200, data: null }),
  batchDeleteSessions: vi.fn().mockResolvedValue({ code: 200, data: null }),
}))

vi.mock('@/api/plans', () => ({
  confirmPlanFlow: vi.fn(),
  getPlanFlowPending: vi.fn().mockResolvedValue({ code: 200, data: { pending: false } }),
}))

// ── Mock interactiveActions ──
vi.mock('@/utils/interactiveActions', () => ({
  parseInteractiveActions: vi.fn(() => null),
}))

// ── Import component under test ──
import AiChatPanel from '../AiChatPanel.vue'
import { useChatStore } from '@/stores/chat'
import { chatStream, requestTurnCancellation, fetchSessions, fetchSessionMessages, batchDeleteSessions, clearAllSessions, renameSession } from '@/api/chat'
import { getTraceReview } from '@/api/metrics'
import { getExecution, type ExecutionDetail } from '@/api/observability'

vi.mock('@/api/metrics', () => ({ getTraceReview: vi.fn() }))
vi.mock('@/api/observability', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/observability')>(),
  getExecution: vi.fn().mockRejectedValue({
    isAxiosError: true,
    response: { status: 404, data: { code: 404, msg: '执行不存在' } },
  }),
  getExecutionSpans: vi.fn().mockResolvedValue({ items: [], next_cursor: null }),
  getExecutionClarifications: vi.fn().mockResolvedValue({ items: [], next_after_seq: null }),
}))

describe('AiChatPanel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    vi.mocked(fetchSessions).mockReset().mockResolvedValue({ code: 200, data: [] })
    vi.mocked(fetchSessionMessages).mockReset().mockResolvedValue({ code: 200, data: [] })
  })

  // ── Helper: shallow-mount the panel ──
  function mountPanel(opts?: { shallow?: boolean }) {
    const shallow = opts?.shallow !== false  // default true
    return mount(AiChatPanel, {
      shallow,
      // Attach to DOM so .find() works
      attachTo: document.body,
    })
  }

  it('收起面板不丢失进行中的答复，重开仍停在所选对话', async () => {
    const store = useChatStore()
    store.sessionId = 'viewed'
    store.activeSessionKey = 'viewed'
    store.streaming = true
    store.streamingContent = '正在分析'
    vi.mocked(fetchSessions).mockResolvedValue({ code: 200, data: [
      { key: 'latest', title: '另一条', created_at: '2026-12-18', updated_at: '2026-12-18', msg_count: 1 },
    ] })
    const first = mountPanel()
    await flushPromises()
    first.unmount()
    expect(store.streaming).toBe(true)
    expect(store.streamingContent).toBe('正在分析')
    store.streaming = false
    const second = mountPanel()
    await flushPromises()
    expect(store.sessionId).toBe('viewed')
    expect(fetchSessionMessages).not.toHaveBeenCalled()
    second.unmount()
  })

  it('首次恢复尚未完成时新建对话，不可自动回到历史', async () => {
    let resolve!: (value: any) => void
    vi.mocked(fetchSessions).mockReturnValueOnce(new Promise(r => { resolve = r }))
    const wrapper = mountPanel()
    useChatStore().newSession()
    resolve({ code: 200, data: [{ key: 'latest', title: '历史' }] })
    await flushPromises()
    expect(fetchSessionMessages).not.toHaveBeenCalled()
    expect(useChatStore().sessionId).toBe('')
    wrapper.unmount()
  })

  it('粘贴图片只预览，移除后保留文字', async () => {
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:sample')
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const wrapper = mountPanel()
    const input = wrapper.get('textarea')
    await input.setValue('我已经写好的问题')
    const image = new File(['pixels'], '行情.png', { type: 'image/png' })
    const paste = new Event('paste', { bubbles: true, cancelable: true })
    Object.defineProperty(paste, 'clipboardData', { value: { files: [image], items: [] } })
    input.element.dispatchEvent(paste)
    await nextTick()
    expect(paste.defaultPrevented).toBe(true)
    expect(wrapper.get('img[alt="待发送图片预览"]').attributes('src')).toBe('blob:sample')
    expect(chatStream).not.toHaveBeenCalled()
    await wrapper.get('button[aria-label="移除图片 1"]').trigger('click')
    expect(wrapper.find('img[alt="待发送图片预览"]').exists()).toBe(false)
    expect(input.element.value).toBe('我已经写好的问题')
    expect(revoke).toHaveBeenCalledWith('blob:sample')
    wrapper.unmount()
  })

  it('每条最多五张，超限保留整组，移除中间一张后继续添加', async () => {
    const create = vi.spyOn(URL, 'createObjectURL').mockImplementation(() => 'blob:preview')
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const wrapper = mountPanel()
    const picker = wrapper.get('input[type=file]')
    expect(picker.attributes('multiple')).toBeDefined()
    const files = Array.from({ length: 6 }, (_, i) => new File(['pixels'], `图${i+1}.png`, { type: 'image/png' }))
    async function choose(batch: File[]) {
      Object.defineProperty(picker.element, 'files', { configurable: true, value: batch })
      await picker.trigger('change')
    }
    await choose(files.slice(0, 5))
    expect(wrapper.findAll('.image-draft img')).toHaveLength(5)
    await choose(files.slice(5))
    expect(wrapper.get('[role=alert]').text()).toContain('5 张')
    expect(wrapper.findAll('.image-draft img')).toHaveLength(5)
    await wrapper.findAll('.image-draft button')[1].trigger('click')
    await choose(files.slice(5))
    expect(wrapper.get('.image-draft').text()).not.toContain('图2.png')
    expect(wrapper.get('.image-draft').text()).toContain('图6.png')
    expect(chatStream).not.toHaveBeenCalled()
    wrapper.unmount()
    create.mockRestore()
    revoke.mockRestore()
  })

  it('空对话展示自然语言的板块联网查询示例', () => {
    const wrapper = mountPanel()
    expect(wrapper.text()).toContain('联网查一下储能板块近期走势')
    wrapper.unmount()
  })

  it('显示一条实时状态，仍可进入实时轨迹', async () => {
    const store = useChatStore()
    store.sessionId = 'active-session'
    store.addMessage('user', '并行分析两个指数')
    store.setStreaming(true)
    store.activeTraceId = 'a'.repeat(32)
    store.turnProgress = '正在对照行情复核结论。'
    const wrapper = mountPanel()
    expect(wrapper.findAll('[role="status"]')).toHaveLength(1)
    expect(wrapper.get('[role="status"]').text()).toContain('正在对照行情复核结论。')
    expect(wrapper.find('details.analysis-process').exists()).toBe(false)

    await wrapper.get('.turn-progress button').trigger('click')
    expect(wrapper.getComponent({ name: 'TraceDrawer' }).props('traceId')).toBe(store.activeTraceId)
    expect(getTraceReview).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('历史答复只有一个分析过程，并默认折叠', async () => {
    const process = { steps: ['已按相同交易日核对两份资料。', '已复核同一窗口的涨跌。'], sources: ['QMT · 分时行情'] }
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'assistant', content: '旧答复', thinking: '旧模型原文' },
      { role: 'assistant', content: '已完成核对。', completion: { process, coverage: 'partial' } },
    ] })
    await useChatStore().switchSession('history-with-summary')
    const wrapper = mountPanel({ shallow: false })
    const blocks = wrapper.findAll('details.analysis-process')
    expect(blocks).toHaveLength(1)
    expect(blocks[0].attributes('open')).toBeUndefined()
    expect(blocks[0].get('summary').text()).toBe('分析过程')
    expect(blocks[0].get('p').text()).toBe(process.steps[0])
    expect(blocks[0].text()).toContain('资料来自 QMT')
    expect(blocks[0].text()).toContain('部分完成')
    expect(wrapper.text()).not.toContain('旧模型原文')
    expect(wrapper.find('.chat-chart').exists()).toBe(false)
    wrapper.unmount()
  })

  it('工具详情收进同一个分析过程的执行轨迹', () => {
    const store = useChatStore()
    store.addMessage('assistant', '已取得可核对的结论。', [{
      name: 'get_intraday_data', label: '单日分时', args: { code: '399001.SZ' },
      done: true, ok: false, summary: '未取得分时',
    }], false, { llm_calls: 2, tool_calls: 1 }, 'a'.repeat(32))
    const wrapper = mountPanel()
    expect(wrapper.findAll('details.analysis-process')).toHaveLength(1)
    expect(wrapper.get('details.analysis-process').attributes('open')).toBeUndefined()
    expect(wrapper.get('.turn-footer').text()).not.toContain('未取得分时')
    expect(wrapper.get('.turn-footer button').text()).toContain('查看轨迹')
    wrapper.unmount()
  })

  it('执行过程实时展开，工具结果就地更新，结束后仍可展开核对', async () => {
    const encoder = new TextEncoder()
    let stream!: ReadableStreamDefaultController<Uint8Array>
    vi.mocked(chatStream).mockResolvedValueOnce(new Response(new ReadableStream({
      start(controller) { stream = controller },
    })))
    const send = (event: string, data: unknown) => {
      stream.enqueue(encoder.encode('event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n'))
    }
    const first = { id: 'first', title: '单日分时行情 · 000905.SH', state: 'running',
      tool: { name: 'get_intraday_data', parameters: [{ label: '标的', value: '000905.SH' }] } }
    const second = { id: 'second', title: '单日分时行情 · 399005.SZ', state: 'running',
      tool: { name: 'get_intraday_data', parameters: [{ label: '标的', value: '399005.SZ' }] } }
    const wrapper = mountPanel({ shallow: false })
    await wrapper.get('textarea').setValue('比较两个指数')
    await wrapper.get('button[aria-label="发送消息"]').trigger('click')
    send('meta', { session_id: 'live-activity', trace_id: 'timeline-trace' })
    send('tool', { name: 'get_intraday_data', call_id: first.id, progress: first })
    send('tool', { name: 'get_intraday_data', call_id: second.id, progress: second })
    const done = { ...second, state: 'done', summary: '返回 40 条分时记录。',
      tool: { ...second.tool, duration_ms: 540 } }
    send('tool_result', { name: 'get_intraday_data', call_id: second.id, progress: done })
    await flushPromises()

    const live = wrapper.get<HTMLDetailsElement>('details.live-process')
    expect(live.element.open).toBe(true)
    const tools = live.findAll('details.activity-tool')
    expect(tools).toHaveLength(2)
    expect(tools[0].get('summary').text()).toContain('执行中')
    expect(tools[1].get('summary').text()).toContain('已返回')
    expect(tools[1].get('summary').text()).toContain('540 毫秒')
    expect(tools[1].text()).toContain('返回 40 条分时记录。')
    await tools[1].get('summary').trigger('click')
    expect(tools[1].get('dl').text()).toContain('399005.SZ')

    const stopped = { ...first, state: 'stopped', summary: '停止前尚未取得结果。' }
    send('done', { reason: 'cancelled', process: { entries: [stopped, done] } })
    stream.close()
    await flushPromises()
    const closed = wrapper.get<HTMLDetailsElement>('details.analysis-process')
    expect(closed.element.open).toBe(false)
    expect(closed.get('summary').text()).toBe('查看本轮过程')
    expect(closed.findAll('details.activity-tool').map(row => row.get('summary').text())).toEqual([
      expect.stringContaining('已停止'), expect.stringContaining('已返回'),
    ])
    wrapper.unmount()
  })

  it('点击停止后等待服务端确认，并恢复发送按钮', async () => {
    const traceId = 'a'.repeat(32)
    const encoder = new TextEncoder()
    let stream!: ReadableStreamDefaultController<Uint8Array>
    vi.mocked(chatStream).mockResolvedValueOnce(new Response(new ReadableStream({
      start(controller) {
        stream = controller
        controller.enqueue(encoder.encode(`event: meta\ndata: {"session_id":"s1","trace_id":"${traceId}"}\n\n`))
      },
    })))
    vi.mocked(requestTurnCancellation).mockResolvedValueOnce(new Response(null, { status: 202 }))
    const wrapper = mountPanel()
    await wrapper.get('textarea').setValue('正在执行')
    await wrapper.get('button[aria-label="发送消息"]').trigger('click')
    await flushPromises()
    stream.enqueue(encoder.encode('event: turn_progress\ndata: {"stage":"routing","summary":"正在确认问题范围。"}\n\n'))
    await flushPromises()
    expect(wrapper.get('.turn-progress [role="status"]').text()).toBe('正在确认问题范围。')
    await wrapper.get('button[aria-label="停止本轮回复"]').trigger('click')
    await flushPromises()
    expect(requestTurnCancellation).toHaveBeenCalledWith('s1', traceId)
    expect(wrapper.text()).toContain('正在停止本轮回复')
    expect(wrapper.get('button[aria-label="停止本轮回复"]').attributes('disabled')).toBeDefined()
    stream.enqueue(encoder.encode('event: done\ndata: {"reason":"cancelled","message":"本轮已停止。","process":{"steps":["已核对本轮范围。"],"sources":[]}}\n\n'))
    stream.close()
    await flushPromises()
    const { messages } = useChatStore()
    expect(messages[messages.length - 1]).toMatchObject({
      content: '本轮已停止。', trace_id: traceId, delivery: { process: { steps: ['已核对本轮范围。'] } },
    })
    expect(wrapper.get('details.analysis-process').attributes('open')).toBeUndefined()
    expect(wrapper.get('button[aria-label="发送消息"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('从历史回复打开相同 Trace，并在关闭后保留聊天', async () => {
    const id = 'a'.repeat(32)
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'user', content: '查报价' }, { role: 'assistant', content: '这是报价', trace_id: id,
        stats: { tool_calls: 1, observed_tool_calls: 3 } },
    ] })
    vi.mocked(getTraceReview).mockResolvedValue({
      trace: { trace_id: id, event_count: 0, events: [], summary: null },
      tree: { trace_id: id, event_count: 0, span_count: 0, truncated: false, root: null },
    })
    const wrapper = mountPanel({ shallow: false })
    await useChatStore().switchSession('trace-session')
    await flushPromises()
    await wrapper.get('textarea').setValue('保留这条草稿')
    expect(wrapper.text()).not.toContain('已采集工具')
    wrapper.get<HTMLDetailsElement>('details.analysis-process').element.open = true
    await wrapper.get('.turn-trace-button').trigger('click')
    await flushPromises()
    expect(getTraceReview).toHaveBeenCalledWith(id)
    expect(wrapper.get('.turn-trace-button').attributes('aria-expanded')).toBe('true')
    const review = wrapper.get('.ai-panel [role="region"][aria-label="本轮执行回溯"]')
    expect(wrapper.get('.turn-trace-button').attributes('aria-controls')).toBe(review.attributes('id'))
    expect(review.get('.trace-question').text()).toContain('查报价')
    expect(review.get('.trace-sub').text()).toBe(id)
    expect(review.text()).toContain('归档文件已不在本机')
    await review.get('.trace-return').trigger('click')
    await nextTick()
    expect(document.body.querySelector('.trace-panel')).toBeNull()
    expect(wrapper.get('.turn-trace-button').attributes('aria-expanded')).toBe('false')
    expect(document.activeElement).toBe(wrapper.get('.turn-trace-button').element)
    expect(wrapper.text()).toContain('这是报价')
    expect(wrapper.get('textarea').element.value).toBe('保留这条草稿')
    wrapper.unmount()
  })

  it('早期历史回复缺少绑定时直接展示原回复', async () => {
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'user', content: '旧问题' }, { role: 'assistant', content: '旧回复' },
    ] })
    const wrapper = mountPanel({ shallow: false })
    await useChatStore().switchSession('old-history')
    await flushPromises()
    expect(wrapper.text()).toContain('旧回复')
    expect(wrapper.find('.turn-footer').exists()).toBe(false)
    expect(wrapper.find('.turn-trace-button').exists()).toBe(false)
    expect(getTraceReview).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('从历史发起轮打开实际恢复的澄清，并能返回原轨迹', async () => {
    const first = 'c'.repeat(32)
    const resumed = 'd'.repeat(32)
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'user', content: '查实时价' }, { role: 'assistant', content: '请补标的', trace_id: first },
      { role: 'user', content: '600519' }, { role: 'assistant', content: '报价已返回', trace_id: resumed,
        resumed_clarifications: [{ clarification_id: 'clarify-a', origin_trace_id: first, task_id: 2 }] },
    ] })
    vi.mocked(getTraceReview).mockImplementation(async id => ({
      trace: { trace_id: id, event_count: 1, events: [], summary: null },
      tree: { trace_id: id, event_count: 1, span_count: 0, truncated: false, root: null },
    }))
    const wrapper = mountPanel({ shallow: false })
    await useChatStore().switchSession('clarification-history')
    await flushPromises()
    await wrapper.findAll('.turn-trace-button')[0].trigger('click')
    await flushPromises()
    await wrapper.get('.trace-continuation').trigger('click')
    await flushPromises()
    expect(wrapper.get('.trace-sub').text()).toBe(resumed)
    expect(wrapper.get('.trace-question').text()).toContain('600519')
    await wrapper.get('.trace-back').trigger('click')
    await flushPromises()
    expect(wrapper.get('.trace-sub').text()).toBe(first)
    wrapper.unmount()
  })

  it('沿新版证据回查发起轮，切换会话时取消旧正文入口的读取', async () => {
    const first = '8'.repeat(32)
    const resumed = '9'.repeat(32)
    const timestamp = '2026-11-18T01:22:00Z'
    const resumedDetail: ExecutionDetail = {
      trace_id: resumed, session_id: 'source-session', origin_trace_id: first, task_run_id: null,
      index_run_id: null, plan_execution_id: null, entrypoint: 'chat.web', record_version: 2,
      status: 'succeeded', outcome: 'completed', evidence_state: 'complete', error_code: null,
      started_at: timestamp, heartbeat_at: timestamp, finished_at: timestamp,
      code_version: 'fixture', config_fingerprint: 'fixture-config', otel_trace_id: null, otel_span_id: null, missing: [],
    }
    const wrapper = mountPanel({ shallow: false })
    await flushPromises()
    vi.mocked(fetchSessionMessages)
      .mockResolvedValueOnce({ code: 200, data: [
        { role: 'user', content: '请查行情' },
        { role: 'assistant', content: '哪个标的？', trace_id: first },
        { role: 'user', content: '600519' },
        { role: 'assistant', content: '核对完成', trace_id: resumed },
      ] })
      .mockResolvedValueOnce({ code: 200, data: [{ role: 'assistant', content: '另一会话的回复' }] })
    vi.mocked(getTraceReview).mockImplementation(async id => ({
      trace: { trace_id: id, event_count: 0, events: [], summary: null },
      tree: { trace_id: id, event_count: 0, span_count: 0, truncated: false, root: null },
    }))
    let resolveOrigin!: (result: ExecutionDetail) => void
    vi.mocked(getExecution)
      .mockResolvedValueOnce(resumedDetail)
      .mockImplementationOnce(() => new Promise((resolve) => { resolveOrigin = resolve }))
    await useChatStore().switchSession('source-session')
    await flushPromises()
    await wrapper.findAll('.turn-trace-button')[1].trigger('click')
    await flushPromises()
    await wrapper.get('.run-metadata button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.trace-sub').text()).toBe(first)
    const originSignal = vi.mocked(getExecution).mock.calls[1][1]
    expect(originSignal?.aborted).toBe(false)

    vi.mocked(fetchSessions).mockResolvedValueOnce({ code: 200, data: [{
      key: 'different-session', title: '另一会话', created_at: timestamp, updated_at: timestamp, msg_count: 1,
    }] })
    await wrapper.get('button[aria-label="历史记录"]').trigger('click')
    await flushPromises()
    await wrapper.get('.history-item').trigger('click')
    await flushPromises()
    resolveOrigin({ ...resumedDetail, trace_id: first, origin_trace_id: null })
    await flushPromises()
    expect(originSignal?.aborted).toBe(true)
    expect(wrapper.find('.trace-panel').exists()).toBe(false)
    expect(wrapper.text()).toContain('另一会话的回复')
    expect(wrapper.text()).not.toContain('核对完成')
    wrapper.unmount()
  })

  it('旧轨迹加载异常可以重试，Esc 关闭后焦点回到当前回复', async () => {
    const id = '7'.repeat(32)
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'user', content: '查行情' }, { role: 'assistant', content: '行情已返回', trace_id: id },
    ] })
    vi.mocked(getTraceReview)
      .mockRejectedValueOnce(new Error('读取旧轨迹失败'))
      .mockResolvedValueOnce({
        trace: { trace_id: id, event_count: 1, events: [{ ts: 1000, event_type: 'action.started' }], summary: null },
        tree: { trace_id: id, event_count: 1, span_count: 0, truncated: false, root: null },
      })
    const wrapper = mountPanel({ shallow: false })
    await useChatStore().switchSession('retry-history')
    await flushPromises()
    const trigger = wrapper.get('.turn-trace-button')
    await trigger.trigger('click')
    await flushPromises()
    await wrapper.get('.trace-error button').trigger('click')
    await flushPromises()
    expect(vi.mocked(getTraceReview).mock.calls).toEqual([[id], [id]])
    expect(wrapper.find('.trace-error').exists()).toBe(false)
    await wrapper.get('.trace-panel').trigger('keydown', { key: 'Escape' })
    await nextTick()
    expect(wrapper.find('.trace-panel').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('重命名会话后仍按同一个会话标识回查历史回复', async () => {
    const session = { key: 'stable-session', title: '报价', created_at: '2026-11-18', updated_at: '2026-11-18', msg_count: 1 }
    const wrapper = mountPanel({ shallow: false })
    await flushPromises()
    vi.mocked(fetchSessions)
      .mockResolvedValueOnce({ code: 200, data: [session] })
      .mockResolvedValueOnce({ code: 200, data: [{ ...session, title: '行情复核' }] })
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({
      code: 200, data: [{ role: 'assistant', content: '原会话的回复' }],
    })
    await wrapper.get('button[aria-label="历史记录"]').trigger('click')
    await flushPromises()
    await wrapper.get('input.history-search-input').setValue('价格')
    expect(wrapper.text()).toContain('未找到匹配的会话')
    await wrapper.get('input.history-search-input').setValue('报价')
    await wrapper.get('.history-item-rename').trigger('click')
    const input = wrapper.get('.history-rename-input')
    await input.setValue('行情复核')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(renameSession).toHaveBeenCalledWith(session.key, '行情复核')
    await wrapper.get('input.history-search-input').setValue('行情复核')
    expect(wrapper.get('.history-item-title').text()).toBe('行情复核')
    await wrapper.get('.history-item').trigger('click')
    await flushPromises()
    expect(fetchSessionMessages).toHaveBeenCalledWith(session.key)
    expect(wrapper.text()).toContain('原会话的回复')
    wrapper.unmount()
  })

  it('从历史回答中的同名工具定位到对应的子任务和失败原因', async () => {
    const id = 'b'.repeat(32)
    const name = 'get_market_quote'
    const tool = (task: number) => ({
      id: `call-${task}`, function: { name, arguments: '{"code":"600519"}' },
    })
    vi.mocked(fetchSessionMessages).mockResolvedValueOnce({ code: 200, data: [
      { role: 'user', content: '查两次报价' },
      { role: 'assistant', content: '报价部分完成', trace_id: id,
        tool_calls: [tool(1), tool(2)],
        tool_results: [
          { tool_call_id: 'call-2', task_id: 2, success: false, content: '行情源超时' },
          { tool_call_id: 'call-1', task_id: 1, success: true },
        ] },
    ] })
    vi.mocked(getTraceReview).mockResolvedValue({
      trace: { trace_id: id, event_count: 2, events: [], summary: null },
      tree: {
      trace_id: id, event_count: 2, span_count: 3, truncated: false,
      root: { span_id: 'root', kind: 'run', name: 'root', parent_id: null, start_ts: 1000,
        duration_ms: 25, status: 'error', tokens: null, cost: null, children: [1, 2].map(task => ({
          span_id: `span-${task}`, kind: 'tool', name, parent_id: 'root', start_ts: 1000,
          duration_ms: 25, status: task === 2 ? 'error' : 'ok', tokens: null, cost: null, children: [],
          events: [{ type: task === 2 ? 'action.failed' : 'action.completed', ts: 1025, task_id: task,
            failure_reason: task === 2 ? '行情源超时' : undefined }],
        })) },
      },
    })
    const wrapper = mountPanel({ shallow: false })
    await useChatStore().switchSession('tools-session')
    await flushPromises()
    expect(wrapper.findAll('details.analysis-process')).toHaveLength(1)
    wrapper.get<HTMLDetailsElement>('details.analysis-process').element.open = true
    await wrapper.get('.turn-trace-button').trigger('click')
    await flushPromises()
    await wrapper.get('button.review-failure').trigger('click')
    const detail = wrapper.get('.ai-panel .span-detail').text()
    expect(detail).toContain('行情源超时')
    expect(detail).toContain('span-2')
    expect(detail).toContain('子任务 2')
    expect(wrapper.text()).toContain('报价部分完成')
    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 1. Renders panel with input area
  // ──────────────────────────────────────────────────────────────────
  it('renders panel with input area', async () => {
    const wrapper = mountPanel()

    const panel = wrapper.find('.ai-panel')
    expect(panel.exists()).toBe(true)
    expect(panel.attributes('aria-label')).toBe('AI 助手')

    const textarea = wrapper.find('textarea')
    expect(textarea.exists()).toBe(true)
    expect(textarea.attributes('aria-label')).toBe('输入消息')
    expect(wrapper.find('.ai-input button').attributes('aria-label')).toBe('发送消息')

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 2. Renders empty state when no messages
  // ──────────────────────────────────────────────────────────────────
  it('renders empty state when no messages', async () => {
    const wrapper = mountPanel()
    const store = useChatStore()

    // Store starts with empty messages by default
    expect(store.messages).toHaveLength(0)

    // Messages area should exist but have no message bubbles
    const messagesArea = wrapper.find('.ai-messages')
    expect(messagesArea.exists()).toBe(true)
    expect(messagesArea.findAll('.ai-msg')).toHaveLength(0)

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 3. Renders message list when messages exist
  // ──────────────────────────────────────────────────────────────────
  it('renders message list when messages exist', async () => {
    const wrapper = mountPanel()
    const store = useChatStore()

    // Add messages to store
    store.addMessage('user', '你好')
    store.addMessage('assistant', '你好！有什么可以帮助你的？')
    await nextTick()

    const messages = wrapper.findAll('.ai-msg')
    expect(messages.length).toBe(2)

    // User message should have .user class
    expect(messages[0].classes()).toContain('user')
    // Assistant message should have .bot class
    expect(messages[1].classes()).toContain('bot')

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 4. Emits close event when close button clicked
  // ──────────────────────────────────────────────────────────────────
  it('emits close event when close button clicked', async () => {
    const wrapper = mountPanel()

    const closeBtn = wrapper.find('.ai-header-close')
    expect(closeBtn.exists()).toBe(true)

    await closeBtn.trigger('click')

    expect(wrapper.emitted('close')).toBeTruthy()
    expect(wrapper.emitted('close')!.length).toBe(1)

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 5. Handles batch mode toggle
  // ──────────────────────────────────────────────────────────────────
  it('handles batch mode toggle', async () => {
    const store = useChatStore()
    // Verify batch-related store methods exist (full logic tested in chat.test.ts)
    expect(typeof store.batchRemoveSessions).toBe('function')
    expect(typeof store.clearAll).toBe('function')

    // Verify history button exists and can be clicked without crash
    const wrapper = mountPanel()
    const historyBtn = wrapper.find('.ai-header-history')
    expect(historyBtn.exists()).toBe(true)
    await historyBtn.trigger('click')
    await nextTick()

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 6. Calls send on Enter
  // ──────────────────────────────────────────────────────────────────
  it('calls sendMessage on Enter keydown', async () => {
    const wrapper = mountPanel()
    const store = useChatStore()

    const sendMessageSpy = vi.spyOn(store, 'sendMessage').mockResolvedValue(undefined)

    const textarea = wrapper.find('textarea')
    await textarea.setValue('测试消息')
    await nextTick()

    // Simulate Enter keypress (no Shift)
    await textarea.trigger('keydown', { key: 'Enter' })

    // sendMessage should have been called with the text
    expect(sendMessageSpy).toHaveBeenCalledWith('测试消息')

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 7. firstLine helper strips markdown prefix
  // ──────────────────────────────────────────────────────────────────
  it('firstLine helper strips markdown prefix and returns first non-empty line', async () => {
    // firstLine is an internal function, so we test it indirectly by
    // adding a message with collapseBody and checking the collapsed preview.

    const wrapper = mountPanel()
    const store = useChatStore()

    // Add an assistant message with collapseBody flag
    store.messages.push({
      role: 'assistant',
      content: '### 交易计划预览\n\n这是一份详细的交易计划...',
      collapseBody: true,
    } as any)
    await nextTick()

    // The collapsed-preview should show firstLine output
    const preview = wrapper.find('.collapsed-preview')
    expect(preview.exists()).toBe(true)

    // firstLine strips leading #/* />/whitespace, takes first non-empty line, truncates to 80 chars
    // "### 交易计划预览" → strips "### " → "交易计划预览"
    expect(preview.text()).toBe('交易计划预览')

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // Extra: renders header elements
  // ──────────────────────────────────────────────────────────────────
  it('renders header with title, history, new, and close buttons', async () => {
    const wrapper = mountPanel()

    expect(wrapper.find('.ai-header').exists()).toBe(true)
    expect(wrapper.find('.ai-header-title').text()).toBe('AI 助手')
    expect(wrapper.find('.ai-header-history').exists()).toBe(true)
    expect(wrapper.find('.ai-header-new').exists()).toBe(true)
    expect(wrapper.find('.ai-header-close').exists()).toBe(true)

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // 流开始时等待服务器返回本轮标识。
  // ──────────────────────────────────────────────────────────────────
  it('收到回合标识前禁用停止按钮，期间无法重复发送', async () => {
    const wrapper = mountPanel()
    const store = useChatStore()

    store.streaming = false
    await nextTick()

    const sendBtn = wrapper.find('.ai-input button')
    expect(sendBtn.attributes('disabled')).toBeUndefined()

    store.streaming = true
    await nextTick()

    expect(wrapper.find('button[aria-label="发送消息"]').exists()).toBe(false)
    expect(wrapper.get('button[aria-label="停止本轮回复"]').attributes('disabled')).toBe('')

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // Extra: renders streaming indicator when streaming
  // ──────────────────────────────────────────────────────────────────
  it('renders streaming cursor when streaming', async () => {
    const wrapper = mountPanel()
    const store = useChatStore()

    store.streaming = true
    store.streamingContent = '正在思考...'
    await nextTick()

    const streamingText = wrapper.find('.streaming-text')
    expect(streamingText.exists()).toBe(true)

    const cursorBlink = wrapper.find('.cursor-blink')
    expect(cursorBlink.exists()).toBe(true)

    store.streaming = false
    await nextTick()
    expect(wrapper.find('.streaming-text').exists()).toBe(false)

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // Extra: Shift+Enter does NOT send
  // ──────────────────────────────────────────────────────────────────
  it('does not send on Shift+Enter', async () => {
    const wrapper = mountPanel()
    const store = useChatStore()

    const sendMessageSpy = vi.spyOn(store, 'sendMessage').mockResolvedValue(undefined)

    const textarea = wrapper.find('textarea')
    await textarea.setValue('多行消息')
    await nextTick()

    await textarea.trigger('keydown', { key: 'Enter', shiftKey: true })

    expect(sendMessageSpy).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  // ──────────────────────────────────────────────────────────────────
  // Extra: drag handle exists
  // ──────────────────────────────────────────────────────────────────
  it('renders drag handle for width adjustment', async () => {
    const wrapper = mountPanel()

    const dragHandle = wrapper.find('.ai-drag-handle')
    expect(dragHandle.exists()).toBe(true)

    wrapper.unmount()
  })
})

// ──────────────────────────────────────────────────────────────────
// spec 34：批量管理模式（管理/全选/删除选中/清空全部 + 二次确认）
// ──────────────────────────────────────────────────────────────────

describe('AiChatPanel 批量管理（spec 34）', () => {
  const sessions: SessionSummary[] = [
    { key: 's2', title: '会话B', created_at: '2026-08-02T00:00:00', updated_at: '2026-08-02T12:00:00', msg_count: 2 },
    { key: 's1', title: '会话A', created_at: '2026-08-01T00:00:00', updated_at: '2026-08-01T12:00:00', msg_count: 1 },
  ]

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  /** full mount（渲染 Modal 内容），默认 attach 到 DOM */
  function mountPanel() {
    return mount(AiChatPanel, {
      shallow: false,
      attachTo: document.body,
    })
  }

  /** 打开历史弹窗（fetchSessions 返回 2 条会话），full mount 渲染 Modal 内容 */
  async function openHistory() {
    vi.mocked(fetchSessions).mockResolvedValue({ code: 200, data: sessions })
    vi.mocked(fetchSessionMessages).mockResolvedValue({ code: 200, data: [] })
    const wrapper = mountPanel()
    await flushPromises()  // onMounted 的 loadSessions
    await wrapper.find('.ai-header-history').trigger('click')
    await nextTick()
    await flushPromises()  // openHistory 的 loadSessions
    await nextTick()
    return wrapper
  }

  it('会话读取异常提供原因与可操作的重试，不把错误显示成没有历史', async () => {
    const wrapper = await openHistory()
    vi.mocked(fetchSessions).mockResolvedValueOnce({ code: 500, data: [], error: '会话目录暂不可用' })
    await useChatStore().loadSessions()
    await flushPromises()
    expect(wrapper.get('.history-error').text()).toContain('会话目录暂不可用')
    await wrapper.get('.history-error button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.history-error').exists()).toBe(false)
    expect(wrapper.findAll('.history-item')).toHaveLength(2)
    wrapper.unmount()
  })

  it('搜索后删除选中不会带上已经隐藏的会话', async () => {
    const wrapper = await openHistory()
    await wrapper.get('.history-batch-toggle').trigger('click')
    await wrapper.get('.history-item').trigger('click')
    expect(useChatStore().selectedSessionKeys.length).toBe(1)
    await wrapper.get('.history-search-input').setValue('会话A')
    expect(useChatStore().selectedSessionKeys).toEqual([])
    expect(wrapper.get('.history-batch-delete').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('点击"管理"进入批量模式（checkbox 工具栏出现），"退出管理"恢复', async () => {
    const wrapper = await openHistory()

    const toggle = wrapper.find('.history-batch-toggle')
    expect(toggle.exists()).toBe(true)
    expect(toggle.text()).toContain('管理')
    // 普通模式：无工具栏、无 checkbox
    expect(wrapper.find('.history-batch-toolbar').exists()).toBe(false)
    expect(wrapper.findAll('.history-item')).toHaveLength(2)
    expect(wrapper.findAll('.history-item-checkbox')).toHaveLength(0)

    // 进入管理模式
    await toggle.trigger('click')
    await nextTick()
    expect(wrapper.find('.history-batch-toolbar').exists()).toBe(true)
    expect(wrapper.findAll('.history-item-checkbox')).toHaveLength(2)
    expect(toggle.text()).toContain('退出管理')

    // 退出管理模式
    await wrapper.find('.history-batch-toggle').trigger('click')
    await nextTick()
    expect(wrapper.find('.history-batch-toolbar').exists()).toBe(false)
    expect(wrapper.findAll('.history-item-checkbox')).toHaveLength(0)

    wrapper.unmount()
  })

  it('勾选/全选：计数正确，"删除选中"禁用态切换', async () => {
    const wrapper = await openHistory()
    await wrapper.find('.history-batch-toggle').trigger('click')
    await nextTick()

    const deleteBtn = wrapper.find('.history-batch-delete')
    expect(deleteBtn.attributes('disabled')).toBeDefined()
    expect(wrapper.find('.history-batch-check-all').text()).toContain('0/2')

    // 点击第一条会话行 → 勾选（管理模式点击行不打开会话）
    await wrapper.findAll('.history-item')[0].trigger('click')
    await nextTick()
    expect(wrapper.find('.history-batch-check-all').text()).toContain('1/2')
    expect(deleteBtn.attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll('.history-item.selected')).toHaveLength(1)

    // 全选 → 2/2
    await wrapper.find('.history-batch-check-all input').setValue(true)
    await nextTick()
    expect(wrapper.find('.history-batch-check-all').text()).toContain('2/2')
    expect(wrapper.findAll('.history-item.selected')).toHaveLength(2)

    // 再全选 → 取消全选 → 删除按钮禁用
    await wrapper.find('.history-batch-check-all input').setValue(false)
    await nextTick()
    expect(wrapper.find('.history-batch-check-all').text()).toContain('0/2')
    expect(deleteBtn.attributes('disabled')).toBeDefined()

    wrapper.unmount()
  })

  it('删除选中：调用 batchDeleteSessions，无二次确认条', async () => {
    vi.mocked(batchDeleteSessions).mockResolvedValue({ code: 200, data: null })
    const wrapper = await openHistory()
    await wrapper.find('.history-batch-toggle').trigger('click')
    await nextTick()

    // 勾选 s1（第二条）
    await wrapper.findAll('.history-item')[1].trigger('click')
    await nextTick()
    await wrapper.find('.history-batch-delete').trigger('click')
    await flushPromises()
    await nextTick()

    expect(vi.mocked(batchDeleteSessions)).toHaveBeenCalledWith(['s1'])
    // 批量删除无二次确认（spec 34 §2.3）；清空确认条也不应出现
    expect(wrapper.find('.history-clear-confirm').exists()).toBe(false)

    wrapper.unmount()
  })

  it('清空全部：红色确认条二次确认，取消不调用 API，确认后调用 clearAllSessions', async () => {
    const spy = vi.mocked(clearAllSessions)
    spy.mockResolvedValue({ code: 200, data: null })
    const wrapper = await openHistory()
    await wrapper.find('.history-batch-toggle').trigger('click')
    await nextTick()

    // 点击清空全部 → 红色确认条出现
    await wrapper.find('.history-batch-clear').trigger('click')
    await nextTick()
    expect(wrapper.find('.history-clear-confirm').exists()).toBe(true)
    expect(wrapper.find('.history-clear-confirm-text').text()).toContain('确认清空所有历史对话')
    expect(spy).not.toHaveBeenCalled()

    // 取消 → 确认条消失，API 未被调用
    await wrapper.find('.history-clear-confirm .history-del-cancel').trigger('click')
    await nextTick()
    expect(wrapper.find('.history-clear-confirm').exists()).toBe(false)
    expect(spy).not.toHaveBeenCalled()

    // 再次清空并确认 → API 调用
    await wrapper.find('.history-batch-clear').trigger('click')
    await nextTick()
    await wrapper.find('.history-clear-confirm .history-del-confirm').trigger('click')
    await flushPromises()
    await nextTick()
    expect(spy).toHaveBeenCalledTimes(1)

    wrapper.unmount()
  })

  it('打开历史弹窗时重置批量模式状态（spec 34 §2.3）', async () => {
    const wrapper = await openHistory()
    const store = useChatStore()
    await wrapper.find('.history-batch-toggle').trigger('click')
    await nextTick()
    expect(store.manageMode).toBe(true)

    // 模拟关闭再打开历史弹窗（Modal 发出 update:show=false 后再点历史按钮）
    await wrapper.findComponent({ name: 'Modal' }).vm.$emit('update:show', false)
    await nextTick()
    expect(wrapper.find('.modal-stub').exists()).toBe(false)
    await wrapper.find('.ai-header-history').trigger('click')
    await flushPromises()
    await nextTick()
    expect(store.manageMode).toBe(false)
    expect(store.selectedSessionKeys).toEqual([])
    expect(wrapper.find('.history-batch-toolbar').exists()).toBe(false)

    wrapper.unmount()
  })
})

// ──────────────────────────────────────────────────────────────────
// P2-5 响应式：窄屏（1366 档）收窄 AI 面板初始宽度
// ──────────────────────────────────────────────────────────────────

describe('AiChatPanel 响应式初始宽度（P2-5）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  /** 在指定视口宽度下执行（happy-dom 的 innerWidth 可写） */
  function withViewport(width: number, fn: () => void) {
    const original = window.innerWidth
    Object.defineProperty(window, 'innerWidth', { value: width, configurable: true, writable: true })
    try {
      fn()
    } finally {
      Object.defineProperty(window, 'innerWidth', { value: original, configurable: true, writable: true })
    }
  }

  function panelStyle() {
    const wrapper = mount(AiChatPanel, { shallow: true, attachTo: document.body })
    const style = wrapper.find('.ai-panel').attributes('style') || ''
    wrapper.unmount()
    return style
  }

  it('宽屏（1920px）使用默认初始宽度 500px', () => {
    withViewport(1920, () => {
      expect(panelStyle()).toContain('--conversation-width: 500px')
    })
  })

  it('宽屏阅读可还原到打开前的侧栏宽度', async () => {
    const wrapper = mount(AiChatPanel, { shallow: true })
    const panel = wrapper.get('.ai-panel')
    const original = panel.attributes('style')
    const control = wrapper.get('button[aria-label="宽屏阅读"]')
    await control.trigger('click')
    expect(panel.classes()).toContain('is-reading-wide')
    expect(control.attributes('aria-pressed')).toBe('true')
    await control.trigger('click')
    expect(panel.classes()).not.toContain('is-reading-wide')
    expect(panel.attributes('style')).toBe(original)
    wrapper.unmount()
  })

  it('1366px 屏给答复保留 440px 阅读宽度', () => {
    withViewport(1366, () => {
      expect(panelStyle()).toContain('--conversation-width: 440px')
    })
  })

  it('断点边界：1440px 走窄档，1441px 走默认档', () => {
    withViewport(1440, () => expect(panelStyle()).toContain('--conversation-width: 440px'))
    withViewport(1441, () => expect(panelStyle()).toContain('--conversation-width: 500px'))
  })

  it('开关按钮仍可切换 AI 面板（键盘可达的 button + aria-label）', async () => {
    const wrapper = mount(AiChatPanel, { shallow: true, attachTo: document.body })
    expect(wrapper.find('.ai-header-history').attributes('aria-label')).toBe('历史记录')
    expect(wrapper.find('.ai-header-new').attributes('aria-label')).toBe('新对话')
    expect(wrapper.find('.ai-header-close').attributes('aria-label')).toBe('关闭 AI 面板')
    wrapper.unmount()
  })
})

describe('AiChatPanel 意图澄清', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('clarifyRequest 存在时渲染澄清卡，点选后以该问句重发', async () => {
    const store = useChatStore()
    const send = vi.spyOn(store, 'sendMessage').mockResolvedValue(undefined)
    store.clarifyRequest = {
      question: '你想了解哪方面？',
      options: [{ label: '大盘走势', command: '看看大盘和板块' }],
      allow_free_input: true,
    }

    const wrapper = mount(AiChatPanel, { shallow: false, attachTo: document.body })
    await nextTick()

    expect(wrapper.text()).toContain('你想了解哪方面？')
    await wrapper.find('.cl-option').trigger('click')
    expect(send).toHaveBeenCalledWith('看看大盘和板块')

    wrapper.unmount()
  })

  it('交易计划提交结果未知时隐藏编辑卡，只展示可用的恢复动作', async () => {
    const store = useChatStore()
    store.sessionId = 'plan-session'
    store.planFlowUnknown = true
    store.planFlowConfirm = { session_id: store.sessionId, execution_id: 'run', interrupt_id: 'preview',
      preview: { action: 'hold', confidence: 70, reason: '原预览', risk: '' } }
    const check = vi.spyOn(store, 'restorePlanFlow').mockResolvedValue(undefined)
    const retry = vi.spyOn(store, 'retryPlanFlow').mockResolvedValue(undefined)
    const wrapper = mount(AiChatPanel, { attachTo: document.body })
    const recovery = wrapper.get('.plan-recovery')
    expect(recovery.text()).toContain('交易计划状态待核对')
    expect(wrapper.get('.plan-flow-card').isVisible()).toBe(false)
    expect(recovery.findAll('button')).toHaveLength(1)
    await recovery.get('button').trigger('click')
    expect(check).toHaveBeenCalledWith(store.sessionId)
    store.planFlowRetryable = true
    await nextTick()
    await recovery.findAll('button')[1].trigger('click')
    expect(retry).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('确认请求进行中保留编辑表单，校验失败可在原草稿上修正', async () => {
    const store = useChatStore()
    const wrapper = mount(AiChatPanel, { attachTo: document.body })
    await flushPromises()
    store.sessionId = 'plan-session'
    store.planFlowConfirm = { session_id: store.sessionId, execution_id: 'run', interrupt_id: 'preview',
      preview: { action: 'hold', confidence: 70, reason: '原预览', risk: '' } }
    await nextTick()
    const card = wrapper.get('.plan-flow-card')
    await card.findAll('button').find(button => button.text() === '修改')!.trigger('click')
    await card.findAll('textarea')[0].setValue('修改理由')
    store.planFlowBusy = true
    store.planFlowUnknown = true
    await nextTick()
    expect(wrapper.find('.plan-recovery').exists()).toBe(true)
    const duringRequest = wrapper.get('.plan-flow-card')
    expect(duringRequest.element).toBe(card.element)
    expect(duringRequest.element.parentElement?.hidden).toBe(true)
    store.planFlowBusy = false
    store.planFlowUnknown = false
    store.planFlowError = '价格精度错误'
    await nextTick()
    const afterFailure = wrapper.get('.plan-flow-card')
    expect(afterFailure.element).toBe(card.element)
    expect(afterFailure.element.parentElement?.hidden).toBe(false)
    expect((afterFailure.findAll('textarea')[0].element as HTMLTextAreaElement).value).toBe('修改理由')
    expect(afterFailure.text()).toContain('价格精度错误')
    wrapper.unmount()
  })
})
