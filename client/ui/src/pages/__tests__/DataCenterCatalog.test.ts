import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createPinia } from 'pinia'
import { getCollectionStatus, getTaskHistory, getTaskInventory, getTaskState, listTasks, stopTask, triggerTask } from '@/api/tasks'
import { runReview } from '@/api/reviews'
import { getCatalystEvents } from '@/api/market'
import { getNewsCalendar, getReportCalendar, type ReportCalendarDay } from '@/api/dataCenter'
import { getSectorRotationDates } from '@/api/sectorRotation'
import type { DataInventoryTask, TaskHistoryItem, TaskItem } from '@/types'
import DataCenterPage from '../DataCenterPage.vue'

vi.mock('@/api/tasks', () => ({
  getCollectionStatus: vi.fn(), getTaskInventory: vi.fn(), getTaskHistory: vi.fn(), listTasks: vi.fn(),
  triggerTask: vi.fn(), stopTask: vi.fn(), getTaskState: vi.fn(),
}))
vi.mock('@/api/market', () => ({ getCatalystEvents: vi.fn() }))
vi.mock('@/api/dataCenter', () => ({ getNewsCalendar: vi.fn(), getReportCalendar: vi.fn() }))
vi.mock('@/api/reviews', () => ({ runReview: vi.fn() }))
vi.mock('@/api/sectorRotation', () => ({ getSectorRotationDates: vi.fn() }))

const row: DataInventoryTask = {
  task_key: 'calendar', task_name: '财经日历采集', table: 'trade_calendar_event',
  date_field: 'event_date', entity_field: null, fresh_mode: 'run',
  row_count: 2790, row_count_estimated: true, entity_count: null, latest_date_rows: null,
  latest_date_stocks: null, data_min_date: '2026-10-08', data_max_date: '2026-12-12',
  data_max_period: null, last_ingest_at: '2026-11-13 09:00:28', last_success_at: '2026-11-13 09:00:00',
  expected_date: '2026-11-13', fresh: 'fresh', lag_days: 0,
  note: '事件日可以在未来，新鲜度按采集运行判定。', error: null,
}

function reportDay(date: string, status: ReportCalendarDay['status'], patch: Partial<ReportCalendarDay> = {}): ReportCalendarDay {
  return { date, status, reason: null, market_as_of: null, finished_at: null, can_run: false, ...patch }
}

const idleBackfill: TaskItem = {
  key: 'report_backfill', name: '报表缺口补全', desc: '', source: '', schedule: '仅手动触发', running: false,
  last_started_at: null, last_run_at: null, last_error: null, last_result: null,
  cancelled: false, cancel_requested: false, log: [],
}

async function open(path: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/data-center', component: DataCenterPage },
      { path: '/brief', component: { template: '<div />' } },
      { path: '/review', component: { template: '<div />' } },
      { path: '/sector-rotation', component: { template: '<div />' } },
      { path: '/impact-factors', component: { template: '<div />' } },
    ],
  })
  await router.push(path)
  const wrapper = mount(DataCenterPage, {
    global: { plugins: [router, createPinia()], stubs: { KlineCoveragePanel: true } },
  })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(getTaskState).mockResolvedValue({ code: 200, data: idleBackfill })
  vi.mocked(getTaskInventory).mockResolvedValue({
    code: 200, data: {
      checked_at: '2026-11-14 19:00:00', expected_date: '2026-11-13',
      summary: { total: 2, fresh: 2, warn: 0, stale: 0, idle: 0, unknown: 0 },
      tasks: [row, { ...row, task_key: 'tdx_import', data_max_date: '2026-11-13' }],
    },
  })
  vi.mocked(listTasks).mockResolvedValue({
    code: 200, data: { tasks: [{
      key: 'calendar', name: '财经日历采集', desc: '', source: '百度财经日历',
      schedule: '工作日 09:00', running: false, last_started_at: null, last_run_at: null,
      last_error: null, last_result: null, cancelled: false, cancel_requested: false, log: [],
      scope_options: [],
    }] },
  })
  vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [] } })
  vi.mocked(getCollectionStatus).mockResolvedValue({ code: 200, data: { tasks: [] } })
  vi.mocked(getCatalystEvents).mockResolvedValue({ code: 200, data: [] })
  vi.mocked(getNewsCalendar).mockResolvedValue({
    code: 200, data: { month: '2026-11', today: '2026-11-15', days: [] },
  })
})

describe('数据中心分类预览', () => {
  it('旧其他任务地址打开日 K，导航包含分时质量入口', async () => {
    const { wrapper } = await open('/data-center?dataset=tasks&task=plan_review')
    const nav = wrapper.get('nav[aria-label="数据分类"]')
    expect(nav.findAll('a').map(link => link.text())).toEqual([
      '总览', '日 K', '财务', '新闻', '宏观', '研报', '财经日历', '催化剂', '分时质量', '盘前晨报', '盘后复盘', '板块轮动',
    ])
    expect(nav.get('[aria-current="page"]').text()).toBe('日 K')
    expect(wrapper.find('kline-coverage-panel-stub').exists()).toBe(true)
    expect(getTaskInventory).not.toHaveBeenCalled()
    expect(getTaskHistory).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('板块轮动按所选交易日打开并保留归档版本', async () => {
    vi.mocked(getSectorRotationDates).mockResolvedValue({ code: 200, data: {
      month: '2026-10', today: '2026-11-13', group: 'industry', days: [
        { date: '2026-10-29', status: 'missing', reason: '缺少基础日 K', can_backfill: true },
        { date: '2026-10-30', status: 'partial', version: 'r2', reason: '仅部分窗口可核验', can_backfill: true },
      ],
    } })
    const { wrapper } = await open('/data-center?dataset=sector_rotation&date=2026-10-30')
    expect(getSectorRotationDates).toHaveBeenCalledWith('2026-10', 'industry')
    expect(wrapper.get('nav[aria-label="数据分类"] [aria-current="page"]').text()).toBe('板块轮动')
    expect(wrapper.text()).toContain('仅部分窗口可核验')
    const link = wrapper.findAll('a').find(item => item.text() === '查看当日轮动')!
    expect(new URL(link.element.href).searchParams.get('version')).toBe('r2')
    expect(new URL(link.element.href).searchParams.get('date')).toBe('2026-10-30')
    expect(getTaskInventory).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('采集任务没有日志和历史时分别提示暂无', async () => {
    const { wrapper } = await open('/data-center?dataset=calendar')
    expect(wrapper.text()).toContain('暂无采集记录')
    await wrapper.findAll('.run-switch button')[1].trigger('click')
    expect(wrapper.text()).toContain('暂无执行日志')
    wrapper.unmount()
  })

  it('离开数据中心时，在途任务查询不会恢复轮询', async () => {
    vi.useFakeTimers()
    let complete!: (value: Awaited<ReturnType<typeof listTasks>>) => void
    vi.mocked(listTasks).mockImplementation(() => new Promise(resolve => { complete = resolve }))

    const { wrapper } = await open('/data-center?dataset=calendar')
    try {
      expect(listTasks).toHaveBeenCalledTimes(1)
      wrapper.unmount()
      complete({ code: 200, data: { tasks: [] } })
      await vi.advanceTimersByTimeAsync(16000)
      expect(listTasks).toHaveBeenCalledTimes(1)
      expect(getTaskHistory).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('新闻月历可换月和点选周末，未来日不可选', async () => {
    vi.mocked(getNewsCalendar).mockResolvedValueOnce({ code: 200, data: {
      month: '2026-11', today: '2026-11-15',
      days: [
        { date: '2026-11-14', article_count: 7, stock_count: 4 },
        { date: '2026-11-15', article_count: 0, stock_count: 0 },
        { date: '2026-11-16', article_count: null, stock_count: null },
      ],
    } }).mockResolvedValueOnce({ code: 200, data: {
      month: '2026-10', today: '2026-11-15',
      days: [{ date: '2026-10-03', article_count: 11, stock_count: 9 }],
    } })
    const { wrapper } = await open('/data-center?dataset=news')
    const panel = wrapper.get('[aria-label="个股新闻月历"]')
    expect(panel.get('[aria-current=date]').text()).toContain('今天')
    expect(panel.get('button[aria-label="2026-11-16，未来"]').attributes()).toHaveProperty('disabled')
    await panel.get('button[aria-label="2026-11-14，已收录 7 篇"]').trigger('click')
    expect(panel.get('.day-detail').text()).toContain('关联标的4 只')
    await panel.findAll('.month-controls button')[0].trigger('click')
    await flushPromises()
    expect(vi.mocked(getNewsCalendar)).toHaveBeenLastCalledWith('2026-10')
    expect(panel.get('.day-detail').text()).toContain('11 篇')
    wrapper.unmount()
  })

  it('分开显示个股新闻与快讯，复用全市场补采任务及失败记录', async () => {
    const base = await vi.mocked(getTaskInventory)()
    vi.mocked(getTaskInventory).mockResolvedValue({
      code: 200, data: { ...base.data!, tasks: [{
        ...row, task_key: 'news', entity_count: 120, expected_date: null, fresh: 'unknown',
        fast_news: { row_count: 12, latest_published_at: '2026-11-13 14:44:02', scan_date: '2026-11-13',
          last_cutoff_at: '2026-11-13 15:00:00', watched_codes: 9, pending_windows: 2 },
      }] },
    })
    const tasks = (await vi.mocked(listTasks)()).data!.tasks
    vi.mocked(listTasks).mockResolvedValue({
      code: 200, data: { tasks: [{
        ...tasks[0], key: 'news', name: '全市场新闻采集', source: '东方财富', schedule: '仅手动触发',
      }] },
    })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 3, task_key: 'news', task_name: '全市场新闻采集', status: 'failed',
      started_at: '2026-11-13 15:10:00', finished_at: '2026-11-13 15:11:00', error: '来源请求超时',
      result: { collection_date: '2026-11-13', total: 100, done: 40, remaining: 60, saved: 3, failed: 1 },
    }] } })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'news' } })
    const { wrapper } = await open('/data-center?dataset=news')
    expect(wrapper.text()).toContain('个股新闻库存')
    expect(wrapper.text()).toContain('关注快讯')
    expect(wrapper.text()).toContain('待补扫区间2 段')
    expect(wrapper.get('a[href="/impact-factors"]').text()).toBe('市场观察 · 财联社快讯')
    const runs = wrapper.get('[aria-label="最近采集记录"]').text()
    expect(runs).toContain('来源请求超时')
    expect(runs).toContain('待续跑 60 只')
    expect(runs).toContain('补采批次 2026-11-13')
    const button = wrapper.get('button.collection-action')
    expect(button.text()).toBe('新闻补采')
    await button.trigger('click')
    expect(triggerTask).not.toHaveBeenCalled()
    const form = wrapper.get('form[aria-label="新闻补采范围"]')
    await form.get('select[name="period"]').setValue('recent')
    await form.trigger('submit')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith('news')
    wrapper.unmount()
  })

  it('新闻没有扫描记录时不显示零段来冒充齐全', async () => {
    const base = await vi.mocked(getTaskInventory)()
    vi.mocked(getTaskInventory).mockResolvedValue({
      code: 200, data: { ...base.data!, tasks: [{
        ...row, task_key: 'news', fast_news: { row_count: 0, latest_published_at: null, scan_date: null,
          last_cutoff_at: null, watched_codes: null, pending_windows: null },
      }] },
    })
    const { wrapper } = await open('/data-center?dataset=news')
    expect(wrapper.text()).toContain('暂无扫描记录')
    expect(wrapper.text()).not.toContain('待补扫区间')
    wrapper.unmount()
  })

  it('新闻运行时显示断点和逐股更新，计数未就绪时显示不定进度', async () => {
    const [base] = (await listTasks()).data!.tasks
    const news: TaskItem = { ...base, key: 'news', running: true }
    const progress = {
      phase: '逐只核对新闻', unit: '只' as const, done: 960, total: 5585,
      current: '600519.SH 贵州茅台', batch: '2026-12-01',
      metrics: { 断点已核对: [960, '只'] as [number, string], 本轮新增: [0, '篇'] as [number, string] },
    }
    vi.mocked(listTasks).mockResolvedValueOnce({ code: 200, data: { tasks: [news] } })
      .mockResolvedValueOnce({ code: 200, data: { tasks: [{ ...news, collection_progress: progress }] } })
      .mockResolvedValue({ code: 200, data: { tasks: [{
        ...news, collection_progress: { ...progress, done: 961, current: '600520.SH 文一科技' },
      }] } })
    vi.useFakeTimers()
    const { wrapper } = await open('/data-center?dataset=news')
    try {
      const bar = () => wrapper.get('progress[aria-label="新闻采集进度"]')
      expect(bar().attributes('value')).toBeUndefined()
      await vi.advanceTimersByTimeAsync(2500)
      expect(bar().attributes()).toMatchObject({ value: '960', max: '5585' })
      expect(wrapper.get('.collection-progress').text()).toContain('已核对 960 / 5,585 只')
      expect(wrapper.get('.collection-progress').text()).toContain('600519.SH 贵州茅台')
      expect(wrapper.get('.collection-progress').text()).toContain('4,625 只')
      await vi.advanceTimersByTimeAsync(2500)
      expect(bar().attributes('value')).toBe('961')
      expect(wrapper.get('.collection-progress').text()).toContain('600520.SH 文一科技')
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('从财务页启动任务，运行时可以停止，结束后刷新库存并区分写入数和报告期', async () => {
    vi.useFakeTimers()
    const task: TaskItem = {
      key: 'financial', name: '财务采集', desc: '', source: 'QMT 共享内存',
      schedule: '周一 07:00', running: false, last_started_at: null, last_run_at: null,
      last_error: null, last_result: null, cancelled: false, cancel_requested: false, log: [],
    }
    const history: TaskHistoryItem[] = []
    vi.mocked(listTasks).mockImplementation(async () => ({ code: 200, data: { tasks: [{ ...task }] } }))
    vi.mocked(getTaskHistory).mockImplementation(async () => ({ code: 200, data: { history: [...history] } }))
    vi.mocked(triggerTask).mockImplementation(async () => {
      task.running = true
      return { code: 200, data: { triggered: true, key: 'financial' } }
    })
    vi.mocked(stopTask).mockImplementation(async () => {
      task.cancel_requested = true
      return { code: 200, data: { stopped: true, key: 'financial' } }
    })
    const { wrapper } = await open('/data-center?dataset=financial')
    try {
      const start = wrapper.get('button.collection-action')
      await start.trigger('click')
      await flushPromises()
      expect(triggerTask).toHaveBeenCalledWith('financial')
      expect(start.attributes('disabled')).toBeDefined()
      await wrapper.get('.stop-action').trigger('click')
      await flushPromises()
      expect(stopTask).toHaveBeenCalledWith('financial')
      expect(wrapper.get('.stop-action').attributes('disabled')).toBeDefined()
      task.running = false
      history.push({
        id: 1, task_key: 'financial', task_name: '财务采集', status: 'completed',
        started_at: '2026-11-14 19:00:00', finished_at: '2026-11-14 19:00:10', error: null,
        result: { collected: 348, skipped: 7, latest_report_date: '2026-09-30', report_period_advanced: false },
      })
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(getTaskInventory).toHaveBeenCalledTimes(2)
      const records = wrapper.get('[aria-label="最近采集记录"]').text()
      expect(records).toContain('已写入或更新 348 只')
      expect(records).toContain('无可用财报 7 只')
      expect(records).toContain('报告期 未推进')
      expect(start.attributes('disabled')).toBeUndefined()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('没有任务时禁用财务采集，仍展示历史的跳过原因', async () => {
    vi.mocked(getTaskHistory).mockResolvedValue({
      code: 200, data: { history: [{
        id: 2, task_key: 'financial', task_name: '财务采集', status: 'skipped',
        started_at: '2026-11-14 19:00:00', finished_at: '2026-11-14 19:00:00', error: null,
        result: { skipped: true, reason: 'QMT 已手动停用' },
      }] },
    })
    const { wrapper } = await open('/data-center?dataset=financial')
    expect(wrapper.get('button.collection-action').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-label="最近采集记录"]').text()).toContain('已跳过')
    expect(wrapper.text()).toContain('QMT 已手动停用')
    expect(wrapper.text()).not.toContain('无可用财报')
    wrapper.unmount()
  })

  it('宏观页展示各指标的日期，并用同一个任务记录手动采集结果', async () => {
    const previous = (await getTaskInventory()).data
    vi.mocked(getTaskInventory).mockClear()
    vi.mocked(getTaskInventory).mockResolvedValue({
      code: 200, data: { ...previous, tasks: [{
        ...row, task_key: 'macro', macro_latest: [
          { indicator: 'social_financing', period: '2026-10', value: 11429, unit: '亿元' },
          { indicator: 'bond_us_10y', period: '2026-11-13', value: 5.15, unit: '%' },
        ],
      }] },
    })
    const task = (await listTasks()).data.tasks[0]!
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{ ...task, key: 'macro' }] } })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'macro' } })
    const { wrapper } = await open('/data-center?dataset=macro')
    const metrics = wrapper.get('[aria-label="各宏观指标最新数据"]')
    expect(metrics.text()).toContain('社融单月增量2026-1011,429亿元')
    expect(metrics.text()).toContain('美国 10 年期国债2026-11-135.15%')
    expect(metrics.text()).toContain('CPI 同比暂无数据')
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 3, task_key: 'macro', task_name: '宏观经济数据采集', status: 'failed',
      started_at: '2026-11-14 19:00:00', finished_at: '2026-11-14 19:00:02', error: null,
      result: { social_financing: 10, m2: -1, failed: 1, reason: 'M2 数据源无结果' },
    }] } })
    await wrapper.get('.collection-action').trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith('macro')
    expect(getTaskInventory).toHaveBeenCalledTimes(2)
    const records = wrapper.get('[aria-label="最近采集记录"]').text()
    expect(records).toContain('社融 10 条')
    expect(records).toContain('M2 采集失败')
    expect(records).toContain('M2 数据源无结果')
    wrapper.unmount()
  })

  it('总览按实时任务和最近执行结果显示状态，独立展示库存与整轮成功时间', async () => {
    vi.mocked(getCollectionStatus).mockResolvedValue({ code: 200, data: { tasks: [
      { key: 'news', running: true, cancel_requested: false, scope: null, scope_options: [], last_attempt: null,
        collection_progress: { phase: '核对新闻', done: 2, total: 10, unit: '只', current: null, batch: null, metrics: {} } },
      { key: 'calendar', running: false, cancel_requested: false, scope: null, scope_options: [], last_attempt: {
        id: 10, task_key: 'calendar', task_name: '财经日历采集', status: 'failed',
        started_at: '2026-11-14 09:00:00', finished_at: '2026-11-14 09:00:10',
        error: '一天未核对', result: { checked_days: 37, failed_days: 1 },
      } },
    ] } })
    const { wrapper } = await open('/data-center?dataset=overview')
    const table = wrapper.get('[aria-label="采集数据总览"]')
    expect(table.findAll('.inventory-row')).toHaveLength(7)
    const calendar = table.findAll('tr').find(row => row.text().includes('财经日历'))!
    expect(calendar.text()).toContain('≈2,790')
    expect(calendar.text()).toContain('部分失败')
    expect(calendar.text()).toContain('2026-11-13 09:00:00')
    const news = table.findAll('tr').find(row => row.text().includes('新闻'))!
    expect(news.text()).toContain('运行中')
    expect(news.text()).toContain('全市场')
    expect(news.get('progress').attributes()).toMatchObject({ value: '2', max: '10' })
    expect(wrapper.findAll('nav [aria-current="page"]').map(link => link.text())).toEqual(['总览'])
    expect(getTaskHistory).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('盘后复盘标签可逐日检查缺档、翻月并补做所选交易日', async () => {
    const today = '2026-12-01'
    const missing = '2026-11-04'
    const days = [
      reportDay('2026-11-02', 'archived'), reportDay('2026-11-03', 'legacy'),
      reportDay(missing, 'missing', { can_run: true }), reportDay('2026-11-07', 'closed'),
    ]
    vi.mocked(getReportCalendar).mockResolvedValueOnce({
      code: 200, data: { today, month: '2026-12', days: [reportDay(today, 'pending'), reportDay('2026-12-02', 'future')] },
    }).mockResolvedValueOnce({ code: 200, data: { today, month: '2026-11', days } })
    const { wrapper } = await open('/data-center?dataset=review')
    const panel = wrapper.get('[aria-label="盘后复盘月历"]')
    expect(wrapper.get('nav [aria-current="page"]').text()).toBe('盘后复盘')
    expect(panel.get('button[aria-label="2026-12-01，待收盘"]').attributes('disabled')).toBeUndefined()
    expect(panel.get('button[aria-label="2026-12-02，未到"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.report-run').exists()).toBe(false)
    expect(wrapper.find('a[href="/review?date=2026-12-01"]').exists()).toBe(false)
    await panel.get('button[aria-label="上月"]').trigger('click')
    await flushPromises()
    expect(getReportCalendar).toHaveBeenLastCalledWith('review', '2026-11')
    expect(panel.get('button[aria-label="2026-11-07，休市"]').attributes('disabled')).toBeDefined()
    expect(panel.find('button[aria-label="2026-11-03，旧版记录"]').exists()).toBe(true)
    await panel.get('button[aria-label="2026-11-02，已归档"]').trigger('click')
    expect(wrapper.get('a[href="/review?date=2026-11-02"]').text()).toBe('查看当日复盘')
    await panel.get('button[aria-label="2026-11-04，未归档"]').trigger('click')
    vi.mocked(runReview).mockResolvedValue({
      code: 200, data: { trade_date: missing, status: 'archived', saved: true, report: null },
    })
    vi.mocked(getReportCalendar).mockResolvedValue({
      code: 200, data: { today, month: '2026-11', days: days.map(day => day.date === missing ? reportDay(missing, 'archived') : day) },
    })
    await wrapper.get('.report-run').trigger('click')
    await flushPromises()
    expect(runReview).toHaveBeenCalledExactlyOnceWith(missing)
    expect(panel.get('button[aria-label="2026-11-04，已归档"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.find('.report-run').exists()).toBe(false)
    expect(getTaskInventory).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('总览可打开盘后复盘月历并只读查阅当天未归档的复盘', async () => {
    const today = '2026-12-02'
    vi.mocked(getReportCalendar).mockResolvedValue({ code: 200, data: {
      today, month: '2026-12', days: [reportDay(today, 'missing', { can_run: true })],
    } })
    const { wrapper, router } = await open('/data-center?dataset=overview')

    const entry = wrapper.get('header a[href="/data-center?dataset=review"]')
    expect(entry.text()).toBe('盘后复盘月历')
    await entry.trigger('click')
    await flushPromises()
    const review = wrapper.get(`[aria-label="所选交易日"] a[href="/review?date=${today}"]`)
    expect(review.text()).toBe('查看当日复盘')
    await review.trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.fullPath).toBe(`/review?date=${today}`)
    expect(runReview).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('盘前晨报标签保留实际生成记录和缺报原因，读取失败可刷新重试', async () => {
    vi.mocked(getReportCalendar).mockRejectedValueOnce(new Error('月历读取失败')).mockResolvedValue({
      code: 200, data: { today: '2026-11-25', month: '2026-11', days: [
        reportDay('2026-11-23', 'missing'),
        reportDay('2026-11-24', 'postponed', { reason: '缺少上一交易日行情' }),
        reportDay('2026-11-25', 'generated', { market_as_of: '2026-11-24' }),
      ] },
    })
    const { wrapper } = await open('/data-center?dataset=brief')
    expect(wrapper.get('nav [aria-current="page"]').text()).toBe('盘前晨报')
    expect(wrapper.get('[role="alert"]').text()).toContain('月历读取失败')
    await wrapper.get('.report-refresh').trigger('click')
    await flushPromises()
    const panel = wrapper.get('[aria-label="盘前晨报月历"]')
    expect(panel.find('button[aria-label="2026-11-23，未生成"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('2026-11-24')
    await panel.get('button[aria-label="2026-11-24，已推迟"]').trigger('click')
    expect(wrapper.text()).toContain('缺少上一交易日行情')
    expect(wrapper.find('a[href="/brief?date=2026-11-24"]').exists()).toBe(true)
    expect(runReview).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('复盘缺少日 K 时显示覆盖原因并保留待补状态', async () => {
    const target = '2026-12-01'
    vi.mocked(getReportCalendar).mockResolvedValue({
      code: 200, data: { today: target, month: '2026-12', days: [reportDay(target, 'missing', { can_run: true })] },
    })
    vi.mocked(runReview).mockResolvedValue({
      code: 200, data: { trade_date: target, status: 'unavailable', saved: false, report: {
        trade_date: target, mode: 'formal', reason: 'insufficient_coverage', coverage: { count: 5, baseline: 100 }, sections: {},
      } },
    })
    const { wrapper } = await open('/data-center?dataset=review')
    await wrapper.get('.report-run').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('该交易日日 K 覆盖未达标（5 / 100 只）')
    expect(wrapper.get('button[aria-label="2026-12-01，未归档"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('.report-run').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('近三十天补全只提交报表品种，按后台进度更新并展示跨月结果', async () => {
    vi.useFakeTimers()
    const day = '2026-12-01'
    vi.mocked(getReportCalendar).mockResolvedValue({
      code: 200, data: { today: day, month: '2026-12', days: [reportDay(day, 'missing')] },
    })
    const { wrapper } = await open('/data-center?dataset=brief')
    try {
      expect(wrapper.get('.report-backfill').text()).toContain('仅补齐已到期交易日缺少的行情快照。')
      vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'report_backfill' } })
      vi.mocked(getTaskState).mockResolvedValue({
        code: 200, data: { ...idleBackfill, running: true, scope: { report_kind: 'brief' },
          collection_progress: { phase: '补全缺少报表的交易日', unit: '天', done: 1, total: 3, current: day,
            batch: '2026-11-02 至 2026-12-01', metrics: { 已补全: [1, '天'] } } },
      })
      await wrapper.get('.report-backfill-start').trigger('click')
      await flushPromises()
      expect(triggerTask).toHaveBeenCalledExactlyOnceWith('report_backfill', { scope: { report_kind: 'brief' } })
      expect(wrapper.get('.report-backfill progress').attributes()).toMatchObject({ value: '1', max: '3' })

      vi.mocked(getTaskState).mockResolvedValue({ code: 200, data: idleBackfill })
      vi.mocked(getReportCalendar).mockResolvedValue({
        code: 200, data: { today: day, month: '2026-12', days: [reportDay(day, 'backfilled')], last_backfill: {
          status: 'failed', error: '1 天未补全', result: {
            start_date: '2026-11-02', end_date: day, total: 3, filled: 2, failed: 1,
            day_results: { '2026-11-03': { status: 'unavailable', reason: '缺少所需日 K' } },
          },
        } },
      })
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(wrapper.get('.report-backfill').text()).toContain('2026-11-02 至 2026-12-01')
      expect(wrapper.get('.report-backfill').text()).toContain('缺少所需日 K')
      expect(wrapper.find('button[aria-label="2026-12-01，已补全"]').exists()).toBe(true)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('财经日历按日期提交，执行记录显示所选范围', async () => {
    const scope = { start_date: '2026-11-10', end_date: '2026-11-12' }
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'calendar' } })
    const { wrapper } = await open('/data-center?dataset=calendar')
    const form = wrapper.get('form[aria-label="按日期采集"]')
    await form.get('input[name="start_date"]').setValue(scope.start_date)
    await form.get('input[name="end_date"]').setValue(scope.end_date)
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 15, task_key: 'calendar', task_name: '财经日历采集', status: 'completed',
      started_at: '2026-11-15 09:00:00', finished_at: '2026-11-15 09:00:05',
      error: null, result: { scope, checked_days: 3 },
    }] } })
    await form.trigger('submit')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith('calendar', { scope })
    expect(wrapper.get('.run-list').text()).toContain('2026-11-10 至 2026-11-12')
    wrapper.unmount()
  })

  it('后端缺少按范围采集能力时不显示入口', async () => {
    const response = await listTasks()
    const [task] = response.data!.tasks
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{ ...task, scope_options: undefined }] } })
    const { wrapper } = await open('/data-center?dataset=calendar')
    expect(wrapper.find('form[aria-label="按日期采集"]').exists()).toBe(false)
    expect(wrapper.get('.collection-action').text()).toContain('采集财经日历')
    wrapper.unmount()
  })

  it('总览发现采集结束后自动刷新库存，切走后停止轮询', async () => {
    vi.useFakeTimers()
    const running = { key: 'news', running: true, cancel_requested: false, scope: null,
      scope_options: [], last_attempt: null }
    vi.mocked(getCollectionStatus)
      .mockResolvedValueOnce({ code: 200, data: { tasks: [running] } })
      .mockResolvedValue({ code: 200, data: { tasks: [{ ...running, running: false }] } })
    const { wrapper, router } = await open('/data-center?dataset=overview')
    try {
      expect(getTaskInventory).toHaveBeenCalledTimes(1)
      await vi.advanceTimersByTimeAsync(2500)
      expect(getTaskInventory).toHaveBeenCalledTimes(2)
      await router.push('/data-center')
      await vi.advanceTimersByTimeAsync(15000)
      expect(getCollectionStatus).toHaveBeenCalledTimes(2)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('研报页分开显示评级日期和预测年度，手动采集后刷新统一记录', async () => {
    const previous = (await getTaskInventory()).data
    vi.mocked(getTaskInventory).mockClear()
    vi.mocked(getTaskInventory).mockResolvedValue({
      code: 200, data: { ...previous, tasks: [{
        ...row, task_key: 'report', data_max_date: '2026-11-14',
        report_summary: { forecast_year: 2026, forecast_stocks: 2891, profit_stocks: 2330 },
      }] },
    })
    const task = (await listTasks()).data.tasks[0]!
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{ ...task, key: 'report' }] } })
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'report' } })
    const { wrapper } = await open('/data-center?dataset=report')
    expect(wrapper.text()).toContain('最新评级发布日期2026-11-14')
    expect(wrapper.text()).toContain('最新预测年度2026')
    expect(wrapper.text()).toContain('有净利润预测2,330 只')
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 4, task_key: 'report', task_name: '全市场研报采集', status: 'completed',
      started_at: '2026-11-15 08:00:00', finished_at: '2026-11-15 08:01:00', error: null,
      result: { window_start: '2026-11-09', window_end: '2026-11-15', published: 221, done: 209, forecast: 0 },
    }] } })
    await wrapper.get('.collection-action').trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith('report')
    expect(getTaskInventory).toHaveBeenCalledTimes(2)
    const records = wrapper.get('[aria-label="最近采集记录"]').text()
    expect(records).toContain('来源发布 221 篇')
    expect(records).toContain('处理标的 209 只')
    expect(records).toContain('预测更新 0 只')
    wrapper.unmount()
  })

  it('分类切换只查询对应的采集历史，未来事件范围和入库时间独立显示', async () => {
    const { wrapper, router } = await open('/data-center?dataset=overview')
    await wrapper.get('nav a[href$="dataset=calendar"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.dataset).toBe('calendar')
    expect(getTaskHistory).toHaveBeenLastCalledWith('calendar', 30)
    expect(wrapper.findAll('nav [aria-current="page"]').map(link => link.text())).toEqual(['财经日历'])
    const facts = wrapper.get('[aria-label="数据库存与更新"]').text()
    expect(facts).toContain('2026-12-12')
    expect(facts).toContain('最近入库2026-11-13 09:00:28')
    expect(wrapper.text()).toContain('百度财经日历')
    expect(wrapper.text()).toContain('暂无采集记录')
    expect(wrapper.text()).not.toContain('立即触发')
    wrapper.unmount()
  })

  it('财经日历手动采集后显示日期核对、无事件和未核对原因', async () => {
    const { wrapper } = await open('/data-center?dataset=calendar')
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'calendar' } })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 45, task_key: 'calendar', task_name: '财经日历采集', status: 'failed',
      started_at: '2026-11-15 09:00:00', finished_at: '2026-11-15 09:00:03', error: null, result: {
        window_start: '2026-11-08', window_end: '2026-12-15',
        checked_days: 37, empty_days: 6, failed_days: 1, actual_events: 163, collected: 844,
        reason: '百度未明确返回区间内的全部日期',
      },
    }] } })
    await wrapper.get('.collection-action').trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith('calendar')
    const record = wrapper.get('[aria-label="最近采集记录"]').text()
    for (const text of ['2026-11-08 至 2026-12-15', '已核对 37 天', '无事件 6 天',
      '未核对 1 天', '含公布值 163 条', '百度未明确返回区间内的全部日期']) {
      expect(record).toContain(text)
    }
    wrapper.unmount()
  })

  it('催化剂无数据时有空态；手动采集后更新排期原文和运行记录', async () => {
    const task = (await listTasks()).data!.tasks[0]
    vi.mocked(listTasks).mockResolvedValue({ code: 200, data: { tasks: [{ ...task, key: 'catalyst' }] } })
    const { wrapper } = await open('/data-center?dataset=catalyst')
    expect(wrapper.text()).toContain('暂无已核实排期')
    vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { triggered: true, key: 'catalyst' } })
    vi.mocked(getCatalystEvents).mockResolvedValue({ code: 200, data: [{
      event_date: '2026-11-23', title: '上海工程机械展', source_url: 'https://bauma-china.com/en/discover/',
    }] })
    vi.mocked(getTaskHistory).mockResolvedValue({ code: 200, data: { history: [{
      id: 55, task_key: 'catalyst', task_name: '关键催化剂采集', status: 'completed',
      started_at: '2026-11-15 09:10:00', finished_at: '2026-11-15 09:10:05', error: null,
      result: { sources_ok: 3, sources_failed: 0, saved: 6 },
    }] } })
    await wrapper.get('.collection-action').trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith('catalyst')
    expect(wrapper.get('table[aria-label="未来已核实排期"] a').attributes('href')).toBe('https://bauma-china.com/en/discover/')
    expect(wrapper.get('[aria-label="最近采集记录"]').text()).toContain('已核对来源 3 个')
    expect(wrapper.get('[aria-label="最近采集记录"]').text()).toContain('处理排期 6 条')
    wrapper.unmount()
  })

  it('库存查询失败时仍显示历史，刷新可以重取两者', async () => {
    vi.mocked(getTaskInventory).mockRejectedValueOnce(new Error('查询失败'))
    vi.mocked(getTaskHistory).mockResolvedValue({
      code: 200, data: { history: [{
        id: 44, task_key: 'report', task_name: '全市场研报采集', status: 'failed',
        started_at: '2026-11-13 08:00:00', finished_at: '2026-11-13 08:01:00',
        result: { failed: 2681 }, error: '2681 只处理失败',
      }] },
    })
    const { wrapper } = await open('/data-center?dataset=report')
    expect(wrapper.get('[role="alert"]').text()).toContain('无法读取数据库存')
    expect(wrapper.get('[aria-label="最近采集记录"]').text()).toContain('2681 只处理失败')
    await wrapper.get('.hub-refresh').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(getTaskHistory).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('原数据中心地址仍默认打开日 K，无须查询其他库存', async () => {
    const { wrapper } = await open('/data-center')
    expect(wrapper.find('kline-coverage-panel-stub').exists()).toBe(true)
    expect(getTaskInventory).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
