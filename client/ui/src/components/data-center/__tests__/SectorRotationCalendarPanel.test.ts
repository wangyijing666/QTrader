import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { getSectorRotationDates, type SectorRotationCalendar } from '@/api/sectorRotation'
import { getTaskState, stopTask, triggerTask } from '@/api/tasks'
import type { TaskItem } from '@/types'
import SectorRotationCalendarPanel from '../SectorRotationCalendarPanel.vue'

vi.mock('@/api/sectorRotation', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/sectorRotation')>(), getSectorRotationDates: vi.fn(),
}))
vi.mock('@/api/tasks', () => ({ getTaskState: vi.fn(), stopTask: vi.fn(), triggerTask: vi.fn() }))

const key = 'sector_rotation_backfill'
const idle: TaskItem = {
  key, name: '轮动补全', source: '', schedule: '', desc: '', running: false,
  last_started_at: null, last_run_at: null, last_result: null, last_error: null,
  cancel_requested: false, cancelled: false, log: [],
}
const dates = { month: '2026-11', today: '2026-11-13', group: 'industry' as const, days: [
  { date: '2026-11-12', status: 'blocked' as const, can_backfill: false, reason: '缺少基础日 K' },
  { date: '2026-11-13', status: 'missing' as const, can_backfill: true },
] }

async function open() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/data-center', component: SectorRotationCalendarPanel },
    { path: '/sector-rotation', component: { template: '<div />' } },
  ] })
  await router.push('/data-center?dataset=sector_rotation')
  const wrapper = mount(SectorRotationCalendarPanel, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(getSectorRotationDates).mockResolvedValue({ code: 200, data: dates })
  vi.mocked(getTaskState).mockResolvedValue({ code: 200, data: idle })
  vi.mocked(triggerTask).mockResolvedValue({ code: 200, data: { key, triggered: true } })
})

afterEach(() => vi.useRealTimers())

describe('板块轮动覆盖和补全', () => {
  it('按盘中应采时点显示真实缺口，直达同日观察', async () => {
    const { wrapper, router } = await open()
    vi.mocked(getSectorRotationDates).mockResolvedValue({ code: 200, data: { ...dates, metric: 'intraday',
      days: [{ date: '2026-11-13', status: 'partial', can_backfill: false, observed_slots: 12, captured_slots: 18, expected_slots: 48 }] } })
    await wrapper.get('#rotation-coverage-metric').setValue('intraday')
    await flushPromises()
    expect(router.currentRoute.value.query.metric).toBe('intraday')
    expect(wrapper.get('.day-detail').text()).toContain('12 / 48')
    expect(wrapper.get('.day-link').attributes('href')).toContain('mode=intraday')
    expect(wrapper.find('[aria-label="板块轮动补全"]').exists()).toBe(false)
    wrapper.unmount()
  })
  it('选择日期查看缺口原因，按月触发服务端仅补缺并显示当前日期和进度', async () => {
    const running = { ...idle, running: true, collection_progress: {
      phase: '正在计算归档', current: '2026-11-13', done: 1, total: 2, unit: '天' as const,
      batch: '2026-11', metrics: { 已完成: [1, '天'] as [number, string] },
    } }
    vi.mocked(getTaskState).mockResolvedValueOnce({ code: 200, data: idle }).mockResolvedValue({ code: 200, data: running })
    const { wrapper, router } = await open()
    await wrapper.get('[aria-label="2026-11-12，数据未就绪"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.date).toBe('2026-11-12')
    expect(wrapper.get('[aria-label="所选交易日"]').text()).toContain('缺少基础日 K')
    await wrapper.findAll('button').find(button => button.text() === '补全本月')!.trigger('click')
    await flushPromises()

    expect(triggerTask).toHaveBeenCalledWith(key, { month: '2026-11', group: 'industry' })
    const progress = wrapper.get('progress')
    expect(progress.attributes()).toMatchObject({ value: '1', max: '2', 'aria-label': '板块轮动补全进度' })
    expect(wrapper.text()).toContain('正在计算归档')
    expect(wrapper.text()).toContain('已完成 1 天')
    wrapper.unmount()
  })

  it('近 30 天补全不传入月份，支持停止，任务结束后刷新月历', async () => {
    vi.useFakeTimers()
    const running = { ...idle, running: true }
    vi.mocked(getTaskState).mockResolvedValueOnce({ code: 200, data: idle })
      .mockResolvedValueOnce({ code: 200, data: running })
      .mockResolvedValueOnce({ code: 200, data: { ...running, cancel_requested: true } })
      .mockResolvedValue({ code: 200, data: { ...idle, cancelled: true, last_run_at: '2026-11-13 18:00:00' } })
    vi.mocked(stopTask).mockResolvedValue({ code: 200, data: { key, stopped: true } })
    const { wrapper } = await open()
    await wrapper.findAll('button').find(button => button.text() === '补全近 30 天')!.trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenCalledWith(key, { month: undefined, group: 'industry' })
    await wrapper.findAll('button').find(button => button.text() === '停止补全')!.trigger('click')
    await flushPromises()
    expect(stopTask).toHaveBeenCalledWith(key)
    expect(wrapper.text()).toContain('正在停止')
    await vi.advanceTimersByTimeAsync(2500)
    expect(getSectorRotationDates).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('上次补全已停止')
    wrapper.unmount()
  })

  it('月历空数据可重试，有完整归档时不显示本月待补日期', async () => {
    vi.mocked(getSectorRotationDates).mockResolvedValueOnce({ code: 200, data: { ...dates, days: [] } })
      .mockResolvedValue({ code: 200, data: { ...dates, days: [{ date: '2026-11-13', status: 'ready', can_backfill: false }] } })
    const { wrapper } = await open()
    expect(wrapper.text()).toContain('本月暂无可显示的日期')
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('本月没有待补日期')
    expect(wrapper.findAll('button').find(button => button.text() === '补全本月')!.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('重点概念月历使用自己的缺口、归档版本与补全任务参数', async () => {
    vi.mocked(getSectorRotationDates).mockImplementation(async (_, group) => ({ code: 200, data: group === 'concept' ? {
      ...dates, group, days: [{ date: '2026-11-13', status: 'partial', version: '117.2-r6',
        can_backfill: true, reason: '缺少当日成分快照', windows: [
          { window: 20, status: 'partial', ranked_count: 8, board_count: 10, reason: '部分概念日线未齐',
            diagnostics: { retryable: false, missing_concept_dates: { BK1688: ['2026-10-16'], BK0900: ['2026-10-19'] },
              concept_names: { BK1688: '大基金持股' }, source_history_start: { BK1688: '2026-11-03' } } },
        ] }],
    } : dates }))
    const { wrapper, router } = await open()
    await wrapper.get('#rotation-coverage-group').setValue('concept')
    await flushPromises()

    expect(router.currentRoute.value.query.group).toBe('concept')
    expect(getSectorRotationDates).toHaveBeenLastCalledWith(undefined, 'concept')
    expect(wrapper.get('[aria-label="重点概念日终轮动月历"]').text()).toContain('部分归档')
    expect(wrapper.get('[aria-label="所选交易日"]').text()).toContain('缺少当日成分快照')
    expect(wrapper.get('[aria-label="所选交易日"]').text()).toContain('大基金持股缺少日线 · 2026-10-16')
    expect(wrapper.get('[aria-label="所选交易日"]').text()).toContain('大基金持股当前可查日线始于 2026-11-03')
    expect(wrapper.get('[aria-label="所选交易日"]').text()).toContain('1 个重点概念缺少日线 · 2026-10-19')
    expect(wrapper.get('[aria-label="所选交易日"]').text()).not.toContain('BK0900')
    const link = wrapper.get<HTMLAnchorElement>('a[href*="/sector-rotation"][href*="window=20"]')
    expect(new URL(link.element.href).searchParams.get('group')).toBe('concept')
    expect(new URL(link.element.href).searchParams.get('version')).toBe('117.2-r6')
    await wrapper.findAll('button').find(button => button.text() === '补全本月')!.trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenLastCalledWith(key, { month: '2026-11', group: 'concept' })
    wrapper.unmount()
  })

  it('按所选交易日展示各窗口缺项，并打开对应窗口的固定版本', async () => {
    const calendar: SectorRotationCalendar = { ...dates, days: [
      { date: '2026-11-12', status: 'partial', can_backfill: true, version: '117.2-r4', windows: [
        { window: 5, status: 'ready', ranked_count: 122, board_count: 128, reason: null,
          diagnostics: { retryable: false, confirmed_suspension_count: 3, confirmed_delisted_count: 1,
            rebuilt_price_count: 7, backup_daily_count: 1 } },
        { window: 10, status: 'partial', ranked_count: 119, board_count: 128, reason: '部分板块缺少完整的收盘价凭据',
          diagnostics: { retryable: true, missing_proof_count: 3, insufficient_sample_count: 2, low_coverage_count: 4,
            missing_dates: ['2026-11-05', '2026-11-06', '2026-11-09', '2026-11-11'],
            missing_benchmark_dates: ['2026-11-05'], missing_daily_dates: ['2026-11-06'], missing_market_dates: ['2026-11-09'] } },
        { window: 20, status: 'unavailable', ranked_count: null, board_count: null, reason: '缺少所需收盘日期' },
      ] },
      { date: '2026-11-13', status: 'ready', can_backfill: false, version: '117.2-r5', windows: [
        { window: 5, status: 'ready', ranked_count: 122, board_count: 128, reason: null },
      ] },
    ] }
    vi.mocked(getSectorRotationDates).mockResolvedValue({ code: 200, data: calendar })
    const { wrapper, router } = await open()
    const detail = wrapper.get('[aria-label="所选交易日"]')
    expect(detail.text()).toContain('整体归档已归档')
    expect(detail.text()).toContain('参评 122 / 128')
    expect(detail.text()).not.toContain('部分可用')

    await wrapper.get('[aria-label="2026-11-12，部分归档"]').trigger('click')
    await flushPromises()
    expect(detail.text()).toContain('整体归档部分归档')
    expect(detail.text()).toContain('部分板块缺少完整的收盘价凭据')
    expect(detail.text()).toContain('缺少所需收盘日期')
    expect(detail.text()).toContain('缺少沪深 300 日线 · 2026-11-05')
    expect(detail.text()).toContain('缺少个股日 K · 2026-11-06')
    expect(detail.text()).toContain('市场日 K 覆盖未达标 · 2026-11-09')
    expect(detail.text()).toContain('其他所需收盘数据缺失 · 2026-11-11')
    expect(detail.text()).toContain('缺少同批前复权凭据')
    expect(detail.text()).toContain('有效样本不足')
    expect(detail.text()).toContain('有效成分覆盖不足')
    expect(detail.text()).toContain('已核验全天停牌 3 条')
    expect(detail.text()).toContain('按摘牌日期排除 1 只成分')
    expect(detail.text()).toContain('重建同批前复权 7 只成分')
    expect(detail.text()).toContain('采用已核验备源日 K 1 条')
    expect(detail.text()).not.toContain('null')
    const windowLink = detail.get('a[href*="window=10"]')
    expect(windowLink.text()).toBe('10 日收益窗口')
    await windowLink.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/sector-rotation')
    expect(router.currentRoute.value.query).toEqual({
      date: '2026-11-12', group: 'industry', version: '117.2-r4', window: '10',
    })
    wrapper.unmount()
  })

  it('切换资金归档后展示金额覆盖缺口并带资金指标补全', async () => {
    vi.mocked(getSectorRotationDates).mockImplementation(async (_month, _group, metric) => ({ code: 200,
      data: metric === 'fund_flow' ? { ...dates, metric, days: [{ date: '2026-11-13', status: 'partial',
        can_backfill: true, version: 'fund-r9', windows: [{ window: 3, status: 'partial', ranked_count: 99,
          board_count: 128, reason: null, diagnostics: { retryable: true, missing_dates: ['2026-11-12'] } }] }] } : dates,
    }))
    const { wrapper, router } = await open()
    await wrapper.get('#rotation-coverage-metric').setValue('fund_flow')
    await flushPromises()

    expect(router.currentRoute.value.query.metric).toBe('fund_flow')
    expect(getSectorRotationDates).toHaveBeenLastCalledWith(undefined, 'industry', 'fund_flow')
    const detail = wrapper.get('[aria-label="所选交易日"]')
    expect(detail.text()).toContain('资金窗口明细')
    expect(detail.text()).toContain('已覆盖 99 / 128')
    expect(detail.text()).toContain('日终主力净额未齐 · 2026-11-12')
    const link = detail.get<HTMLAnchorElement>('a[href*="window=3"]')
    expect(new URL(link.element.href).searchParams.get('measure')).toBe('fund_flow')
    expect(new URL(link.element.href).searchParams.get('version')).toBe('fund-r9')

    await wrapper.findAll('button').find(button => button.text() === '补全本月')!.trigger('click')
    await flushPromises()
    expect(triggerTask).toHaveBeenLastCalledWith(key, { month: '2026-11', group: 'industry', metric: 'fund_flow' })
    wrapper.unmount()
  })

  it('当天日 K 未就绪仍可发起单日核验，显示等待原因并重新读月历', async () => {
    const today = dates.today
    vi.mocked(getSectorRotationDates).mockResolvedValue({ code: 200, data: { ...dates, days: [
      { date: today, status: 'pending', can_backfill: false },
    ] } })
    const reason = '等待通达信日 K 达标（有效 0 只，参考 7288）'
    vi.mocked(getTaskState).mockResolvedValueOnce({ code: 200, data: idle }).mockResolvedValue({ code: 200, data: {
      ...idle, target_date: today, last_error: reason, last_result: { group: 'industry', target_date: today,
        postponed: true, blocked: 1, day_results: { [today]: { status: 'unavailable', reason } },
      },
    } })
    const { wrapper } = await open()
    const refresh = wrapper.get<HTMLButtonElement>('[aria-label="所选交易日"] button')
    expect(refresh.text()).toBe('刷新所选日')
    expect(refresh.element.disabled).toBe(false)

    await refresh.trigger('click')
    await flushPromises()

    expect(triggerTask).toHaveBeenCalledExactlyOnceWith(key, { target_date: today, group: 'industry' })
    expect(getSectorRotationDates).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[role="status"]').text()).toContain(`${today} · 所选日暂未就绪 · ${reason}`)
    wrapper.unmount()
  })

  it('所选日刷新使用概念资金口径，休市和未来日期禁用', async () => {
    vi.mocked(getSectorRotationDates).mockImplementation(async (_month, group, metric) => ({ code: 200, data: {
      ...dates, group: group ?? 'industry', metric, days: [...dates.days,
        { date: '2026-11-08', status: 'non_trading', can_backfill: false },
        { date: '2026-11-14', status: 'pending', can_backfill: false },
      ],
    } }))
    const { wrapper } = await open()
    await wrapper.get('#rotation-coverage-group').setValue('concept')
    await flushPromises()
    await wrapper.get('#rotation-coverage-metric').setValue('fund_flow')
    await flushPromises()
    const refresh = () => wrapper.get<HTMLButtonElement>('[aria-label="所选交易日"] button')
    for (const label of ['2026-11-08，休市', '2026-11-14，等待归档']) {
      await wrapper.get(`[aria-label="${label}"]`).trigger('click')
      await flushPromises()
      expect(refresh().element.disabled).toBe(true)
    }

    await wrapper.get('[aria-label="2026-11-12，数据未就绪"]').trigger('click')
    await flushPromises()
    await refresh().trigger('click')
    await flushPromises()

    expect(triggerTask).toHaveBeenCalledExactlyOnceWith(key, {
      target_date: '2026-11-12', group: 'concept', metric: 'fund_flow',
    })
    wrapper.unmount()
  })
})
