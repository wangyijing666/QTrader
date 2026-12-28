/**
 * MetricsPage 组件测试（spec 92 一期 + 二期）
 *
 * 锁住：
 * - 五个时间窗口切换后所有区域同步刷新，URL 保持窗口参数；
 * - 空数据 / 单块失败不崩，页面不出现 NaN / undefined；
 * - 可见的中文指标说明、时间角标及单价缺失提示；
 * - 对话行点击后拉取 trace 并打开抽屉。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { getExecution, getExecutionSpans } from '@/api/observability'
import type { ExecutionDetail } from '@/api/observability'

const mocks = vi.hoisted(() => ({
  getOverview: vi.fn(),
  getTtft: vi.fn(),
  getTimeseries: vi.fn(),
  getConversations: vi.fn(),
  getTraceReview: vi.fn(),
  getAttribution: vi.fn(),
  getAlerts: vi.fn(),
  getEval: vi.fn(),
  getEvalHistory: vi.fn(),
  getEvalTrace: vi.fn(),
  getTokenUsage: vi.fn(),
  resetMetricsDashboard: vi.fn(),
}))

vi.mock('@/api/metrics', () => mocks)
vi.mock('@/api/observability', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/observability')>(),
  getExecution: vi.fn(),
  getExecutionSpans: vi.fn(),
  getExecutionClarifications: vi.fn().mockResolvedValue({ items: [], next_after_seq: null }),
}))
vi.mock('echarts', () => ({
  init: () => ({ setOption: vi.fn(), clear: vi.fn(), dispose: vi.fn() }),
}))

import MetricsPage from '../MetricsPage.vue'

const BUCKETS: Record<string, number[]> = {
  agent: [0.5, 1, 2, 5, 10, 30, 60, 120],
  llm: [0.5, 1, 2, 5, 10, 30],
  tool: [0.1, 0.5, 1, 5, 10, 30, 60],
}

function quantiles(metric: string, over: Record<string, unknown> = {}) {
  return {
    metric,
    metric_name: `qtrader_${metric}_duration_seconds`,
    window: 'all',
    window_semantics: 'cumulative_since_start',
    since: '2026-10-20 09:31:02',
    since_ts: 1792501862.0,
    unit: 'seconds',
    buckets: BUCKETS[metric],
    group_label: metric === 'agent' ? null : metric === 'llm' ? 'model' : 'tool_name',
    groups_by: metric === 'agent' ? null : metric === 'llm' ? 'model' : 'tool_name',
    samples: 12,
    count: 12,
    sum: 3.7,
    p50: 0.09,
    p90: 1.24,
    p95: 3.02,
    p99: 3.2,
    capped: false,
    low_sample: false,
    min_samples_recommended: { p50: 5, p90: 20, p95: 20, p99: 100 },
    groups: [],
    note: null,
    ...over,
  }
}

function ttft(over: Record<string, unknown> = {}) {
  return {
    ...quantiles('agent', {
      metric: 'ttft',
      metric_name: 'qtrader_llm_ttft_seconds',
      p50: 0.4,
      p90: 0.7,
      p95: 0.82,
      p99: 0.9,
      samples: 9,
      count: 9,
    }),
    ...over,
  }
}

function tokenUsage(over: Record<string, unknown> = {}) {
  return {
    window: 'all',
    window_semantics: 'cumulative_since_start',
    since: '2026-10-20 09:31:02',
    since_ts: 1792501862.0,
    currency: 'USD',
    note: null,
    totals: {
      input_tokens: 12000,
      output_tokens: 3000,
      total_tokens: 15000,
      total_cost: 0.00654,
      pricing_missing_models: [],
      cached_tokens: 8192,
      reasoning_tokens: 55,
    },
    models: [{
      model: 'deepseek-v4.1-flash',
      input_tokens: 12000,
      output_tokens: 3000,
      total_tokens: 15000,
      input_per_1k: 0.00027,
      output_per_1k: 0.0011,
      input_cost: 0.00324,
      output_cost: 0.0033,
      total_cost: 0.00654,
      status: 'ok',
      cached_tokens: 8192,
      reasoning_tokens: 55,
    }],
    ...over,
  }
}

function overview(window = 'all', over: Record<string, unknown> = {}) {
  return {
    window,
    quantiles: {
      agent: quantiles('agent', { window }),
      llm: quantiles('llm', { window }),
      tool: quantiles('tool', { window }),
    },
    tokens: tokenUsage({ window }),
    quality: {
      window,
      window_semantics: window === 'all' ? 'cumulative_since_start' : 'rolling_window',
      since: '2026-10-20 09:31:02',
      conversations: 2,
      tool_calls: 4,
      tool_failures: 1,
      tool_failure_rate: 0.25,
      zero_tool_conversations: 1,
      zero_tool_rate: 0.5,
      avg_llm_calls: 1.5,
      usage_missing: 0,
      top_failed_tools: [{ tool_name: 'get_market_quote', failures: 1 }],
    },
    kpi: {
      conversations: 2,
      llm_calls: 3,
      tool_calls: 4,
      tool_failures: 1,
      tool_failure_rate: 0.25,
    },
    ...over,
  }
}

function timeseries(window = 'all') {
  return {
    metric: 'requests',
    window,
    bucket_seconds: 300,
    points: [
      { ts: 1792501800, ts_iso: '2026-10-20 09:30:00', count: 1, sum: 1, p95: null },
      { ts: 1792502100, ts_iso: '2026-10-20 09:35:00', count: 2, sum: 2, p95: null },
    ],
  }
}

function conversations(window = 'all') {
  return {
    window,
    conversations: [{
      ts: 1792501800000,
      ts_iso: '2026-10-20 09:30:00',
      duration_ms: 1200,
      llm_calls: 2,
      tool_calls: 1,
      outcome: 'stop',
      trace_id: 'trace-abc-123',
      session_id: 's1',
      final_chars: 120,
    }],
  }
}

function mockNormal() {
  mocks.getOverview.mockImplementation((window: string) => Promise.resolve(overview(window)))
  mocks.getTtft.mockResolvedValue(ttft())
  mocks.getTimeseries.mockImplementation((metric: string, window: string) =>
    Promise.resolve({ ...timeseries(window), metric }))
  mocks.getConversations.mockImplementation((window: string) => Promise.resolve(conversations(window)))
  mocks.getEvalHistory.mockResolvedValue({ offset: 0, limit: 20, reports: [], has_more: false })
  mocks.getEval.mockResolvedValue({
    available: true,
    note: null,
    report_file: 'eval_20261021T063029.json',
    mode: 'mock',
    started_at: '2026-10-21T06:30:29+08:00',
    case_count: 22,
    assertion_instances: 73,
    pass_rate: 1.0,
    by_assertion: { tool_choice: 1.0, role_boundary: 1.0 },
    metrics: { tool_selection_accuracy: 1.0, hallucination_rate: 0.0, memory_hit_rate: null },
    thresholds_met: true,
    manual_review_required: true,
    failures: [],
    new_failures: [],
    fixed: [],
  })
  mocks.getAlerts.mockResolvedValue({
    window: '24h',
    alerts: [{ metric: 'tool_failure_rate', level: 'warn', current: 0.25, previous: 0.1,
               message: '工具错误率从 10.0% 升到 25.0%（+15.0 个百分点，阈值 10）' }],
    insufficient_data: false,
  })
  mocks.getAttribution.mockResolvedValue({
    window: 'all',
    by_trace: [{ trace_id: 'trace-abc-123', cost: 0.04, llm_calls: 2, tokens: 15000, tool_calls: 1 }],
    by_tool: [{ tool_name: 'get_market_quote', downstream_calls: 1, downstream_cost: 0.02, attributed: true }],
    by_round: [{ round: 1, input_tokens: 12000, output_tokens: 3000, cost: 0.04, calls: 2 }],
    resend_cost: { estimated: true, method: 'input_delta', tokens: 900, cost: 0.002, coefficient: 0.06 },
    total_cost: 0.04,
    unattributed_cost: 0.02,
    note: null,
  })
  mocks.getTraceReview.mockResolvedValue({
    tree: { trace_id: 'trace-abc-123', event_count: 2, span_count: 1, truncated: false, root: null },
    trace: {
      trace_id: 'trace-abc-123',
      event_count: 2,
      summary: {
        type: 'conversation_summary',
        ts: 1792501800000,
        event_type: 'conversation_summary',
        duration_ms: 1200,
        llm_calls: 2,
        tool_calls: 1,
        outcome: 'stop',
      },
      events: [
        { ts: 1792501800000, event_type: 'model.requesting', model: 'm1' },
        { ts: 1792501800900, event_type: 'model.completed', model: 'm1', duration_ms: 900 },
      ],
    },
  })
}

describe('MetricsPage（指标看板）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.replaceState({}, '', '/')
    mockNormal()
  })

  it('取消清除保留历史；确认后从新起点重载，丢弃晚到的旧刷新结果', async () => {
    const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
    vi.stubGlobal('confirm', confirm)
    const wrapper = mount(MetricsPage)
    try {
      await flushPromises()
      await wrapper.get('.reset-btn').trigger('click')
      expect(mocks.resetMetricsDashboard).not.toHaveBeenCalled()
      expect(wrapper.text()).toContain('模拟评测（规则校验）')

      let finishOldRefresh!: (value: ReturnType<typeof overview>) => void
      mocks.getOverview.mockReturnValueOnce(new Promise(resolve => { finishOldRefresh = resolve }))
      await wrapper.get('.metrics-toolbar button.toolbar-btn').trigger('click')
      const since = '2026-11-13 11:30:00'
      mocks.resetMetricsDashboard.mockResolvedValueOnce({ dashboard_since: since })
      mocks.getOverview.mockResolvedValueOnce({ ...overview('all'), dashboard_since: since })
      mocks.getEval.mockResolvedValue({ available: false, note: '清除后暂无新的评测记录。' })
      await wrapper.get('.reset-btn').trigger('click')
      await flushPromises()
      finishOldRefresh(overview('all'))
      await flushPromises()

      expect(wrapper.text()).toContain(`统计起点 ${since}`)
      expect(wrapper.text()).toContain('清除后暂无新的评测记录。')
      expect(wrapper.text()).not.toContain('模拟评测（规则校验）')
      expect(mocks.getEval).toHaveBeenLastCalledWith(undefined)
      expect(mocks.getEvalHistory).toHaveBeenLastCalledWith(0)
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })

  it('用中文显示统计窗口、耗时含义、用量和对话状态', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()

    expect(wrapper.findAll('.kpi-cell')).toHaveLength(4)
    const card = (metric: string) => wrapper.get(`.stat-card[data-metric="${metric}"]`)
    expect(card('agent').get('.stat-card-description').text()).toContain('约 95% 的对话')
    expect(card('llm').get('.stat-card-description').text()).toContain('单次模型调用')
    expect(card('tool').get('.stat-card-description').text()).toContain('单次工具执行')
    expect(card('ttft').get('.stat-card-description').text()).toContain('第一段流式内容')
    expect(card('ttft').get('.stat-card-unit').text()).toBe('秒')
    for (const metric of ['trend', 'quality', 'attribution']) {
      expect(card(metric).get('.stat-card-subtitle').text()).toBe('全部')
    }
    expect(card('tokens').get('.stat-card-subtitle').text()).toBe('本次启动以来')
    expect(wrapper.text()).toContain('P50 是中位数')
    expect(wrapper.text()).toContain('词元用量与估算成本')
    expect(wrapper.text()).not.toMatch(/qtrader_\w+|cumulative_since_start|\bLLM\b/)
    expect(wrapper.text()).toContain('对话质量')
    expect(wrapper.text()).toContain('最近对话')
    const recent = wrapper.get('[data-testid="conversations-table"]')
    expect(recent.text()).toContain('轨迹编号')
    expect(recent.get('tbody tr').text()).toContain('已返回回复')
    expect(recent.get('tbody tr').text()).toContain('毫秒')

    expect(mocks.getOverview).toHaveBeenCalledWith('all')
    expect(mocks.getTtft).toHaveBeenCalledWith('all')
    expect(mocks.getConversations).toHaveBeenCalledWith('all', 20)
    expect(mocks.getTimeseries).toHaveBeenCalledWith('requests', 'all')
    wrapper.unmount()
  })

  it('五个窗口按钮齐全，切换 1h 后所有区域带新窗口重拉并写入 URL', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()

    const buttons = wrapper.findAll('.window-btn')
    expect(buttons.map(b => b.text())).toEqual(['5 分钟', '1 小时', '24 小时', '7 天', '全部'])

    await buttons[1].trigger('click')
    await flushPromises()

    expect(mocks.getOverview).toHaveBeenLastCalledWith('1h')
    expect(mocks.getTtft).toHaveBeenLastCalledWith('1h')
    expect(mocks.getConversations).toHaveBeenLastCalledWith('1h', 20)
    expect(mocks.getTimeseries).toHaveBeenLastCalledWith('requests', '1h')
    const trendCard = wrapper.get('.stat-card[data-metric="trend"]')
    expect(trendCard.get('.stat-card-subtitle').text()).toBe('1 小时')
    expect(window.location.search).toContain('window=1h')
    wrapper.unmount()
  })

  it('空数据不崩：null / 空数组都渲染 -- 与空态，不出现 NaN/undefined', async () => {
    mocks.getOverview.mockResolvedValue(null)
    mocks.getTtft.mockResolvedValue(null)
    mocks.getTimeseries.mockResolvedValue({ metric: 'requests', window: 'all', bucket_seconds: 300, points: [] })
    mocks.getConversations.mockResolvedValue({ window: 'all', conversations: [] })

    const wrapper = mount(MetricsPage)
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('--')
    expect(text).toContain('当前窗口暂无对话')
    expect(text).not.toContain('NaN')
    expect(text).not.toContain('undefined')
    expect(wrapper.findAll('.stat-card.is-error')).toHaveLength(0)
    wrapper.unmount()
  })

  it('单块失败只让该区域进入错误态，其它区域照常渲染', async () => {
    mocks.getOverview.mockRejectedValue(new Error('boom'))
    mocks.getTokenUsage.mockRejectedValue(new Error('boom'))

    const wrapper = mount(MetricsPage)
    await flushPromises()

    expect(wrapper.findAll('.stat-card.is-error').length).toBeGreaterThan(0)
    expect(wrapper.text()).toContain('首段输出等待（P95）')
    expect(wrapper.text()).toContain('最近对话')
    wrapper.unmount()
  })

  it('对话质量直接说明失败率、直答占比、平均模型调用次数与未返回用量', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('25.0%')
    expect(text).toContain('50.0%')
    expect(text).toContain('1.5')
    expect(text).toContain('平均模型调用次数')
    expect(text).toContain('用量未上报的调用')
    const failedTool = wrapper.get('ul[aria-label="失败最多的工具"] li')
    expect(failedTool.text()).toContain('实时行情')
    expect(failedTool.text()).toContain('查询单只证券最近一笔报价的价格、涨跌幅、成交量和盘口。')
    expect(failedTool.get('code').text()).toBe('get_market_quote')
    expect(failedTool.text()).toContain('失败 1 次')
    wrapper.unmount()
  })

  it('失败工具显示中文用途，未登记的工具保留原始编号及真实失败次数', async () => {
    mocks.getOverview.mockResolvedValue(overview('all', {
      quality: {
        ...overview().quality,
        top_failed_tools: [
          { tool_name: 'get_sector_intraday', failures: 12 },
          { tool_name: 'get_intraday_data', failures: 10 },
          { tool_name: 'get_archived_stock_candidates', failures: 5 },
          { tool_name: 'mcp_custom_tool', failures: 2 },
        ],
      },
    }))

    const wrapper = mount(MetricsPage)
    await flushPromises()

    const items = wrapper.get('ul[aria-label="失败最多的工具"]').findAll('li')
    expect(items.map(item => item.get('code').text())).toEqual([
      'get_sector_intraday', 'get_intraday_data', 'get_archived_stock_candidates', 'mcp_custom_tool',
    ])
    expect(items[0].text()).toContain('板块五分钟行情')
    expect(items[0].text()).toContain('查询指定板块或个股所属行业在某个交易日的五分钟走势。')
    expect(items[0].text()).toContain('失败 12 次')
    expect(items[1].text()).toContain('指定交易日分时')
    expect(items[1].text()).toContain('查询单只证券某个交易日的分时行情。')
    expect(items[1].text()).toContain('失败 10 次')
    expect(items[2].text()).toContain('归档选股')
    expect(items[2].text()).toContain('从通达信归档日线按近五日成交额和涨跌幅筛选 A 股。')
    expect(items[2].text()).toContain('失败 5 次')
    expect(items[3].text()).toContain('工具用途未登记')
    expect(items[3].text()).toContain('失败 2 次')
    wrapper.unmount()
  })

  it('单价缺失：成本列 --、状态「单价未配置」、并提示合计不完整', async () => {
    mocks.getOverview.mockResolvedValue(overview('all', {
      tokens: tokenUsage({
        totals: {
          input_tokens: 2000, output_tokens: 500, total_tokens: 2500,
          total_cost: 0, pricing_missing_models: ['unknown-model'],
        },
        models: [{
          model: 'unknown-model', input_tokens: 2000, output_tokens: 500,
          total_tokens: 2500, input_per_1k: null, output_per_1k: null,
          input_cost: null, output_cost: null, total_cost: null,
          status: 'pricing_missing',
        }],
      }),
    }))

    const wrapper = mount(MetricsPage)
    await flushPromises()

    const table = wrapper.find('[data-testid="token-table"]')
    expect(table.text()).toContain('unknown-model')
    expect(table.text()).toContain('单价未配置')
    expect(table.text()).toContain('--')
    expect(table.text()).not.toContain('0.000000')
    expect(wrapper.text()).toContain('部分模型单价未配置')
    wrapper.unmount()
  })

  it('模型单价的补充说明仍可通过说明按钮查看', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()

    const buttons = wrapper.findAll('.metric-info-btn')
    expect(buttons).toHaveLength(1)
    expect(buttons[0].attributes('aria-label')).toBe('词元用量与估算成本说明')
    expect(wrapper.get('[role="tooltip"]').text()).toContain('费用按模型单价估算')
    wrapper.unmount()
  })

  it('趋势 tab 切换只重拉趋势，并带对应指标', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()

    const tabs = wrapper.findAll('.trend-tab')
    expect(tabs.map(t => t.text())).toEqual(['对话数', '模型耗时（P95）', '词元用量'])
    await tabs[1].trigger('click')
    await flushPromises()

    expect(mocks.getTimeseries).toHaveBeenLastCalledWith('p95_llm', 'all')
    expect(tabs[1].attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('.stat-card[data-metric="trend"] .stat-card-description').text()).toContain('约 95% 的模型调用')
    wrapper.unmount()
  })

  it('点击对话行拉取 trace 并打开抽屉', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()

    await wrapper.find('[data-testid="conversations-table"] tbody tr').trigger('click')
    await flushPromises()

    expect(mocks.getTraceReview).toHaveBeenCalledWith('trace-abc-123')
    expect(wrapper.find('.trace-panel').exists()).toBe(true)
    expect(wrapper.text()).toContain('对话追踪')
    // 默认展示调用树，切到原始事件后才显示事件名
    await wrapper.findAll('.trace-tabs button').find(tab => tab.text() === '事件时间线')!.trigger('click')
    expect(wrapper.text()).toContain('model.completed')
    wrapper.unmount()
  })

  it('展示逐项评测，费用未知不冒充零并可打开试次轨迹', async () => {
    mocks.getEval.mockResolvedValue({
      available: true, mode: 'live', note: null, report_file: 'eval_old_live.json',
      observation_limits: { cost: '费率时段不一致' },
      observations: {
        function: { trial_count: 3, passed: 2, failed: 0, execution_errors: 0, not_run: 1,
          trial_pass_rate: 2 / 3, task_pass_rate: 1, all_trials_pass_rate: 0 },
        performance: {
          first_visible_ms: { count: 1, p50: 150, p95: null, max: 150 },
          duration_ms: { count: 1, p50: 400, p95: null, max: 400 },
        },
        cost: { priced_trials: 0, no_model_trials: 1, total: null, per_passed: null, currency: null },
      },
      trials: [
        { case_id: 'outcome-001', trial: 1, trace_id: 'trace-abc-123', status: 'passed',
          archive_status: 'available', duration_ms: 400, first_visible_ms: 150,
          usage: { llm_calls: 1, cost: null, status: 'unpriced' } },
        { case_id: 'outcome-001', trial: 2, trace_id: 'trace-no-archive', status: 'passed',
          archive_status: 'missing', duration_ms: 400, first_visible_ms: 150,
          usage: { llm_calls: 0, cost: 0, status: 'no_model' } },
        { case_id: 'outcome-001', trial: 3, trace_id: null, status: 'not_run',
          reason: '计划试次未执行', archive_status: 'missing', duration_ms: null, first_visible_ms: null,
          usage: { llm_calls: null, cost: null, status: 'missing' } },
      ],
    })
    mocks.getEvalHistory.mockResolvedValue({ offset: 0, limit: 20, has_more: true, reports: [
      { report_file: 'eval_old_live.json', label: '第一轮评测', mode: 'live', started_at: '2026-11-12' },
    ] })
    mocks.getEvalTrace.mockRejectedValueOnce(new Error('暂时无法读取归档')).mockResolvedValue({
      trace: { trace_id: 'trace-abc-123', event_count: 0, events: [], summary: null },
      tree: null, messages: [{ role: 'assistant', content: '归档问答' }],
    })
    const wrapper = mount(MetricsPage)
    await flushPromises()

    expect(wrapper.text()).toContain('整题通过')
    expect(wrapper.text()).toContain('首个可见结果等待（中位数）')
    expect(wrapper.text()).toContain('费用未完整采集')
    expect(wrapper.text()).toContain('费用不可比：费率时段不一致')
    expect(wrapper.text()).toContain('未执行 1 次')
    const trialTable = wrapper.get('[data-testid="eval-trials"]')
    expect(trialTable.text()).toContain('归档缺失')
    expect(trialTable.findAll('tbody tr')[1].findAll('td').slice(4, 6).map(cell => cell.text())).toEqual(['0', '未调用模型'])
    expect(trialTable.findAll('tbody tr')[2].text()).toContain('未采集')
    expect(trialTable.findAll('button')).toHaveLength(1)
    await wrapper.get('#eval-history').setValue('eval_old_live.json')
    await flushPromises()
    expect(mocks.getEval).toHaveBeenLastCalledWith('eval_old_live.json')
    await wrapper.get('.eval-history button:last-child').trigger('click')
    await flushPromises()
    expect(mocks.getEvalHistory).toHaveBeenLastCalledWith(20)
    await wrapper.get('[data-testid="eval-trials"] button').trigger('click')
    await flushPromises()

    expect(wrapper.get('.trace-error').text()).toContain('轨迹加载失败')
    await wrapper.get('.trace-error button').trigger('click')
    await flushPromises()
    expect(mocks.getEvalTrace).toHaveBeenCalledTimes(2)
    expect(mocks.getEvalTrace).toHaveBeenCalledWith('eval_old_live.json', 'trace-abc-123')
    expect(mocks.getTraceReview).not.toHaveBeenCalled()
    expect(wrapper.find('.trace-panel').exists()).toBe(true)
    await wrapper.findAll('.trace-tabs button').find(tab => tab.text() === '评测对话')!.trigger('click')
    expect(wrapper.text()).toContain('归档问答')
    wrapper.unmount()
  })

  it('成本按调用时段计价，并展示高峰/空闲 token', async () => {
    mocks.getOverview.mockResolvedValue(overview('1h', {
      tokens: tokenUsage({
        window: '1h',
        window_semantics: 'rolling_window',
        currency: 'CNY',
        cost_semantics: 'exact_by_call',
        cost_source: 'window_samples',
        pricing_basis: 'peak_offpeak',
        peak_tokens: { input: 1000, cached: 200, output: 100 },
        off_peak_tokens: { input: 500, cached: 0, output: 50 },
        totals: {
          input_tokens: 1500,
          output_tokens: 150,
          total_tokens: 1650,
          total_cost: 0.123456,
          pricing_missing_models: [],
        },
      }),
    }))

    const wrapper = mount(MetricsPage)
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('¥ 0.123456')
    expect(text).toContain('按调用时段计价')
    expect(text).toContain('高峰 1,000 词元 · 空闲 500 词元')
    expect(wrapper.get('.stat-card[data-metric="tokens"] .stat-card-subtitle').text()).toBe('1 小时')
    wrapper.unmount()
  })

  it('Token 表超过 5 行时分页，第 2 页显示剩余模型', async () => {
    const models = Array.from({ length: 6 }, (_, index) => ({
      model: `model-${index + 1}`,
      input_tokens: 10,
      output_tokens: 2,
      total_tokens: 12,
      input_per_1k: 0,
      output_per_1k: 0,
      input_cost: 0,
      output_cost: 0,
      total_cost: 0,
      status: 'ok',
    }))
    mocks.getOverview.mockResolvedValue(overview('all', {
      tokens: tokenUsage({ models }),
    }))

    const wrapper = mount(MetricsPage)
    await flushPromises()

    const table = wrapper.find('[data-testid="token-table"]')
    expect(table.findAll('tbody tr')).toHaveLength(5)
    const buttons = table.find('.table-footer').findAll('button')
    await buttons[1].trigger('click')
    expect(table.findAll('tbody tr')).toHaveLength(1)
    expect(table.text()).toContain('model-6')
    wrapper.unmount()
  })

  it('渲染相对变化告警条', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()
    const bar = wrapper.find('[data-testid="alerts-bar"]')
    expect(bar.exists()).toBe(true)
    expect(bar.text()).toContain('工具错误率')
    // all 视图下告警固定看最近 24h
    expect(mocks.getAlerts).toHaveBeenCalledWith('24h')
    wrapper.unmount()
  })

  it('渲染行为评测区块', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('行为评测')
    expect(text).toContain('模拟评测（规则校验）')
    expect(text).toContain('工具调用正确性')
    expect(text).toContain('角色权限边界')
    expect(text).not.toContain('eval_20261021T063029.json')
    expect(text).toContain('待接入')
    expect(text).toContain('无失败')
    expect(mocks.getEval).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('无评测报告时显示空态', async () => {
    mocks.getEval.mockResolvedValueOnce({ available: false, note: '尚未运行评测' })
    const wrapper = mount(MetricsPage)
    await flushPromises()
    expect(wrapper.text()).toContain('尚未运行评测')
    wrapper.unmount()
  })

  it('版本 2 的评测试次直接查看已归档执行及完整度', async () => {
    const traceId = 'c'.repeat(32)
    const timestamp = '2026-11-18T01:10:00Z'
    const detail: ExecutionDetail = {
      trace_id: traceId, record_version: 2, entrypoint: 'chat.web', session_id: 'single-trial',
      origin_trace_id: null, task_run_id: null, index_run_id: null, plan_execution_id: null,
      status: 'succeeded', outcome: 'completed', evidence_state: 'partial', error_code: null,
      started_at: timestamp, heartbeat_at: timestamp, finished_at: timestamp, code_version: 'fixture',
      config_fingerprint: 'fixture-fingerprint', otel_trace_id: null, otel_span_id: null,
      missing: [{ reason: 'payload_expired' }],
    }
    vi.mocked(getExecution).mockResolvedValueOnce(detail)
    vi.mocked(getExecutionSpans).mockResolvedValueOnce({ items: [], next_cursor: null })
    mocks.getEval.mockResolvedValue({
      available: true, mode: 'live', note: null, report_file: 'eval_v2.json', case_count: 1,
      trial_coverage: { planned: 2, executed: 2, not_run: 0 },
      observations: {
        function: { trial_count: 2, passed: 2, failed: 0, execution_errors: 0, not_run: 0,
          trial_pass_rate: 1, task_pass_rate: 1, all_trials_pass_rate: 1 },
        performance: {
          first_visible_ms: { count: 2, p50: 75, p95: null, max: 100 },
          duration_ms: { count: 2, p50: 275, p95: null, max: 300 },
        },
        cost: { priced_trials: 0, no_model_trials: 0, total: null, per_passed: null, currency: null },
      },
      failures: [{ assertion: 'observability', case_id: 'outcome-001', detail: '证据正文采集缺失' }],
      new_failures: [['observability', 'outcome-001']],
      trials: [
        { case_id: 'outcome-001', trial: 1, trace_id: traceId, status: 'passed', archive_status: 'missing',
          execution_evidence: { record_version: 2, root_recorded: true, status: 'incomplete' },
          usage: { llm_calls: 1, cost: null, status: 'unpriced' }, duration_ms: 300, first_visible_ms: 100 },
        { case_id: 'outcome-001', trial: 2, trace_id: 'd'.repeat(32), status: 'passed', archive_status: 'available',
          execution_evidence: { record_version: 2, root_recorded: false, status: 'unavailable' },
          usage: { llm_calls: 1, cost: null, status: 'unpriced' }, duration_ms: 250, first_visible_ms: 50 },
      ],
    })
    const wrapper = mount(MetricsPage)
    await flushPromises()
    const trialTable = wrapper.get('[data-testid="eval-trials"]')
    expect(trialTable.text()).toContain('证据不完整')
    expect(trialTable.text()).toContain('证据查询失败')
    expect(trialTable.findAll('button')).toHaveLength(1)
    expect(trialTable.get('button').text()).toBe('查看执行证据')
    await trialTable.get('button').trigger('click')
    await flushPromises()
    expect(getExecution).toHaveBeenCalledWith(traceId, expect.any(AbortSignal))
    expect(wrapper.get('[aria-label="执行证据"]').text()).toContain('payload_expired')
    expect(mocks.getEvalTrace).not.toHaveBeenCalled()
    expect(mocks.getTraceReview).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('自动刷新只更新统计，保留已打开的执行证据', async () => {
    const traceId = 'e'.repeat(32)
    vi.mocked(getExecution).mockRejectedValueOnce(new Error('暂时无法读取证据'))
    mocks.getConversations.mockResolvedValue({
      window: 'all',
      conversations: [{ trace_id: traceId, started_at: '2026-11-18 09:22:00', duration_ms: 200,
        llm_calls: 1, tool_calls: 1, outcome: 'stop' }],
    })
    mocks.getTraceReview.mockResolvedValue({
      trace: { trace_id: traceId, events: [], event_count: 0, summary: null }, tree: null,
    })
    vi.useFakeTimers()
    const wrapper = mount(MetricsPage)
    try {
      await flushPromises()
      await wrapper.get('[data-testid="conversations-table"] tbody tr').trigger('click')
      await flushPromises()
      expect(wrapper.get('[aria-label="执行证据"]').text()).toContain('暂时无法读取证据')
      const toggle = wrapper.get('.auto-refresh input')
      await toggle.setValue(true)
      await vi.advanceTimersByTimeAsync(30000)
      await flushPromises()
      expect(mocks.getOverview).toHaveBeenCalledTimes(2)
      expect(wrapper.get('[aria-label="执行证据"]').text()).toContain('暂时无法读取证据')
      expect(vi.mocked(getExecution).mock.calls.filter(([id]) => id === traceId)).toHaveLength(1)
      await toggle.setValue(false)
      await vi.advanceTimersByTimeAsync(30000)
      expect(mocks.getOverview).toHaveBeenCalledTimes(2)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('渲染成本归因区块', async () => {
    const wrapper = mount(MetricsPage)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('成本归因')
    const toolCell = wrapper.get('[data-testid="attr-tool-table"] tbody td')
    expect(toolCell.text()).toContain('实时行情')
    expect(toolCell.text()).toContain('涨跌幅、成交量和盘口')
    expect(toolCell.get('code').text()).toBe('get_market_quote')
    expect(text).toContain('未归因')
    expect(text).toContain('第 1 轮')
    expect(mocks.getAttribution).toHaveBeenCalledWith('all')
    wrapper.unmount()
  })

  it('成本归因三张表都走分页，数据再多也不无限增高', async () => {
    mocks.getAttribution.mockResolvedValue({
      window: 'all',
      by_trace: Array.from({ length: 26 }, (_, i) => ({
        trace_id: `trace-${String(i).padStart(4, '0')}-abcdef`,
        cost: 0.01, llm_calls: 1, tokens: 100, tool_calls: 1,
      })),
      by_tool: Array.from({ length: 23 }, (_, i) => ({
        tool_name: `tool_${i}`, downstream_calls: 1,
        downstream_cost: 0.01, attributed: true,
      })),
      by_round: Array.from({ length: 21 }, (_, i) => ({
        round: i + 1, input_tokens: 1000, output_tokens: 100, cost: 0.01, calls: 1,
      })),
      total_cost: 0.5,
      unattributed_cost: 0.1,
    })
    const wrapper = mount(MetricsPage)
    await flushPromises()

    for (const id of ['attr-tool-table', 'attr-trace-table', 'attr-round-table']) {
      expect(wrapper.find(`[data-testid="${id}"]`).exists()).toBe(true)
    }
    // 每张表都只渲染首页行数，剩余靠分页翻页
    const toolRows = wrapper.find('[data-testid="attr-tool-table"]').findAll('tbody tr')
    expect(toolRows.length).toBeLessThan(23)
    expect(wrapper.find('[data-testid="attr-tool-table"]').text()).toContain('共 23 条')

    const roundRows = wrapper.find('[data-testid="attr-round-table"]').findAll('tbody tr')
    expect(roundRows.length).toBeLessThan(21)
    expect(wrapper.find('[data-testid="attr-round-table"]').text()).toContain('共 21 条')
    wrapper.unmount()
  })

  it('成本归因分页可翻到第 2 页', async () => {
    mocks.getAttribution.mockResolvedValue({
      window: 'all',
      by_trace: [],
      by_tool: Array.from({ length: 12 }, (_, i) => ({
        tool_name: `tool_${i}`, downstream_calls: 1,
        downstream_cost: 0.01, attributed: true,
      })),
      by_round: [],
      total_cost: 0.2,
      unattributed_cost: 0,
    })
    const wrapper = mount(MetricsPage)
    await flushPromises()

    const table = wrapper.find('[data-testid="attr-tool-table"]')
    expect(table.text()).toContain('tool_0')
    expect(table.text()).not.toContain('tool_10')

    const next = table.findAll('button').find((b) => b.text() === '下一页')
    expect(next).toBeTruthy()
    await next!.trigger('click')

    expect(wrapper.find('[data-testid="attr-tool-table"]').text()).toContain('tool_10')
    wrapper.unmount()
  })
})
