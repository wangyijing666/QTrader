import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import TraceDrawer from '../TraceDrawer.vue'
import type { TracePayload, TraceTreePayload } from '@/api/metrics'

const trace: TracePayload = {
  trace_id: 'trace-1',
  event_count: 2,
  summary: {
    type: 'conversation_summary',
    ts: 1000,
    event_type: 'conversation_summary',
    duration_ms: 1200,
    llm_calls: 2,
    tool_calls: 1,
    outcome: 'stop',
  },
  events: [
    { ts: 1000, event_type: 'model.requesting', model: 'm1' },
    { ts: 1900, event_type: 'model.completed', model: 'm1', duration_ms: 900 },
  ],
}

const tree: TraceTreePayload = {
  trace_id: 'trace-1',
  event_count: 2,
  span_count: 3,
  truncated: false,
  ignored_synthetic: 2,
  root: {
    span_id: 'r1',
    parent_id: null,
    kind: 'run',
    name: 'r1',
    start_ts: 1000,
    duration_ms: 1200,
    status: 'ok',
    tokens: null,
    cost: null,
    children: [
      {
        span_id: 'turn-1',
        parent_id: 'r1',
        kind: 'turn',
        name: 'turn 1',
        start_ts: 1000,
        duration_ms: 900,
        status: 'ok',
        tokens: null,
        cost: null,
        children: [
          {
            span_id: 'resp1',
            parent_id: 'turn-1',
            kind: 'model',
            name: 'm1',
            start_ts: 1000,
            duration_ms: 900,
            status: 'ok',
            tokens: { input: 100, output: 20, cached: 0, reasoning: 0 },
            cost: 0.01,
            children: [],
          },
        ],
      },
    ],
  },
}

describe('TraceDrawer', () => {
  it('回合主动停止显示独立终态', () => {
    const stopped = { ...trace, summary: { ...trace.summary!, outcome: 'cancelled' } }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace: stopped, tree, embeddedId: 'review' } })
    expect(wrapper.get('.trace-summary').text()).toContain('本轮已停止')
    wrapper.unmount()
  })

  it('路由结构失败展示子任务及条件字段，不需要原始模型输出', () => {
    const route = {
      span_id: 'route', parent_id: 'r1', kind: 'routing' as const, name: '意图识别与拆分',
      start_ts: 1000, duration_ms: 900, status: 'error' as const, tokens: null, cost: null, children: [],
      events: [{ type: 'routing.invalid_plan', ts: 1900, task_id: 2, field: 'depends_on',
        error_kind: 'unsupported_dependency' }],
    }
    const root = { ...tree.root!, children: [route] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root }, embeddedId: 'review' } })
    const overview = wrapper.get('[aria-label="复盘概览"]')
    expect(overview.text()).toContain('子任务 2')
    expect(overview.text()).toContain('条件依赖')
    expect(overview.text()).toContain('仅条件新闻可引用前置报价')
    wrapper.unmount()
  })

  it('对话默认展示子任务结果、失败证据和已采集的耗时，能跳到对应 Span', async () => {
    const root = { ...tree.root!, end_ts: 2200, events: [{ type: 'routing.outcomes', ts: 2200, tasks: [
      { task_id: 1, kind: 'quote', status: 'failed' },
      { task_id: 2, kind: 'plan_read', status: 'no_data' },
    ] }], children: [...tree.root!.children, {
      span_id: 'failed-quote', parent_id: 'r1', kind: 'tool' as const, name: 'get_market_quote',
      start_ts: 1900, end_ts: 2200, duration_ms: 300, duration_source: 'measured' as const,
      status: 'error' as const, tokens: null, cost: null, children: [],
      events: [{ type: 'action.failed', ts: 2200, task_id: 1, source: 'chat_subtasks', failure_reason: '工具查询超时',
        error_kind: 'upstream_timeout', input: { code: '600519' } }],
    }, {
      span_id: 'plan-read', parent_id: 'r1', kind: 'tool' as const, name: 'get_trade_plan',
      start_ts: 2190, end_ts: 2200, duration_ms: 10, status: 'ok' as const, tokens: null, cost: null, children: [],
      events: [{ type: 'action.completed', ts: 2200, task_id: 2, source: 'chat_subtasks',
        output: { plan_status: 'not_found' } }],
    }, {
      span_id: 'preview-step', parent_id: 'r1', kind: 'tool' as const, name: 'collect_plan_fundamentals',
      start_ts: 2190, end_ts: 2200, duration_ms: 10, status: 'error' as const, tokens: null, cost: null, children: [],
      events: [{ type: 'action.failed', ts: 2200, task_id: 2, source: 'trade_plan_preview',
        failure_reason: '研报接口不可用' }],
    }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root }, embeddedId: 'review' } })
    const overview = wrapper.get('[aria-label="复盘概览"]')
    expect(overview.text()).toContain('个股行情')
    expect(overview.text()).toContain('工具查询超时')
    expect(overview.text()).toContain('查询计划')
    expect(overview.text()).toContain('无数据')
    expect(overview.get('button[aria-label="查看子任务 2 的节点证据"]').text()).toContain('未生成')
    expect(overview.get('button[aria-label="查看子任务 2 的节点证据"]').text()).not.toContain('研报接口不可用')
    expect(overview.text()).toContain('900 毫秒')
    expect(overview.text()).toContain('300 毫秒')
    await overview.get('button[aria-label="查看子任务 1 的节点证据"]').trigger('click')
    const detail = wrapper.get('.span-detail')
    expect(detail.text()).toContain('failed-quote')
    expect(detail.text()).toContain('600519')
    expect(detail.text()).toContain('upstream_timeout')
    wrapper.unmount()
  })

  it('只有事件时明确提示未归档子任务与耗时，不把缺失数据当作成功', () => {
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: null, embeddedId: 'review' } })
    const overview = wrapper.get('[aria-label="复盘概览"]')
    expect(overview.text()).toContain('未归档子任务结果')
    expect(overview.text()).toContain('没有已采集的环节耗时')
    expect(overview.text()).not.toContain('已完成')
    wrapper.unmount()
  })

  it('关闭时不渲染抽屉', () => {
    const wrapper = mount(TraceDrawer, { props: { open: false, trace: null } })
    expect(wrapper.find('.trace-overlay').exists()).toBe(false)
    wrapper.unmount()
  })

  it('打开时显示摘要与调用树', () => {
      const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree } })
    expect(wrapper.find('.trace-panel').exists()).toBe(true)
    const text = wrapper.text()
    expect(text).toContain('对话追踪')
    expect(text).toContain('1,200 毫秒')
    expect(text).toContain('turn 1')
    expect(text).toContain('100→20 词元')
    expect(text).toContain('忽略 2 条合成事件')
    expect(wrapper.findAll('.tree-row')).toHaveLength(3)
    wrapper.unmount()
  })

  it('切换原始事件 tab 后显示事件序列', async () => {
    const failedTrace = { ...trace, events: [...trace.events, {
      ts: trace.events[0].ts, event_type: 'action.failed', action_name: 'get_trade_plan',
      success: false, failure_reason: '数据库连接失败',
    }, {
      ts: trace.events[0].ts, event_type: 'clarification.resumed',
      clarification_id: 'clarify-1', origin_trace_id: 'trace-before',
    }, {
      ts: trace.events[0].ts, event_type: 'plan_approval.saved',
      execution_id: 'approval-1', plan_version_id: 23,
    }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace: failedTrace, tree } })
    const tabs = wrapper.findAll('.trace-tabs button')
    await tabs.find(tab => tab.text() === '事件时间线')!.trigger('click')
    const text = wrapper.text()
    expect(text).toContain('model.completed')
    expect(text).toContain('+0.90 秒')
    expect(wrapper.get('.event-fail.event-reason').text()).toBe('数据库连接失败')
    expect(text).toContain('发起轮轨迹 trace-before')
    expect(text).toContain('审批 approval-1 · 版本 23')
    wrapper.unmount()
  })

  it('旧评测保留调用树并明确提示没有对话正文', async () => {
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree, messages: [] } })
    expect(wrapper.text()).toContain('评测归档追踪')
    expect(wrapper.findAll('.tree-row')).toHaveLength(3)
    await wrapper.findAll('.trace-tabs button').find(tab => tab.text() === '评测对话')!.trigger('click')
    expect(wrapper.text()).toContain('这次评测未保留对话正文')
    wrapper.unmount()
  })

  it('折叠 turn 后子节点不再渲染', async () => {
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree } })
    expect(wrapper.findAll('.tree-row')).toHaveLength(3)
    await wrapper.findAll('.tree-toggle')[1].trigger('click')
    expect(wrapper.findAll('.tree-row')).toHaveLength(2)
    wrapper.unmount()
  })

  it('在独立检查区展示选中节点，切换节点时不改变调用树', async () => {
    const wrapper = mount(TraceDrawer, {
      props: { open: true, trace, tree, embeddedId: 'review-tree' },
      attachTo: document.body,
    })
    await wrapper.findAll('.trace-tabs button').find((tab) => tab.text() === '调用树')!.trigger('click')
    await wrapper.get('button[aria-label="m1"]').trigger('click')
    expect(wrapper.get('.span-detail').element.closest('.tree-row')).toBeNull()
    expect(wrapper.get('.span-detail').text()).toContain('首段输出等待')
    expect(wrapper.get('.span-detail').text()).toContain('输入 / 输出词元')
    await wrapper.get('.parent-span').trigger('click')
    expect(wrapper.get('.span-detail h2').text()).toBe('turn 1')
    expect(wrapper.get('.span-detail').text()).not.toContain('输入 / 输出词元')
    expect(wrapper.findAll('.tree-row')).toHaveLength(3)
    await wrapper.get('.inspector-back').trigger('click')
    expect(document.activeElement).toBe(wrapper.get('.is-selected .tree-name').element)
    wrapper.unmount()
  })

  it('子任务未执行时默认展示分支原因，不把成功的行情工具当作失败', async () => {
    const root = { ...tree.root!, events: [{ type: 'routing.outcomes', ts: 1900, tasks: [
      { task_id: 1, kind: 'quote', status: 'completed' },
      { task_id: 2, kind: 'news', status: 'failed', depends_on: 1, reason_code: 'condition_quote_stale' },
    ] }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root } } })
    expect(wrapper.get('.review-overview').text()).toContain('新闻')
    await wrapper.get('button[aria-label="查看子任务 2 的节点证据"]').trigger('click')
    expect(wrapper.get('.span-detail').text()).toContain('报价快照不能证明当天涨跌')
    wrapper.unmount()
  })

  it('联网请求未授权时，显示没有发起搜索的原因', async () => {
    const root = { ...tree.root!, events: [{ type: 'routing.outcomes', ts: 1900, tasks: [
      { task_id: 1, kind: 'web', status: 'failed', reason_code: 'web_authorization_missing' },
    ] }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root } } })
    expect(wrapper.get('.review-overview').text()).toContain('联网搜索')
    await wrapper.get('button[aria-label="查看子任务 1 的节点证据"]').trigger('click')
    expect(wrapper.get('.span-detail').text()).toContain('本轮没有独立的公网搜索命令')
    wrapper.unmount()
  })

  it('点开失败的叶节点可核对参数、原因、耗时和缺失起点', async () => {
    const failed = {
      ...tree,
      root: {
        ...tree.root!, kind: 'tool' as const, name: 'get_market_quote', children: [],
        status: 'error' as const, start_ts: null, end_ts: 1900, duration_ms: 900, orphan: true,
        events: [{ type: 'action.failed', ts: 1900, task_id: 2,
          failure_reason: '工具查询超时', input: { code: '600519' }, output: { outcome: 'failed' } }],
      },
    }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: failed } })
    const tool = wrapper.get('button.tree-name')
    expect(tool.text()).toContain('实时行情')
    expect(tool.attributes('title')).toBe('get_market_quote')
    expect(tool.attributes('aria-expanded')).toBe('false')
    await tool.trigger('click')
    expect(tool.attributes('aria-expanded')).toBe('true')
    const detail = wrapper.get('.span-detail')
    expect(detail.get('h2').get('code').text()).toBe('get_market_quote')
    for (const value of ['实时行情', '涨跌幅、成交量和盘口', '600519', '工具查询超时', '900 毫秒', '未采集', '北京时间', '子任务 2']) {
      expect(detail.text()).toContain(value)
    }
    wrapper.unmount()
  })

  it('显示各搜索来源的结果与缓存标记', async () => {
    const root = { ...tree.root!, kind: 'tool' as const, name: 'web_search', children: [],
      events: [{ type: 'action.completed', ts: 1900, output: { search_tavily_mcp: 'unavailable',
        search_agently: 'empty', search_ddgs: 'returned', search_cache: 'reused' } }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root } } })
    await wrapper.get('button.tree-name').trigger('click')
    const detail = wrapper.get('.span-detail').text()
    for (const value of ['Tavily MCP', '搜索工具未就绪', 'Agently 搜索', '未返回候选',
      'ddgs 搜索', '已返回候选', '来源状态来自原查询']) {
      expect(detail).toContain(value)
    }
    wrapper.unmount()
  })

  it('计划资料读取部分失败时，在同一 Span 区分空记录和来源不可用', async () => {
    const root = { ...tree.root!, kind: 'tool' as const, name: 'collect_plan_fundamentals', children: [],
      events: [{ type: 'action.failed', ts: 1900, task_id: 3, output: { financial_status: 'empty',
        research_status: 'unavailable', media_status: 'available', items_count: 2 } }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root } } })
    await wrapper.get('button.tree-name').trigger('click')
    const detail = wrapper.get('.span-detail').text()
    expect(detail).toMatch(/本地财务\s*未查到记录/)
    expect(detail).toMatch(/研报\s*数据源不可用/)
    expect(detail).toMatch(/本地媒体索引\s*已取得索引/)
    expect(detail).toContain('子任务 3')
    wrapper.unmount()
  })

  it('在计划查询节点展示实际读取的版本', async () => {
    const root = { ...tree.root!, kind: 'tool' as const, name: 'get_trade_plan', children: [],
      events: [{ type: 'action.completed', ts: 1900, output: { plan_status: 'active', plan_version_id: 17 } }] }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root } } })
    await wrapper.get('button.tree-name').trigger('click')
    expect(wrapper.get('.span-detail').text()).toMatch(/计划版本\s*17/)
    wrapper.unmount()
  })

  it('在 K 线节点展示返回条数、末根日期和数据源', async () => {
    const kline = {
      ...tree,
      root: {
        ...tree.root!, kind: 'tool' as const, name: 'get_kline_data', children: [],
        events: [{ type: 'action.completed', ts: 1900,
          output: { items_count: 5, last_date: '20261112', data_source: 'mysql' } }],
      },
    }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: kline } })
    await wrapper.get('button.tree-name').trigger('click')
    const detail = wrapper.get('.span-detail')
    for (const value of ['返回条数', '最后一条日期', '20261112', '数据源', 'mysql']) {
      expect(detail.text()).toContain(value)
    }
    wrapper.unmount()
  })

  it('旧消息的同名调用无法唯一定位时不猜测，可独立定位失败节点', async () => {
    const root = tree.root!
    const toolName = 'get_market_quote'
    const tools = ['a', 'b'].map(id => ({
      ...root, span_id: id, parent_id: root.span_id, name: toolName, kind: 'tool' as const,
      children: [], status: id === 'a' ? 'ok' as const : 'error' as const,
      events: [{ type: 'action.completed', ts: 1800, input: { code: '600519' },
        failure_reason: id === 'b' ? '行情不可用' : undefined }],
    }))
    const wrapper = mount(TraceDrawer, { props: {
      open: true, trace, tree: { ...tree, root: { ...root, children: tools } },
      toolTarget: { name: toolName, label: '实时行情', args: { code: '600519' }, done: true },
    } })
    expect(wrapper.text()).toContain('无法唯一定位')
    expect(wrapper.find('.span-detail').exists()).toBe(false)
    await wrapper.get('.trace-notice button').trigger('click')
    expect(wrapper.get('.span-detail').text()).toContain('行情不可用')
    wrapper.unmount()
  })

  it('公告节点区分查询空态和正文未核实', async () => {
    const root = {
      ...tree.root!, kind: 'tool' as const, name: 'query_plan_disclosures', children: [],
      events: [{ type: 'action.completed', ts: 1800,
        output: { items_count: 0, disclosure_status: 'empty', verification_status: 'index_only' } }],
    }
    const wrapper = mount(TraceDrawer, { props: { open: true, trace, tree: { ...tree, root } } })
    await wrapper.get('button.tree-name').trigger('click')
    expect(wrapper.get('.span-detail').text()).toContain('公告查询状态未查到记录')
    expect(wrapper.get('.span-detail').text()).toContain('正文核验仅索引，正文未核实')
    wrapper.unmount()
  })

  it('树为空时显示空态而不是崩溃', () => {
    const wrapper = mount(TraceDrawer, {
      props: { open: true, trace, tree: { ...tree, root: null, span_count: 0 } },
    })
    expect(wrapper.text()).toContain('没有可展示的调用树')
    wrapper.unmount()
  })

  it('编排层占位节点显示标记', () => {
    const wrapper = mount(TraceDrawer, {
      props: { open: true, trace, tree: { ...tree, root: { ...tree.root!, synthetic: true } } },
    })
    expect(wrapper.text()).toContain('编排层')
    wrapper.unmount()
  })

  it('截断时显示提示', () => {
    const wrapper = mount(TraceDrawer, {
      props: { open: true, trace, tree: { ...tree, truncated: true } },
    })
    expect(wrapper.text()).toContain('已截断')
    wrapper.unmount()
  })

  it('点击关闭按钮触发 close', async () => {
    const wrapper = mount(TraceDrawer, { props: { open: true, trace } })
    await wrapper.find('.trace-close').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })

  it('原生对话框的关闭事件触发 close', async () => {
    const wrapper = mount(TraceDrawer, { props: { open: true, trace } })
    await wrapper.get('dialog').trigger('close')
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })

  it('空 trace 显示空态而不是报错', () => {
    const wrapper = mount(TraceDrawer, {
      props: { open: true, trace: { trace_id: 'x', event_count: 0, summary: null, events: [] } },
    })
    expect(wrapper.text()).toContain('没有找到这次对话的事件')
    wrapper.unmount()
  })
})
