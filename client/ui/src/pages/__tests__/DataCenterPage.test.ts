import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { getKlineCalendar, getKlineImports, getKlineMinuteCoverage } from '@/api/dataCenter'
import { getTaskHistory, listTasks, stopTask, triggerTask } from '@/api/tasks'
import { listExecutions } from '@/api/observability'
import type { KlineCalendar, KlineFileCheck, KlineImportEntry, TaskItem } from '@/types'
import DataCenterPage from '@/components/data-center/KlineCoveragePanel.vue'
import mermaid from 'mermaid'

vi.mock('@/api/dataCenter', () => ({ getKlineCalendar: vi.fn(), getKlineImports: vi.fn(), getKlineMinuteCoverage: vi.fn() }))
vi.mock('@/api/tasks', () => ({ getTaskHistory: vi.fn(), listTasks: vi.fn(), stopTask: vi.fn(), triggerTask: vi.fn() }))
vi.mock('@/api/observability', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/observability')>(),
  listExecutions: vi.fn(),
}))
vi.mock('mermaid', () => ({ default: { initialize: vi.fn(), render: vi.fn() } }))

const calendar: KlineCalendar = {
  month: '2026-11', today: '2026-11-14', latest_trade_date: '2026-11-13',
  checked_at: '2026-11-14T18:00:00+08:00',
  scheduled_at: '17:00', coverage_threshold: 0.95,
  days: [
    { date: '2026-11-12', status: 'missing', valid_count: 0, baseline_count: 7300, coverage_ratio: 0, reason: null, can_import: true },
    { date: '2026-11-13', status: 'ready', valid_count: 7281, baseline_count: 7287, coverage_ratio: 0.99918, reason: null, can_import: true },
    { date: '2026-11-14', status: 'closed', valid_count: null, baseline_count: null, coverage_ratio: null, reason: null, can_import: false },
  ],
}

const skip: KlineImportEntry = {
  id: 9, status: 'skipped', trigger: 'scheduled', matched_by: 'target',
  started_at: '2026-11-12 17:00:00', finished_at: '2026-11-12 17:00:00',
  min_date: null, max_date: null, rows_inserted: null, failed_codes: null,
  reason: '通达信未运行，未启动导入',
}
const minuteTask: TaskItem = {
  key: 'tdx_minute', name: '通达信盘后分钟', desc: '', schedule: '日线验收后', source: '通达信',
  running: false, last_started_at: null, last_run_at: null, last_result: null, last_error: null,
  cancel_requested: false, cancelled: false, log: [],
}
const fileCheckTask: TaskItem = { ...minuteTask, key: 'tdx_file_check', name: '通达信日线检测', target_date: '2026-11-12' }
const fileCheckResult: KlineFileCheck = {
  date: '2026-11-12', status: 'ready', valid_count: 5573, reference_count: 5572,
  latest_date: '2026-11-13', checked_at: '2026-11-14T18:00:00+08:00',
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [] } })
  vi.mocked(getKlineCalendar).mockResolvedValue({ code: 200, data: calendar })
  vi.mocked(getKlineMinuteCoverage).mockResolvedValue({ code: 200, data: { codes: [], days: [] } })
  vi.mocked(getKlineImports).mockImplementation(async (date) => ({
    code: 200, data: { date, imports: date === '2026-11-12' ? [skip] : [] },
  }))
})

afterEach(() => vi.restoreAllMocks())

describe('数据中心日 K 月历', () => {
  it('检测记录通过原任务 ID 打开证据详情', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [fileCheckTask] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 17, task_key: 'tdx_file_check', task_name: '文件检测', status: 'completed',
      started_at: '2026-11-14 18:00:00', finished_at: '2026-11-14 18:00:22', error: null,
      result: { ...fileCheckResult, target_date: '2026-11-12' },
    }] } })
    vi.mocked(listExecutions).mockResolvedValue({ items: [], next_cursor: null })
    const wrapper = mount(DataCenterPage, { attachTo: document.body })
    await flushPromises()
    await wrapper.findAll('.activity-switch button').find(button => button.text() === '检测记录')!.trigger('click')
    await flushPromises()
    expect(getTaskHistory).toHaveBeenCalledWith('tdx_file_check', 30)
    await wrapper.get('button.trace-detail').trigger('click')
    await flushPromises()
    expect(wrapper.get('dialog').text()).toContain('任务执行详情')
    expect(listExecutions).toHaveBeenCalledWith({ task_run_id: 17, limit: 1 }, expect.any(AbortSignal))
    wrapper.unmount()
  })

  it('当天查看和任务历史查看分别按实际导入运行 ID 读取', async () => {
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 49, task_key: 'tdx_import', task_name: '通达信导入', status: 'success',
      started_at: '2026-11-13 17:00:00', finished_at: '2026-11-13 17:01:22', error: null,
      result: { rows_inserted: 7281 },
    }] } })
    vi.mocked(listExecutions).mockResolvedValue({ items: [], next_cursor: null })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('button[data-date="2026-11-12"]').trigger('click', { detail: 1 })
    await flushPromises()
    const day = wrapper.get('[aria-label="通达信导入记录"]')
    await day.get('button.trace-detail').trigger('click')
    await flushPromises()
    expect(listExecutions).toHaveBeenLastCalledWith({ task_run_id: 9, limit: 1 }, expect.any(AbortSignal))
    expect(wrapper.get('dialog').text()).toContain('任务 #9')
    await wrapper.get('dialog button[aria-label="关闭"]').trigger('click')
    expect(wrapper.find('dialog').exists()).toBe(false)

    await wrapper.findAll('.activity-switch button').find((button) => button.text() === '执行记录')!.trigger('click')
    await flushPromises()
    const history = wrapper.get('[aria-label="通达信执行记录"]')
    expect(history.text()).toContain('批次写入 7,281 条')
    await history.get('button.trace-detail').trigger('click')
    await flushPromises()
    expect(listExecutions).toHaveBeenLastCalledWith({ task_run_id: 49, limit: 1 }, expect.any(AbortSignal))
    expect(wrapper.get('dialog').text()).toContain('任务 #49')
    wrapper.unmount()
  })

  it('日历已有选中日但导入记录读取失败时，重试当前日期', async () => {
    vi.mocked(getKlineImports)
      .mockRejectedValueOnce(new Error('暂时不可用'))
      .mockResolvedValueOnce({ code: 200, data: { date: '2026-11-13', imports: [] } })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    expect(wrapper.get('.imports-error [role="alert"]').text()).toContain('无法读取')
    await wrapper.get('.imports-error button').trigger('click')
    await flushPromises()
    expect(vi.mocked(getKlineImports).mock.calls).toEqual([['2026-11-13'], ['2026-11-13']])
    expect(wrapper.text()).toContain('暂无可关联的导入记录')
    wrapper.unmount()
  })

  it('停止运行中的分钟补齐只停止分钟任务，保留原运行历史 ID', async () => {
    const running = { ...minuteTask, running: true, target_date: '2026-11-12' }
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [running] } })
      .mockResolvedValue({ code: 200, data: { tasks: [{ ...running, cancel_requested: true }] } })
    vi.mocked(stopTask).mockResolvedValue({ code: 200, data: { stopped: true, key: 'tdx_minute' } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 82, task_key: 'tdx_minute', task_name: '分钟补齐', status: 'running',
      started_at: '2026-11-13 17:00:00', finished_at: null, error: null,
      result: { target_date: '2026-11-12' },
    }] } })
    vi.mocked(listExecutions).mockResolvedValue({ items: [], next_cursor: null })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('[data-action="view-minute"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('.minute-actions button').find((button) => button.text() === '停止分钟任务')!.trigger('click')
    await flushPromises()
    expect(stopTask).toHaveBeenCalledTimes(1)
    expect(stopTask).toHaveBeenCalledWith('tdx_minute')
    expect(wrapper.text()).toContain('已请求停止，等待当前步骤结束。')
    await wrapper.get('button.trace-detail').trigger('click')
    await flushPromises()
    expect(listExecutions).toHaveBeenLastCalledWith({ task_run_id: 82, limit: 1 }, expect.any(AbortSignal))
    wrapper.unmount()
  })

  it('分别标记今天和最近交易日，选择缺数日期可看到独立的跳过结果', async () => {
    const wrapper = mount(DataCenterPage)
    await flushPromises()

    expect(wrapper.text()).toContain('7,281')
    expect(wrapper.get('button[data-date="2026-11-13"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('button[data-date="2026-11-13"]').attributes('aria-label')).toContain('最近交易日')
    expect(wrapper.get('button[data-date="2026-11-14"]').text()).toContain('今天')
    expect(wrapper.text()).toContain('99.92%')
    expect(wrapper.text()).toContain('休市')
    await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
    await flushPromises()

    expect(getKlineImports).toHaveBeenLastCalledWith('2026-11-12')
    expect(wrapper.text()).toContain('无有效数据')
    expect(wrapper.text()).toContain('已跳过')
    expect(wrapper.text()).toContain('通达信未运行，未启动导入')
    expect(wrapper.text()).toContain('0.00%')
    wrapper.unmount()
  })

  it('可切到上个月，接口返回空列表时显示明确的空状态', async () => {
    vi.mocked(getKlineCalendar).mockResolvedValueOnce({ code: 200, data: calendar }).mockResolvedValueOnce({
      code: 200, data: { ...calendar, month: '2026-10', days: [] },
    })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('button[aria-label="上个月"]').trigger('click')
    await flushPromises()

    expect(getKlineCalendar).toHaveBeenLastCalledWith('2026-10')
    expect(wrapper.text()).toContain('2026 年 10 月')
    expect(wrapper.text()).toContain('该月暂无覆盖信息')
    wrapper.unmount()
  })

  it('最近交易日在上月时可以直接跳转并选中该日', async () => {
    const latest = { ...calendar.days[1], date: '2026-10-30' }
    const monthStart = { ...calendar, today: '2026-11-01', latest_trade_date: latest.date, days: [] }
    vi.mocked(getKlineCalendar)
      .mockResolvedValueOnce({ code: 200, data: monthStart })
      .mockResolvedValueOnce({ code: 200, data: { ...monthStart, month: '2026-10', days: [latest] } })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('button[aria-label="定位最近交易日"]').trigger('click')
    await flushPromises()

    expect(getKlineCalendar).toHaveBeenLastCalledWith('2026-10')
    expect(wrapper.get('button[data-date="2026-10-30"]').attributes('aria-pressed')).toBe('true')
    wrapper.unmount()
  })

  it('通达信页查看任务日志和历史，并能停止运行中的导入', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{
      key: 'tdx_import', name: '通达信文件导入', desc: '', schedule: '交易日 17:00', source: '通达信',
      running: true, last_started_at: null, last_run_at: null,
      last_result: null, last_error: null, cancel_requested: false, cancelled: false,
      log: [{ ts: '17:00:01', msg: '正在读取日线文件' }],
    }] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 17, task_key: 'tdx_import', task_name: '通达信文件导入', status: 'skipped',
      started_at: '2026-11-12 17:00:00', finished_at: '2026-11-12 17:00:00',
      result: { reason: '通达信未运行' }, error: null,
    }] } })
    vi.mocked(stopTask).mockResolvedValue({ code: 200, data: { stopped: true, key: 'tdx_import' } })

    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.findAll('.activity-switch button')[2].trigger('click')
    expect(wrapper.get('[aria-label="任务执行日志"]').text()).toContain('正在读取日线文件')
    await wrapper.findAll('.activity-switch button')[1].trigger('click')
    await flushPromises()
    expect(wrapper.get('[aria-label="通达信执行记录"]').text()).toContain('通达信未运行')
    await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[aria-label="通达信导入记录"]').text()).toContain('已跳过')
    await wrapper.findAll('.dataset-actions button').find(button => button.text() === '停止导入')!.trigger('click')
    await flushPromises()
    expect(stopTask).toHaveBeenCalledWith('tdx_import')
    wrapper.unmount()
  })

  it('盘后分钟显示目标交易日、两种周期和实际等待原因', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [minuteTask] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 21, task_key: 'tdx_minute', task_name: '通达信盘后分钟', status: 'postponed',
      started_at: '2026-11-13 17:02:00', finished_at: '2026-11-13 17:32:00',
      error: '仍有一只分钟文件未就绪',
      result: { target_date: '2026-11-13', rows_1m: 480, rows_5m: 96, pending: { '600519.SH': '5m 文件未生成' } },
    }] } })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.findAll('.activity-switch button').find(button => button.text() === '盘后分钟')!.trigger('click')
    await flushPromises()
    expect(getTaskHistory).toHaveBeenLastCalledWith('tdx_minute', 30)
    expect(wrapper.text()).toContain('1 分钟 480 条 · 5 分钟 96 条')
    expect(wrapper.text()).toContain('600519.SH 5m 文件未生成')
    expect(triggerTask).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('补齐月历当前选中的日期，并刷新已结束任务的记录', async () => {
    vi.mocked(getKlineCalendar).mockResolvedValue({
      code: 200, data: { ...calendar, days: [{ ...calendar.days[1], date: '2026-11-12' }, ...calendar.days.slice(1)] },
    })
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [minuteTask] } })
    vi.mocked(getTaskHistory).mockResolvedValueOnce({ code: 200, data: { history: [] } }).mockResolvedValue({
      code: 200, data: { history: [{
        id: 25, task_key: 'tdx_minute', task_name: '通达信盘后分钟', status: 'completed',
        started_at: '2026-11-14 18:00:00', finished_at: '2026-11-14 18:00:00', error: null,
        result: { trigger: 'minute_backfill', target_date: '2026-11-12', rows_1m: 0, rows_5m: 0,
          already_complete: ['000063.SZ'] },
      }] },
    })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'tdx_minute' } })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('[data-action="view-minute"]').trigger('click')
    await flushPromises()
    await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
    await wrapper.get('[data-action="backfill-minute"]').trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledExactlyOnceWith('tdx_minute', { start_date: '2026-11-12' })
    expect(getTaskHistory).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('手动补齐')
    expect(wrapper.text()).toContain('库内已齐全')
    wrapper.unmount()
  })

  it('按真实缺口显示五个交易日，补齐指定日后刷新覆盖', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [minuteTask] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [] } })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'tdx_minute' } })
    const codes = ['000063.SZ']
    const days = ['2026-12-04', '2026-12-03', '2026-12-02', '2026-12-01', '2026-11-30'].map(date => ({
      date, missing_1m: 0, missing_5m: 0, conflict_codes: [], can_backfill: false, blocked_reason: null,
    }))
    vi.mocked(getKlineMinuteCoverage).mockResolvedValueOnce({ code: 200, data: { codes, days: [
      ...days.slice(0, 4), { ...days[4], missing_1m: 240, missing_5m: 48, can_backfill: true },
    ] } }).mockResolvedValue({ code: 200, data: { codes, days } })

    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('[data-action="view-minute"]').trigger('click')
    await flushPromises()

    const cover = wrapper.get('table.minute-coverage-table')
    const gap = cover.get('tr[data-minute-date="2026-11-30"]')
    expect(wrapper.get('[aria-label="所选日期明细"]').attributes('tabindex')).toBe('0')
    expect(cover.get('caption').text()).toBe('最近 5 个交易日分钟覆盖')
    expect(cover.findAll('tbody tr')).toHaveLength(5)
    expect(gap.text()).toContain('1 分钟缺 240 根')
    expect(gap.text()).toContain('5 分钟缺 48 根')
    await gap.get('button').trigger('click')
    await flushPromises()

    expect(triggerTask).toHaveBeenCalledExactlyOnceWith('tdx_minute', { start_date: '2026-11-30' })
    expect(getKlineMinuteCoverage).toHaveBeenCalledTimes(2)
    expect(gap.text()).toContain('已齐全')
    expect(gap.find('button').exists()).toBe(false)
    wrapper.unmount()
  })

  it('分钟覆盖读取失败时仍可查看执行记录', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [minuteTask] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [] } })
    vi.mocked(getKlineMinuteCoverage).mockRejectedValue({
      isAxiosError: true, response: { data: { msg: '交易日历尚未核验' } },
    })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('[data-action="view-minute"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('交易日历尚未核验')
    expect(wrapper.text()).toContain('暂无执行记录')
    expect(wrapper.find('table.minute-coverage-table').exists()).toBe(false)
    wrapper.unmount()
  })

  it('休市或日线未达标时禁用分钟补齐，仍可查看流程', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [minuteTask] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [] } })
    vi.mocked(mermaid.render).mockResolvedValue({
      diagramType: 'flowchart-v2',
      svg: '<svg xmlns="http://www.w3.org/2000/svg"><text>执行步骤</text></svg>',
    })
    const wrapper = mount(DataCenterPage, { attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-action="view-minute"]').trigger('click')
    for (const date of ['2026-11-12', '2026-11-14']) {
      await wrapper.get(`button[data-date="${date}"]`).trigger('click')
      expect(wrapper.get('[data-action="backfill-minute"]').attributes('disabled')).toBeDefined()
    }
    await wrapper.get('[data-action="minute-flow"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('dialog').element.open).toBe(true)
    expect(wrapper.findAll('dialog svg').map(graph => graph.text())).toEqual(['执行步骤', '执行步骤'])
    expect(mermaid.render).toHaveBeenCalledWith(expect.any(String), expect.stringContaining('扫码'))
    expect(triggerTask).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('显示服务端拒绝原因并恢复分钟补齐按钮', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [minuteTask] } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [] } })
    vi.mocked(triggerTask).mockRejectedValue({
      isAxiosError: true, response: { data: { msg: '该交易日的日线覆盖未达标' } },
    })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('[data-action="view-minute"]').trigger('click')
    await wrapper.get('[data-action="backfill-minute"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('该交易日的日线覆盖未达标')
    expect(wrapper.get('[data-action="backfill-minute"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('顶部按当前月历补齐日线缺口并在页头显示日期、进度和结果', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const task = {
      key: 'tdx_import', name: '通达信文件导入', desc: '', schedule: '', source: '',
      running: false, last_started_at: null, last_run_at: null, last_result: null,
      last_error: null, cancel_requested: false, cancelled: false, log: [],
    }
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [task] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{
        ...task, running: true, gap_month: '2026-11', target_date: '2026-11-12',
        phase: 'importing_mysql', file_progress: { processed: 140, total: 600 },
      }] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{
        ...task, last_result: { gap_month: '2026-11', completed_days: 2, gap_days: 2, rows_inserted: 123 },
      }] } })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { key: task.key, triggered: true } })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('[data-action="import-daily"]').trigger('click')
    await flushPromises()

    expect(triggerTask).toHaveBeenCalledOnce()
    expect(triggerTask).toHaveBeenCalledWith('tdx_import', { mode: 'daily', gap_month: '2026-11' })
    expect(wrapper.get('[data-action="import-daily"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('header').text()).toContain('2026-11-12')
    expect(wrapper.get('header progress').attributes('value')).toBe('140')
    expect(wrapper.get('header progress').attributes('max')).toBe('600')
    await vi.advanceTimersByTimeAsync(2500)
    await flushPromises()
    expect(wrapper.find('progress').exists()).toBe(false)
    expect(wrapper.get('header').text()).toContain('已补齐 2 天')
    expect(wrapper.text()).toContain('本次写入 123 条')
    expect(getKlineCalendar).toHaveBeenLastCalledWith('2026-11')
    wrapper.unmount()
    vi.useRealTimers()
  })

  it('写入进度在页头和所选日明细之间保留，重新进入后恢复，覆盖复核不沿用写入百分比', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let task: TaskItem = {
      ...minuteTask, key: 'tdx_import', running: true, target_date: '2026-11-12', phase: 'saving_mysql',
      file_progress: null, write_progress: { processed: 500, total: 2000 },
    }
    vi.mocked(listTasks).mockImplementation(async () => ({ code: 200, data: { tasks: [task] } }))
    let wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      expect(wrapper.get('header').text()).toContain('2026-11-12 正在写入日线及校验记录…')
      expect(wrapper.get('header').text()).toContain('本阶段已写入 500 / 2,000 条 · 25%')
      await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
      await flushPromises()
      expect(wrapper.find('header progress').exists()).toBe(false)
      expect(wrapper.get('progress').attributes('value')).toBe('500')

      task = { ...task, write_progress: { processed: 1000, total: 2000 } }
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(wrapper.text()).toContain('本阶段已写入 1,000 / 2,000 条 · 50%')
      wrapper.unmount()
      wrapper = mount(DataCenterPage)
      await flushPromises()
      expect(wrapper.get('header progress').attributes('value')).toBe('1000')

      task = { ...task, phase: 'verifying_mysql', write_progress: null }
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(wrapper.get('header').text()).toContain('正在核对 MySQL 日线覆盖…')
      expect(wrapper.get('progress').attributes('value')).toBeUndefined()
      expect(wrapper.text()).not.toContain('本阶段已写入')
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('启动失败显示原因并恢复导入按钮', async () => {
    vi.mocked(triggerTask).mockResolvedValue({
      code: 200, msg: '无法启动通达信导入', data: { key: 'tdx_import', triggered: false },
    })
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    const action = wrapper.get('[data-action="import-daily"]')
    await action.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('无法启动通达信导入')
    expect(action.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('仅提交选中的已收盘交易日，任务结束后刷新这一天的记录和覆盖', async () => {
    const task = { ...minuteTask, key: 'tdx_import' }
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [task] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{ ...task, last_result: { rows_inserted: 7280 } }] } })
    vi.mocked(getKlineCalendar).mockResolvedValueOnce({ code: 200, data: calendar }).mockResolvedValueOnce({
      code: 200,
      data: { ...calendar, days: [
        { ...calendar.days[0], status: 'ready', valid_count: 7280, coverage_ratio: 7280 / 7300 },
        ...calendar.days.slice(1),
      ] },
    })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { key: task.key, triggered: true } })
    const wrapper = mount(DataCenterPage)
    await flushPromises()

    await wrapper.get('button[data-date="2026-11-14"]').trigger('click')
    expect(wrapper.get('[data-action="import-selected-day"]').attributes('disabled')).toBeDefined()
    await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
    const button = wrapper.get('[data-action="import-selected-day"]')
    expect(button.attributes('aria-label')).toContain('2026-11-12')
    await button.trigger('click')
    await flushPromises()

    expect(triggerTask).toHaveBeenCalledExactlyOnceWith('tdx_import', { target_date: '2026-11-12' })
    expect(getKlineImports).toHaveBeenLastCalledWith('2026-11-12')
    expect(wrapper.get('button[data-date="2026-11-12"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.text()).toContain('本次写入 7,280 条')
    expect(wrapper.text()).toContain('99.73%')
    wrapper.unmount()
  })

  it('后台检测切换日期后继续显示原日期进度，完成结果不混入新日期明细', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: fileCheckTask.key } })
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{ ...fileCheckTask, running: true }] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{
        ...fileCheckTask, running: true, file_progress: { processed: 200, total: 5600 },
      }] } })
      .mockResolvedValue({ code: 200, data: { tasks: [{ ...fileCheckTask, last_result: fileCheckResult }] } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      await wrapper.get('button[data-date="2026-11-14"]').trigger('click')
      expect(wrapper.get('[data-action="check-daily-files"]').attributes('disabled')).toBeDefined()
      await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
      await wrapper.get('[data-action="check-daily-files"]').trigger('click')
      await flushPromises()
      expect(triggerTask).toHaveBeenCalledExactlyOnceWith('tdx_file_check', { target_date: '2026-11-12' })
      expect(wrapper.get('header progress').attributes('value')).toBeUndefined()
      await wrapper.get('button[data-date="2026-11-13"]').trigger('click')
      await vi.advanceTimersByTimeAsync(2500)
      expect(wrapper.get('header').text()).toContain('2026-11-12')
      expect(wrapper.get('header progress').attributes('value')).toBe('200')
      expect(wrapper.get('header progress').attributes('max')).toBe('5600')
      expect(wrapper.get('[data-action="check-daily-files"]').attributes('disabled')).toBeDefined()
      expect(stopTask).not.toHaveBeenCalled()

      await vi.advanceTimersByTimeAsync(2500)
      expect(wrapper.find('progress').exists()).toBe(false)
      expect(wrapper.get('header').text()).toContain('2026-11-12 检测完成')
      expect(wrapper.get('header').text()).toContain('5,573 只有效 A 股')
      expect(wrapper.get('.day-details').text()).not.toContain('5,573 只有效 A 股')
      await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
      expect(wrapper.get('.day-details').text()).toContain('通达信文件已就绪')
      expect(wrapper.get('.day-details').text()).toContain('5,573 只有效 A 股')
      expect(getKlineCalendar).toHaveBeenCalledOnce()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('重新进入页面恢复后台检测，离开页面只停止轮询', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{
      ...fileCheckTask, running: true, file_progress: { processed: 4600, total: 13160 },
    }] } })
    const first = mount(DataCenterPage)
    await flushPromises()
    expect(first.get('header').text()).toContain('2026-11-12')
    expect(first.get('header progress').attributes('value')).toBe('4600')
    first.unmount()
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      expect(wrapper.get('header progress').attributes('value')).toBe('4600')
      expect(wrapper.get('header').text()).toContain('13,160')
      expect(stopTask).not.toHaveBeenCalled()
      expect(triggerTask).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })

  it('启动下一轮检测时不把上次处理数和结果显示在新日期下', async () => {
    let accept: (() => void) | undefined
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{
        ...fileCheckTask, file_progress: { processed: 5600, total: 5600 }, last_result: fileCheckResult,
      }] } })
      .mockResolvedValue({ code: 200, data: { tasks: [{ ...fileCheckTask, target_date: '2026-11-13', running: true }] } })
    vi.mocked(triggerTask).mockImplementation(() => new Promise(resolve => {
      accept = () => resolve({ code: 200, data: { triggered: true, key: fileCheckTask.key } })
    }))
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      await wrapper.get('[data-action="check-daily-files"]').trigger('click')
      expect(wrapper.get('header').text()).toContain('2026-11-13 正在启动日线检测')
      expect(wrapper.get('header progress').attributes('value')).toBeUndefined()
      expect(wrapper.get('header').text()).not.toContain('5,600')
      expect(wrapper.get('header').text()).not.toContain('5,573 只有效 A 股')
      accept?.()
      await flushPromises()
      expect(wrapper.get('header').text()).toContain('2026-11-13 正在检测本机日线')
    } finally {
      wrapper.unmount()
    }
  })

  it.each(['writing', 'missing', 'partial'] as const)('明确展示文件检测的 %s 结果', async (status) => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{
      ...fileCheckTask, last_result: { ...fileCheckResult, status, valid_count: 0 },
    }] } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      expect(wrapper.get('header').text()).toContain('2026-11-12 检测完成')
      if (status === 'writing') {
        expect(wrapper.get('header').text()).toContain('仍在写盘')
        expect(wrapper.get('header').text()).not.toContain('只有效 A 股')
      } else {
        expect(wrapper.get('header').text()).toContain('0 只有效 A 股')
      }
    } finally {
      wrapper.unmount()
    }
  })

  it('停止检测先显示等待状态，再保留检测日期和已处理数', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const progress = { processed: 4600, total: 13160 }
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{ ...fileCheckTask, running: true, file_progress: progress }] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{
        ...fileCheckTask, running: true, cancel_requested: true, file_progress: progress,
      }] } })
      .mockResolvedValue({ code: 200, data: { tasks: [{ ...fileCheckTask, cancelled: true, file_progress: progress }] } })
    vi.mocked(stopTask).mockResolvedValue({ code: 200, data: { stopped: true, key: fileCheckTask.key } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      await wrapper.get('[data-action="stop-file-check"]').trigger('click')
      await flushPromises()
      expect(stopTask).toHaveBeenCalledExactlyOnceWith('tdx_file_check')
      expect(wrapper.get('header').text()).toContain('已请求停止检测')
      expect(wrapper.get('[data-action="stop-file-check"]').attributes('disabled')).toBeDefined()
      await vi.advanceTimersByTimeAsync(2500)
      expect(wrapper.get('header').text()).toContain('2026-11-12 检测已停止')
      expect(wrapper.get('header').text()).toContain('已处理 4,600 / 13,160 个文件')
      expect(wrapper.find('progress').exists()).toBe(false)
      expect(wrapper.get('[data-action="check-daily-files"]').attributes('disabled')).toBeUndefined()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('停止请求失败时保留后台进度并恢复停止按钮', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{ ...fileCheckTask, running: true }] } })
    vi.mocked(stopTask).mockRejectedValue(new Error('停止请求未送达'))
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      await wrapper.get('[data-action="stop-file-check"]').trigger('click')
      await flushPromises()
      expect(wrapper.get('header [role="alert"]').text()).toContain('停止请求未送达')
      expect(wrapper.find('header progress').exists()).toBe(true)
      expect(wrapper.get('[data-action="stop-file-check"]').attributes('disabled')).toBeUndefined()
    } finally {
      wrapper.unmount()
    }
  })

  it('检测启动失败明确显示原因并允许重新检测', async () => {
    vi.mocked(triggerTask).mockRejectedValue({ isAxiosError: true, response: { data: { msg: '通达信导入未启用' } } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      await wrapper.get('[data-action="check-daily-files"]').trigger('click')
      await flushPromises()
      expect(wrapper.get('header [role="alert"]').text()).toContain('通达信导入未启用')
      expect(wrapper.get('[data-action="check-daily-files"]').attributes('disabled')).toBeUndefined()
      expect(wrapper.find('progress').exists()).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('检测已启动但进度查询暂时失败时明确提示，查询恢复后清除提示', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [] } })
      .mockRejectedValueOnce(new Error('连接中断'))
      .mockResolvedValue({ code: 200, data: { tasks: [{ ...fileCheckTask, target_date: '2026-11-13', running: true }] } })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: fileCheckTask.key } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      await wrapper.get('[data-action="check-daily-files"]').trigger('click')
      await flushPromises()
      expect(wrapper.get('header').text()).toContain('2026-11-13 检测已提交')
      await vi.advanceTimersByTimeAsync(2500)
      expect(wrapper.get('header').text()).toContain('2026-11-13 正在检测本机日线')
      expect(wrapper.find('header [role="alert"]').exists()).toBe(false)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('已失败的后台检测显示原日期和原因，不展示上次成功结果', async () => {
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{
      ...fileCheckTask, last_error: '通达信目录无法读取', last_result: fileCheckResult,
    }] } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      expect(wrapper.get('header [role="alert"]').text()).toContain('2026-11-12 检测失败：通达信目录无法读取')
      expect(wrapper.text()).not.toContain('5,573 只有效 A 股')
    } finally {
      wrapper.unmount()
    }
  })

  it('各通达信按钮都有说明，覆盖按月补齐、文件检测和选日导入', async () => {
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      const descriptions = [
        ['import-daily', /当前月历.*MySQL.*缺口.*自动下载.*入库/],
        ['check-daily-files', /所选.*文件.*不下载.*不入库/],
        ['import-selected-day', /所选.*本机.*不足.*下载.*入库/],
      ] as const
      const ids = []
      for (const [action, text] of descriptions) {
        const id = wrapper.get(`button[data-action="${action}"]`).attributes('aria-describedby')
        expect(id).toBeTruthy()
        expect(wrapper.get(`[role="tooltip"][id="${id}"]`).text()).toMatch(text)
        ids.push(id)
      }
      expect(new Set(ids).size).toBe(descriptions.length)
      expect(triggerTask).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })

  it('用实时阶段区分下载中、下载后的文件核验和 MySQL 写入', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const task: TaskItem = { ...minuteTask, key: 'tdx_import', running: true, target_date: '2026-11-12' }
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{ ...task, phase: 'downloading' }] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{
        ...task, phase: 'verifying_files', file_progress: { processed: 200, total: 600 },
      }] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{ ...task, phase: 'importing_mysql' }] } })
    const wrapper = mount(DataCenterPage)
    try {
      await flushPromises()
      expect(wrapper.get('header').text()).toContain('2026-11-12 正在下载通达信日线')
      await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
      expect(wrapper.find('header progress').exists()).toBe(false)
      expect(wrapper.get('.day-details progress').attributes('value')).toBeUndefined()
      await vi.advanceTimersByTimeAsync(2500)
      expect(wrapper.text()).toContain('通达信下载完成，正在核验文件')
      expect(wrapper.get('.day-details progress').attributes('value')).toBe('200')
      await vi.advanceTimersByTimeAsync(2500)
      expect(wrapper.text()).toContain('正在处理日线并分批写入 MySQL')
      expect(wrapper.get('.day-details progress').attributes('value')).toBeUndefined()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('日期快速切换时丢弃旧响应，保留当前选中日的导入结果', async () => {
    let resolveOld: (() => void) | undefined
    vi.mocked(getKlineImports).mockImplementationOnce((date) => new Promise(resolve => {
      resolveOld = () => resolve({ code: 200, data: { date, imports: [{
        ...skip, reason: '先前选择的导入结果',
      }] } })
    }))
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    await wrapper.get('button[data-date="2026-11-12"]').trigger('click')
    await flushPromises()
    resolveOld?.()
    await flushPromises()

    expect(wrapper.text()).toContain('通达信未运行')
    expect(wrapper.text()).not.toContain('先前选择的导入结果')
    wrapper.unmount()
  })

  it('读取失败时显示错误和重试入口，成功后恢复日历', async () => {
    vi.mocked(getKlineCalendar).mockRejectedValueOnce(new Error('数据库不可用'))
    const wrapper = mount(DataCenterPage)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('无法读取日 K 覆盖')

    await wrapper.get('button[aria-label="刷新覆盖"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('7,281')
    wrapper.unmount()
  })
})
