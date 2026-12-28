import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { loadFactorRegimes, type RegimeMetric, type RegimeStudy } from '@/api/factorRegimes'
import FactorRegimes from '../impact/FactorRegimes.vue'

vi.mock('@/api/factorRegimes', () => ({ loadFactorRegimes: vi.fn() }))
const first = 'b'.repeat(32)
const id = 'a'.repeat(64)
const metric: RegimeMetric = { regime: 'down', factor_key: 'reversal_5d', direction: 'reverse',
  signal_days: 1, paired: 28, ic_days: 1, spread_days: 1, ic_mean: -.135, spread: -.016,
  groups: [{ group: 1, assigned: 7, count: 5, days: 1, return: .024 }] }
const study: RegimeStudy = {
  status: 'ready', study_id: id, holding_days: 5, segment: '', rule_version: 'v1', index_source: '通达信', benchmark: '000300.SH',
  factors: [{ key: 'reversal_5d', name: '5 日反转' }, { key: 'average_amount_20d', name: '20 日日均成交额' }],
  segments: [{ run_id: first, input_version: 'c'.repeat(64), split: '2024-02-01', end: '2024-03-11',
    entry: '2024-01-03', exit: '2024-03-26' }], metrics: [metric],
  signals: [{ signal_date: '2024-02-01', base_date: '2024-01-04', base_close: 3400, close: 3217.71,
    base_available_at: null, available_at: null, return_20d: -.0536, regime: 'down', run_id: first,
    knowledge: 'historical_reconstruction', eligible: true }],
  reversals: [{ run_id: first, first: '2024-02-01', last: '2024-02-01', regime: 'down', factor_key: 'reversal_5d',
    ic_days: 1, spread_days: 1, ic_mean: -.135, spread: -.016 }],
}
async function open(query = '') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/impact-factors', component: FactorRegimes }] })
  await router.push('/impact-factors?view=research&study=regimes' + query)
  await router.isReady()
  const wrapper = mount(FactorRegimes, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}
beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(loadFactorRegimes).mockImplementation(async (_id, segment, days) => ({
    code: 200, data: { ...study, segment, holding_days: Number(days) },
  }))
})
describe('因子的行情适用性', () => {
  it('读取后固定归档，切换行情、期限和样本段并保留逐日证据链接', async () => {
    const { wrapper, router } = await open()
    expect(router.currentRoute.value.query.study_id).toBe(id)
    await wrapper.get('select[name="regime"]').setValue('down')
    await flushPromises()
    expect(wrapper.text()).toContain('有效收益股次')
    expect(wrapper.text()).toContain('反向')
    expect(wrapper.text()).toContain('样本有限')
    expect(wrapper.text()).toContain('2.40%')
    expect(wrapper.get('a[data-signal]').attributes('href')).toContain('signal_date=2024-02-01')
    await wrapper.get('select[name="holding_days"]').setValue('10')
    await flushPromises()
    await wrapper.get('select[name="segment"]').setValue(first)
    await flushPromises()
    expect(loadFactorRegimes).toHaveBeenLastCalledWith(id, first, '10')
    expect(router.currentRoute.value.query).toMatchObject({ study_id: id, regime: 'down', holding_days: '10', segment: first })
    wrapper.unmount()
  })
  it('空报告和失败都有明确提示，可重读同一份归档', async () => {
    vi.mocked(loadFactorRegimes).mockRejectedValueOnce(new Error('指定归档缺失'))
      .mockResolvedValueOnce({ code: 200, data: { status: 'no_report', study_id: null } })
    const { wrapper } = await open('&study_id=' + id)
    expect(wrapper.text()).toContain('指定归档缺失')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('暂无行情适用性归档')
    expect(wrapper.find('table').exists()).toBe(false)
    wrapper.unmount()
  })
  it('缺指数日和缺组收益保留缺项，可区分真实零收益', async () => {
    vi.mocked(loadFactorRegimes).mockResolvedValue({ code: 200, data: { ...study, signals: [
      { ...study.signals[0], regime: 'unknown', knowledge: 'missing', close: null, return_20d: null }], metrics: [
      { ...metric, ic_mean: 0, spread: null, direction: 'unavailable', groups: [] }] } })
    const { wrapper } = await open('&study_id=' + id + '&regime=down')
    expect(wrapper.text()).toContain('指数缺证 1 日')
    expect(wrapper.text()).toContain('无法判定')
    expect(wrapper.text()).toContain('0.0000')
    wrapper.unmount()
  })
  it('快速切换持有期时保留筛选控件，迟到响应不能覆盖已选期限', async () => {
    const { wrapper } = await open('&study_id=' + id + '&regime=down')
    let finish!: () => void
    vi.mocked(loadFactorRegimes).mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: { ...study, holding_days: 10 } })
    }))
    const control = wrapper.get('select[name="holding_days"]')
    await control.setValue('10')
    await flushPromises()
    expect(wrapper.text()).toContain('正在读取冻结报告')
    expect(wrapper.find('table').exists()).toBe(false)
    expect(wrapper.get('select[name="holding_days"]').element).toBe(control.element)
    await control.setValue('5')
    await flushPromises()
    finish()
    await flushPromises()
    expect(wrapper.text()).toContain('持有 5 日')
    expect(wrapper.get('button[aria-label^="下跌，5 日反转五分组"]').attributes('aria-label')).toContain('Rank IC -0.1350')
    wrapper.unmount()
  })
  it('旧版提供最新复验入口，原编号保持固定', async () => {
    const latest = 'f'.repeat(64)
    vi.mocked(loadFactorRegimes).mockResolvedValue({ code: 200, data: { ...study, latest_study_id: latest } })
    const { wrapper, router } = await open('&study_id=' + id)
    expect(router.currentRoute.value.query.study_id).toBe(id)
    expect(wrapper.get('a[aria-label="打开最新行情适用性归档"]').attributes('href')).toContain('study_id=' + latest)
    wrapper.unmount()
  })
  it('扩样可查看剔除两日和新增范围，区分可判定段数与未复现', async () => {
    const check = { direction: 'reverse' as const, ic_mean: -.135, spread: -.016, ic_days: 2, spread_days: 2, paired: 28 }
    const row = { scope: 'additional', down_days: 2, common_days: 1, reversal: { '1': check, '5': check, '10': check },
      amount: { '5': check, '10': check }, turnover_pattern: 'not_reproduced' as const }
    vi.mocked(loadFactorRegimes).mockImplementation(async (_id, segment, days) => ({ code: 200,
      data: { ...study, segment, holding_days: Number(days), downturn_comparison: { baseline_study: 'e'.repeat(64),
        selection_id: 'c'.repeat(64), excluded_dates: ['2024-02-01', '2024-02-02'], added_runs: [first], tested_segments: 1,
        matching_segments: 0, rows: [row, { ...row, scope: 'baseline' }, { ...row, scope: 'baseline_without_extremes',
          reversal: { ...row.reversal, '5': { ...check, direction: 'positive', ic_mean: .1, spread: .01 } } },
          { ...row, scope: first }] } } }))
    const { wrapper, router } = await open('&study_id=' + id)
    expect(wrapper.text()).toContain('0 / 1')
    expect(wrapper.text()).toContain('未复现')
    expect(wrapper.text()).toContain('持有 5 日时，原样本反向，剔除两日后正向')
    expect(wrapper.text()).toContain('新增样本中，1 段反向')
    expect(wrapper.get('a[aria-label="只查看原归档"]').attributes('href')).toContain('e'.repeat(64))
    await wrapper.get('a[data-cohort="additional"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ study_id: id, segment: 'additional', regime: 'down' })
    await wrapper.get('select[name="segment"]').setValue('baseline_without_extremes')
    await flushPromises()
    expect(loadFactorRegimes).toHaveBeenLastCalledWith(id, 'baseline_without_extremes', '5')
    await wrapper.get('select[name="holding_days"]').setValue('10')
    await flushPromises()
    expect(wrapper.text()).toContain('持有 10 日时，原样本反向，剔除两日后反向')
    wrapper.unmount()
  })
})
