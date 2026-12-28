import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import {
  loadIndustryReplay, loadIndustryReplayDay, loadIndustryReplayStatus, submitIndustryReplay,
  type IndustryReplayDay, type IndustryReplayReport,
} from '@/api/industryReplay'
import IndustryReplay from '../impact/IndustryReplay.vue'

vi.mock('@/api/industryReplay', () => ({
  loadIndustryReplay: vi.fn(), loadIndustryReplayDay: vi.fn(), loadIndustryReplayStatus: vi.fn(), submitIndustryReplay: vi.fn(),
}))

const runId = 'd'.repeat(32)
const path = '/impact-factors?view=research&study=industry-replay'
const report: IndustryReplayReport = {
  status: 'ready', run_id: runId, input_version: 'e'.repeat(64), formula_version: 'industry_selection_pit_v1',
  archived_at: '2026-12-06T17:41:00+08:00', cutoff: '2026-12-06T06:00:00+08:00',
  price_start: '2025-07-24', price_end: '2026-11-25', holding_days: [1, 5, 10],
  segments: ['2026-02-02', '2026-08-19'].map((day) => ({ label: day, start: day, last: day, entry: day, exit: day, signals: [day] })),
  recipes: [{ key: 'ten', name: '十因子等权', factors: [] }, { key: 'two', name: '5 日反转＋20 日低乖离率', factors: [] }],
  summary: [{ segment: '2026-08-19', holding: 5, valid: 21, planned: 22, ten_pp: -0.466, two_pp: -0.607 }],
}
const picks = [{ rank: 1, code: '002155.SZ', industry: '贵金属', score: 1.4, return: null }]
const detail: IndustryReplayDay = {
  run_id: runId, signal_date: '2026-08-19', holding_days: 5, dates: ['2026-08-20', '2026-08-27'],
  industries: [{ name: '贵金属', rank: 1, score: 3 }], candidates: 41, status_unknown: [],
  complete_counts: { ten: 39, two: 41 }, common_pool: 39, labeled: 38, valid: false, benchmark: .02,
  portfolios: [{ key: 'two', mean: null, excess: null, picks }],
}
const stock = {
  code: '002155.SZ', membership: {
    name: '贵金属', code: '240101', effective_at: '2021-07-30T00:00:00', updated_at: '2026-02-10T10:00:00',
  },
  security: { source: 'BaoStock 逐日证券状态', listed_on: '2007-08-16', first_bar: '2007-08-16', status: 'normal' as const },
  positions: [], prices: [],
  label: { dates: detail.dates, basis_date: '2026-08-27', status: 'bar_missing_or_invalid', return: null,
           raw_opens: [null, 25] as [null, number], adjusted_opens: null },
}

async function open(query = '') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/impact-factors', component: IndustryReplay }] })
  await router.push(path + query)
  await router.isReady()
  const wrapper = mount(IndustryReplay, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(loadIndustryReplay).mockResolvedValue({ code: 200, data: report })
  vi.mocked(loadIndustryReplayStatus).mockResolvedValue({ code: 200, data: { status: 'not_started' } })
  vi.mocked(loadIndustryReplayDay).mockImplementation(async (id, signal, h, code) => ({
    code: 200, data: { ...detail, run_id: id, signal_date: signal, holding_days: Number(h), stock: code ? stock : undefined },
  }))
})

describe('强势行业复验', () => {
  it('空归档有明确状态，且没有复算按钮', async () => {
    vi.mocked(loadIndustryReplay).mockResolvedValueOnce({ code: 200, data: { status: 'no_report', run_id: null } })
    const { wrapper } = await open()

    expect(wrapper.text()).toContain('暂无强势行业复验归档')
    expect(wrapper.find('button').exists()).toBe(false)
    expect(loadIndustryReplayDay).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('按段和期限切换，保留缺开盘的原入选股并可打开其证据', async () => {
    const { wrapper, router } = await open()

    await wrapper.get('select[name="industry_segment"]').setValue('2026-08-19')
    await flushPromises()
    await wrapper.get('select[name="industry_holding"]').setValue('5')
    await flushPromises()
    expect(loadIndustryReplayDay).toHaveBeenLastCalledWith(runId, '2026-08-19', '5', undefined)
    expect(wrapper.text()).toContain('21／22')
    expect(wrapper.text()).toContain('不可比较')
    expect(wrapper.text()).toContain('002155.SZ')

    await wrapper.get('a[data-stock="002155.SZ"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ run_id: runId, segment: '2026-08-19', holding_days: '5',
      signal_date: '2026-08-19', stock_code: '002155.SZ' })
    expect(wrapper.text()).toContain('BaoStock 逐日证券状态')
    expect(wrapper.text()).toContain('开盘价缺失或无效')
    wrapper.unmount()
  })

  it('指定归档的深链直接读逐股证据，重跑只提交该归档编号', async () => {
    vi.mocked(submitIndustryReplay).mockResolvedValueOnce({ code: 200, data: { triggered: true } })
    vi.mocked(loadIndustryReplayStatus)
      .mockResolvedValueOnce({ code: 200, data: { status: 'not_started' } })
      .mockResolvedValueOnce({ code: 200, data: { status: 'running', phase: 'rebuilding_industries',
        progress: { processed: 20, total: 88 } } })
    const { wrapper } = await open('&run_id=' + runId + '&segment=2026-08-19&holding_days=10&signal_date=2026-08-19&stock_code=002155.SZ')

    expect(loadIndustryReplayDay).toHaveBeenLastCalledWith(runId, '2026-08-19', '10', '002155.SZ')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(submitIndustryReplay).toHaveBeenCalledWith(runId)
    expect(wrapper.get('progress').attributes('value')).toBe('20')
    expect(wrapper.get('button').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})
