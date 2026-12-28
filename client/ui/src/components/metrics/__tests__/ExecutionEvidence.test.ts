import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  getExecution, getExecutionEvents, getExecutionPayload, getExecutionSpans, listExecutions,
  getExecutionClarifications, type ClarificationLink, type ExecutionDetail, type ExecutionEvent,
  type ExecutionPayload, type ExecutionSpan,
} from '@/api/observability'
import EvidenceEvents from '../EvidenceEvents.vue'
import EvidencePayload from '../EvidencePayload.vue'
import ExecutionEvidence from '../ExecutionEvidence.vue'
import ExecutionIndex from '../ExecutionIndex.vue'

vi.mock('@/api/observability', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/observability')>(),
  getExecution: vi.fn(),
  getExecutionClarifications: vi.fn(),
  getExecutionEvents: vi.fn(),
  getExecutionPayload: vi.fn(),
  getExecutionSpans: vi.fn(),
  listExecutions: vi.fn(),
}))

const id = 'a'.repeat(32)
const other = 'b'.repeat(32)
const input = 'c'.repeat(32)
const output = 'd'.repeat(32)
const timestamp = '2026-11-18T02:15:00+00:00'

const detail: ExecutionDetail = {
  trace_id: id, record_version: 2, entrypoint: 'chat.web', session_id: 'test-session', origin_trace_id: null,
  task_run_id: null, index_run_id: null, plan_execution_id: null, status: 'succeeded', outcome: 'completed',
  evidence_state: 'complete', error_code: null, started_at: timestamp, heartbeat_at: timestamp,
  finished_at: timestamp, code_version: 'test-revision', config_fingerprint: 'test-config',
  otel_trace_id: null, otel_span_id: null, missing: [],
}

const span: ExecutionSpan = {
  span_id: 'e'.repeat(32), parent_span_id: null, parent_missing: false, name: '拆分用户请求',
  kind: 'model_attempt', owner: 'httpx', task_id: '1', logical_request_id: 'f'.repeat(32), attempt_index: 1,
  response_id: 'provider-result', response_presence: 'complete', status: 'succeeded', error_code: null,
  started_at: timestamp, finished_at: timestamp, duration_ms: 78, input_payload_id: input, output_payload_id: output,
}

const item: ExecutionEvent = {
  seq: 4, event_id: '1'.repeat(32), event_type: 'model.parsed', span_id: span.span_id,
  occurred_at: timestamp, data: { parser: 'source' }, payload_id: null, payload_label: null, expired_at: null,
}

function body(payloadId: string, index: number): ExecutionPayload {
  return {
    payload_id: payloadId, trace_id: id, label: '模型正文', source_trace_id: null, source_payload_id: null,
    format: 'text', sha256: 'f'.repeat(64), redacted: true, capture_complete: true, producer_complete: null,
    original_bytes: 256, stored_bytes: 190, chunk_index: index, chunk_count: 2,
    next_chunk: index === 0 ? 1 : null, text: `分块内容 ${index} <script>禁止执行</script>`,
  }
}

function apiError(status: number, msg: string) {
  return { isAxiosError: true, response: { status, data: { code: status, msg } } }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(getExecution).mockResolvedValue(detail)
  vi.mocked(getExecutionClarifications).mockResolvedValue({ items: [], next_after_seq: null })
  vi.mocked(getExecutionSpans).mockResolvedValue({ items: [], next_cursor: null })
  vi.mocked(getExecutionEvents).mockResolvedValue({ items: [], next_after_seq: null })
  vi.mocked(listExecutions).mockResolvedValue({ items: [], next_cursor: null })
})

describe('执行证据', () => {
  it('运行中刷新根记录和选中节点，终态后停止刷新', async () => {
    vi.useFakeTimers()
    vi.mocked(getExecution).mockResolvedValueOnce({ ...detail, status: 'running', finished_at: null })
    vi.mocked(getExecutionSpans)
      .mockResolvedValueOnce({ items: [{ ...span, status: 'running', finished_at: null }], next_cursor: null })
      .mockResolvedValueOnce({ items: [span], next_cursor: null })
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id } })
    try {
      await flushPromises()
      await wrapper.get('.node-button').trigger('click')
      expect(wrapper.get('.node-button').text()).toContain('毫秒')
      expect(wrapper.get('.node-inspector').text()).toContain('运行中')

      await vi.advanceTimersByTimeAsync(2_100)
      await flushPromises()
      expect(wrapper.get('.node-inspector').text()).toContain('执行成功')
      expect(wrapper.get('.node-button').attributes('aria-pressed')).toBe('true')

      await vi.advanceTimersByTimeAsync(5_000)
      expect(getExecution).toHaveBeenCalledTimes(2)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('展示两轮归档的澄清关系，并用同一游标重试后续关联', async () => {
    const link: ClarificationLink = {
      peer_trace_id: other, seq: 7, direction: 'continuation',
      clarification_id: 'clarification-a', task_id: '2', started_at: timestamp,
    }
    vi.mocked(getExecutionClarifications)
      .mockResolvedValueOnce({ items: [link], next_after_seq: 7 })
      .mockRejectedValueOnce(apiError(503, '关联读取暂不可用'))
      .mockResolvedValueOnce({ items: [{ ...link, seq: 9, task_id: '3' }], next_after_seq: null })
      .mockResolvedValueOnce({
        items: [{ ...link, direction: 'origin', peer_trace_id: id }], next_after_seq: null,
      })
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id, canFollow: true } })
    await flushPromises()
    const group = () => wrapper.get('.clarification-links')
    expect(group().get('summary').text()).toBe('关联澄清')
    await group().get('li button').trigger('click')
    expect(group().text()).toContain('查看子任务 2 的续答轮')
    expect(wrapper.emitted('related')).toEqual([[other]])
    await group().get('details > button').trigger('click')
    await flushPromises()
    expect(group().get('[role="alert"]').text()).toBe('关联读取暂不可用')
    await group().get('details > button').trigger('click')
    await flushPromises()
    expect(group().findAll('li')).toHaveLength(2)
    expect(getExecutionClarifications).toHaveBeenLastCalledWith(id, 7, expect.any(AbortSignal))
    expect(group().find('details > button').exists()).toBe(false)

    vi.mocked(getExecution).mockResolvedValueOnce({ ...detail, trace_id: other })
    await wrapper.setProps({ traceId: other })
    await flushPromises()
    expect(group().text()).toContain('查看子任务 2 的发起轮')
    expect(group().text()).not.toContain('子任务 3')
    await group().get('li button').trigger('click')
    expect(wrapper.emitted('related')).toEqual([[other], [id]])
    wrapper.unmount()
  })

  it('切换执行时丢弃旧澄清响应，并给无跳转能力的入口保留来源', async () => {
    const next = { peer_trace_id: id, seq: 8, direction: 'origin' as const,
      clarification_id: 'clarification-b', task_id: null, started_at: timestamp }
    let finishOld!: (value: { items: ClarificationLink[]; next_after_seq: number | null }) => void
    vi.mocked(getExecutionClarifications).mockImplementationOnce(
      () => new Promise(resolve => { finishOld = resolve }),
    ).mockResolvedValueOnce({ items: [next], next_after_seq: null })
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id } })
    await flushPromises()
    const signal = vi.mocked(getExecutionClarifications).mock.calls[0][2]
    vi.mocked(getExecution).mockResolvedValueOnce({ ...detail, trace_id: other })
    await wrapper.setProps({ traceId: other })
    await flushPromises()
    expect(signal?.aborted).toBe(true)
    finishOld({ items: [{ ...next, direction: 'continuation', peer_trace_id: other }], next_after_seq: 10 })
    await flushPromises()
    expect(wrapper.get('.clarification-links').text()).toContain(`发起轮 ${id}`)
    expect(wrapper.get('.clarification-links').text()).not.toContain(other)
    expect(wrapper.find('.clarification-links button').exists()).toBe(false)
    wrapper.unmount()
  })

  it('在任务历史没有证据时提供明确空状态', async () => {
    const wrapper = mount(ExecutionEvidence, { props: { taskRunId: 17 } })
    await flushPromises()
    expect(listExecutions).toHaveBeenCalledWith({ task_run_id: 17, limit: 1 }, expect.any(AbortSignal))
    expect(getExecution).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('这次任务没有已保存的执行证据')
    wrapper.unmount()
  })

  it('展开节点后同时提供输入和输出，事件按节点查询', async () => {
    vi.mocked(getExecutionSpans).mockResolvedValue({ items: [span], next_cursor: 'next' })
    vi.mocked(getExecutionEvents).mockResolvedValue({ items: [item], next_after_seq: null })
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id } })
    await flushPromises()
    expect(wrapper.text()).toContain('执行成功')
    expect(wrapper.text()).toContain('记录归档')
    expect(getExecutionPayload).not.toHaveBeenCalled()
    await wrapper.get('.node-button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('实际模型请求')
    expect(wrapper.text()).toContain('原始响应')
    expect(wrapper.text()).toContain('解析供应商响应')
    expect(getExecutionEvents).toHaveBeenCalledWith(id, 0, span.span_id, expect.any(AbortSignal))
    expect(getExecutionPayload).not.toHaveBeenCalled()
    vi.mocked(getExecutionSpans).mockResolvedValueOnce({ items: [], next_cursor: null })
    await wrapper.get('.node-navigation > button').trigger('click')
    await flushPromises()
    expect(getExecutionSpans).toHaveBeenLastCalledWith(id, 'next', expect.any(AbortSignal))
    wrapper.unmount()
  })

  it('只对明确缺失的执行显示旧版内容，数据库故障可重试', async () => {
    vi.mocked(getExecution).mockRejectedValueOnce(apiError(404, '执行不存在'))
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id } })
    await flushPromises()
    expect(wrapper.emitted('legacy')).toHaveLength(1)
    vi.mocked(getExecution).mockRejectedValueOnce(apiError(503, '执行证据数据库不可用'))
    await wrapper.setProps({ traceId: other })
    await flushPromises()
    expect(wrapper.emitted('legacy')).toHaveLength(1)
    expect(wrapper.get('[role="alert"]').text()).toBe('执行证据数据库不可用')
    await wrapper.get('.evidence-error button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('记录归档')
    wrapper.unmount()
  })

  it('切换执行后丢弃前一条记录的迟到响应', async () => {
    let finish!: (record: ExecutionDetail) => void
    vi.mocked(getExecution)
      .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
      .mockResolvedValueOnce({ ...detail, trace_id: other, status: 'interrupted', outcome: 'partial' })
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id } })
    const staleSignal = vi.mocked(getExecution).mock.calls[0][1]
    await wrapper.setProps({ traceId: other })
    await flushPromises()
    finish(detail)
    await flushPromises()
    expect(staleSignal?.aborted).toBe(true)
    expect(wrapper.text()).toContain('已中断')
    expect(wrapper.text()).not.toContain('执行成功')
    expect(getExecutionSpans).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('同名结果按父级子任务定位，节点未读全时保持可选择的树', async () => {
    const parent = { ...span, span_id: 'task-2', name: '第二项', kind: 'subtask', task_id: '2' }
    const consumed = {
      ...span, span_id: 'reused-2', parent_span_id: parent.span_id, task_id: null,
      name: 'get_market_quote', kind: 'tool_consumption', response_id: null,
    }
    const original = {
      ...span, span_id: 'original-1', name: consumed.name, kind: 'tool', response_id: 'source-result',
    }
    vi.mocked(getExecutionSpans)
      .mockResolvedValueOnce({ items: [original, consumed], next_cursor: 'next' })
      .mockRejectedValueOnce(apiError(503, '暂时无法取出下一页'))
      .mockResolvedValueOnce({ items: [parent], next_cursor: null })
    const wrapper = mount(ExecutionEvidence, {
      props: {
        traceId: id, toolTarget: { name: consumed.name, task_id: 2, label: '行情报价', done: true, args: {} },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('父节点待加载')
    expect(wrapper.find('[aria-label="节点详情"]').exists()).toBe(false)
    await wrapper.get('.node-navigation > button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('暂时无法取出下一页')
    expect(wrapper.findAll('.node-button')).toHaveLength(2)
    await wrapper.get('.node-navigation > button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.node-button').map((button) => button.attributes('aria-pressed'))).toEqual(['false', 'false', 'true'])
    const activeTool = wrapper.get('.node-button[aria-pressed="true"]')
    expect(activeTool.text()).toContain('实时行情')
    expect(activeTool.get('span[title]').attributes('title')).toBe('get_market_quote')
    const toolDetail = wrapper.get('[aria-label="节点详情"]')
    expect(toolDetail.text()).toContain('tool_consumption')
    expect(toolDetail.text()).toContain('涨跌幅、成交量和盘口')
    expect(toolDetail.get('h3 code').text()).toBe('get_market_quote')
    expect(getExecutionEvents).toHaveBeenLastCalledWith(id, 0, 'reused-2', expect.any(AbortSignal))
    expect(getExecutionPayload).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('展开全局时间线和澄清来源，保留原执行身份与节点视图', async () => {
    vi.mocked(getExecution).mockResolvedValue({
      ...detail, origin_trace_id: other, status: 'failed', evidence_state: 'partial',
      missing: [{ reason: 'payload_write_failed', event_type: 'model.stream.chunk', span_id: span.span_id }],
      calls: {
        model_requests: 1, model_attempts: 2, model_attempts_unconfirmed: 1,
        tool_executions: 1, tool_executions_unconfirmed: 1, tool_consumptions: 2,
      },
    })
    vi.mocked(getExecutionSpans).mockResolvedValue({ items: [span], next_cursor: null })
    vi.mocked(getExecutionEvents).mockResolvedValue({ items: [item], next_after_seq: null })
    const wrapper = mount(ExecutionEvidence, { props: { traceId: id, canFollow: true } })
    await flushPromises()
    expect(wrapper.text()).toContain('缺失证据（1）')
    expect(wrapper.text()).toContain('payload_write_failed')
    const counts = wrapper.findAll('details').find((section) => section.find('summary').text() === '本轮调用计数')!
    expect(counts.findAll('dt').map((term) => term.text())).toEqual([
      '已登记的模型逻辑请求', '已确认的模型请求尝试', '未确认的模型尝试',
      '已确认的工具执行', '未确认的工具执行', '工具结果消费',
    ])
    expect(counts.findAll('dd').map((value) => value.text())).toEqual(['1', '2', '1', '1', '1', '2'])
    await wrapper.get('.run-metadata button').trigger('click')
    expect(wrapper.emitted('related')).toEqual([[other]])
    expect(getExecutionEvents).not.toHaveBeenCalled()
    const [tree, timeline] = wrapper.findAll('.view-button')
    await timeline.trigger('click')
    await flushPromises()
    expect(getExecutionEvents).toHaveBeenCalledWith(id, 0, undefined, expect.any(AbortSignal))
    expect(wrapper.get('[aria-label="执行时间线"]').text()).toContain('解析供应商响应')
    await tree.trigger('click')
    expect(tree.attributes('aria-pressed')).toBe('true')
    expect(wrapper.get<HTMLElement>('[aria-label="执行时间线"]').element.style.display).toBe('none')
    wrapper.unmount()
  })
})

describe('证据分页', () => {
  it('同一次工具调用保留实际请求位置，原始结果和裁剪记录可一起展开', async () => {
    const delivered = {
      action_call_id: 'act_call_test', tool: 'get_market_quote', raw_tool_payload_id: input,
      framework_payload_id: output, reused: true,
    }
    vi.mocked(getExecutionEvents).mockResolvedValueOnce({
      items: [{
        ...item,
        data: { tool_input: {
          observed: [
            { ...delivered, location: 'messages[1].done_plans[0]', matches_initial_preview: true },
            { ...delivered, location: 'messages[1].last_round_result[0]', preview_omitted: true },
          ],
          unmatched: [{ action_call_id: 'act_call_missing', reason: 'not_observed_on_wire' }],
        } },
      }],
      next_after_seq: null,
    })
    vi.mocked(getExecutionPayload).mockImplementation(async (_trace, payloadId, index) => body(payloadId, index))
    const wrapper = mount(EvidenceEvents, { props: { traceId: id, spanId: span.span_id } })
    await flushPromises()
    expect(wrapper.findAll('.payload-details')).toHaveLength(0)
    const sources = wrapper.get<HTMLDetailsElement>('details.tool-sources')
    sources.element.open = true
    await sources.trigger('toggle')
    expect(sources.text()).toContain('实时行情')
    expect(sources.text()).toContain('涨跌幅、成交量和盘口')
    expect(sources.get('code.tool-identity-id').text()).toBe('get_market_quote')
    expect(sources.text()).toContain('缓存复用')
    expect(sources.text()).toContain('messages[1].done_plans[0]')
    expect(sources.text()).toContain('messages[1].last_round_result[0]')
    expect(sources.text()).toContain('此处省略工具预览')
    expect(sources.text()).toContain('实际请求中未找到此工具结果')
    expect(getExecutionPayload).not.toHaveBeenCalled()
    const documents = sources.findAll<HTMLDetailsElement>('details.payload-details')
    expect(documents.map((document) => document.get('summary').text())).toEqual(['工具原始返回', '框架交付和裁剪记录'])
    for (const document of documents) {
      document.element.open = true
      await document.trigger('toggle')
    }
    await flushPromises()
    expect(sources.findAll('pre')).toHaveLength(2)
    expect(getExecutionPayload).toHaveBeenCalledWith(id, input, 0, expect.any(AbortSignal))
    expect(getExecutionPayload).toHaveBeenCalledWith(id, output, 0, expect.any(AbortSignal))
    wrapper.unmount()
  })

  it('收尾请求可从模型节点展开实际使用的工具字符预算', async () => {
    vi.mocked(getExecutionEvents).mockResolvedValueOnce({
      items: [{ ...item, data: { tool_conclusion_input: { tool_budget_payload_id: output } } }],
      next_after_seq: null,
    })
    vi.mocked(getExecutionPayload).mockResolvedValueOnce(body(output, 0))
    const wrapper = mount(EvidenceEvents, { props: { traceId: id } })
    await flushPromises()
    const budget = wrapper.get<HTMLDetailsElement>('details.payload-details')
    expect(budget.get('summary').text()).toBe('收尾工具材料的字符预算')
    budget.element.open = true
    await budget.trigger('toggle')
    await flushPromises()
    expect(getExecutionPayload).toHaveBeenCalledWith(id, output, 0, expect.any(AbortSignal))
    wrapper.unmount()
  })

  it('时间线空状态和后续事件使用实际顺序号', async () => {
    const wrapper = mount(EvidenceEvents, { props: { traceId: id } })
    await flushPromises()
    expect(wrapper.text()).toContain('当前没有已提交的事件')
    vi.mocked(getExecutionEvents).mockResolvedValueOnce({ items: [{ ...item, event_type: 'analysis.minute_price_basis' }], next_after_seq: 4 })
      .mockResolvedValueOnce({ items: [], next_after_seq: null })
    await wrapper.setProps({ traceId: other })
    await flushPromises()
    expect(wrapper.text()).toContain('校正分钟末价与日线极值的表述')
    await wrapper.get('.event-action').trigger('click')
    await flushPromises()
    expect(getExecutionEvents).toHaveBeenLastCalledWith(other, 4, undefined, expect.any(AbortSignal))
    expect(wrapper.find('.event-action').exists()).toBe(false)
    wrapper.unmount()
  })

  it('正文展开后才读取，逐块展示并将标签作为纯文本', async () => {
    vi.mocked(getExecutionPayload).mockImplementation(async (_trace, payloadId, index) => body(payloadId, index))
    const wrapper = mount(EvidencePayload, { props: { traceId: id, payloadId: input, label: '模型请求' } })
    expect(getExecutionPayload).not.toHaveBeenCalled()
    wrapper.get('details').element.open = true
    await wrapper.get('details').trigger('toggle')
    await flushPromises()
    expect(wrapper.get('pre').text()).toContain('<script>禁止执行</script>')
    expect(wrapper.find('script').exists()).toBe(false)
    expect(wrapper.text()).toContain('第 1 / 2 块')
    await wrapper.findAll('nav button')[1].trigger('click')
    await flushPromises()
    expect(wrapper.get('pre').text()).toContain('分块内容 1')
    expect(getExecutionPayload).toHaveBeenLastCalledWith(id, input, 1, expect.any(AbortSignal))
    wrapper.unmount()
  })

  it('已过期正文不会发起请求', async () => {
    const wrapper = mount(EvidencePayload, { props: { traceId: id, payloadId: input, label: '历史输出', expired: true } })
    wrapper.get('details').element.open = true
    await wrapper.get('details').trigger('toggle')
    expect(wrapper.text()).toContain('正文已过期')
    expect(getExecutionPayload).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('后一块读取失败可重试同一块，并区分采集和生产者的不完整状态', async () => {
    vi.mocked(getExecutionPayload)
      .mockResolvedValueOnce({ ...body(input, 0), producer_complete: false })
      .mockRejectedValueOnce(apiError(500, '证据正文完整性校验失败'))
      .mockResolvedValueOnce({ ...body(input, 1), capture_complete: false })
      .mockResolvedValueOnce(body(input, 0))
    const wrapper = mount(EvidencePayload, { props: { traceId: id, payloadId: input, label: '模型返回' } })
    wrapper.get('details').element.open = true
    await wrapper.get('details').trigger('toggle')
    await flushPromises()
    expect(wrapper.text()).toContain('生产者返回不完整')
    expect(wrapper.text()).not.toContain('采集不完整')

    await wrapper.findAll('nav button')[1].trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('证据正文完整性校验失败')
    expect(wrapper.get('pre').text()).toContain('分块内容 0')
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(getExecutionPayload).toHaveBeenLastCalledWith(id, input, 1, expect.any(AbortSignal))
    expect(wrapper.text()).toContain('采集不完整')
    expect(wrapper.text()).not.toContain('生产者返回不完整')
    expect(wrapper.findAll('nav button')[1].attributes('disabled')).toBeDefined()
    await wrapper.findAll('nav button')[0].trigger('click')
    await flushPromises()
    expect(wrapper.get('pre').text()).toContain('分块内容 0')
    wrapper.unmount()
  })

  it('指标入口按需加载、展示空状态并选择最新记录', async () => {
    const wrapper = mount(ExecutionIndex)
    expect(listExecutions).not.toHaveBeenCalled()
    wrapper.get('details').element.open = true
    await wrapper.get('details').trigger('toggle')
    await flushPromises()
    expect(wrapper.text()).toContain('当前没有已归档的执行记录')
    vi.mocked(listExecutions).mockResolvedValueOnce({ items: [detail], next_cursor: null })
    await wrapper.get('.index-action').trigger('click')
    await flushPromises()
    await wrapper.get('.run-entry').trigger('click')
    expect(wrapper.emitted('select')).toEqual([[id]])
    wrapper.unmount()
  })

  it('执行列表加载失败后重试，使用服务端游标追加且保留原记录', async () => {
    vi.mocked(listExecutions)
      .mockRejectedValueOnce(apiError(503, '归档正在恢复'))
      .mockResolvedValueOnce({ items: [detail], next_cursor: 'next-list' })
      .mockResolvedValueOnce({ items: [{ ...detail, trace_id: other, entrypoint: 'chat.feishu' }], next_cursor: null })
    const wrapper = mount(ExecutionIndex)
    wrapper.get('details').element.open = true
    await wrapper.get('details').trigger('toggle')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('归档正在恢复')
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    const more = wrapper.findAll('.index-action').find((button) => button.text() === '加载更多记录')!
    await more.trigger('click')
    await flushPromises()
    expect(listExecutions).toHaveBeenLastCalledWith({ limit: 20, cursor: 'next-list' }, expect.any(AbortSignal))
    const records = wrapper.findAll('.run-entry')
    expect(records.map((record) => record.find('strong').text())).toEqual(['网页对话', '飞书对话'])
    expect(wrapper.text()).not.toContain('加载更多记录')
    await records[1].trigger('click')
    expect(wrapper.emitted('select')).toEqual([[other]])
    wrapper.unmount()
  })
})
