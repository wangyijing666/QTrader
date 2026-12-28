import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { loadFactorCatalog, loadFactorReport, loadImpactMarket, submitFactorResearch, type FactorMetric, type ImpactObservation } from '@/api/impactFactors'
import { loadIndustryReplay } from '@/api/industryReplay'
import { loadFactorRegimes } from '@/api/factorRegimes'
import ImpactFactorsPage from '../ImpactFactorsPage.vue'

vi.mock('@/api/impactFactors', () => ({
  loadImpactMarket: vi.fn(), loadFactorCatalog: vi.fn(), loadFactorReport: vi.fn(), loadFactorDetail: vi.fn(), submitFactorResearch: vi.fn(),
}))
vi.mock('@/api/industryReplay', () => ({ loadIndustryReplay: vi.fn() }))
vi.mock('@/api/factorRegimes', () => ({ loadFactorRegimes: vi.fn() }))

const market: ImpactObservation = {
  trade_date: '2026-12-04', known_at: '2026-12-06T10:00:00+08:00', scope: 'market', board_id: null,
  mode: 'daily', board: null, boards: [], evidence_link: '/impact-factors?date=2026-12-04',
  market: { status: 'partial', breadth: null },
  news: { status: 'unavailable', reason: '查询窗口有断档', items: [] },
  schedule: { status: 'unavailable', window: 'upcoming', start: '2026-12-06', end_exclusive: '2026-12-13', events: [] },
}

async function open(path = '/impact-factors') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/impact-factors', component: ImpactFactorsPage },
  ] })
  await router.push(path)
  await router.isReady()
  const wrapper = mount(ImpactFactorsPage, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(loadImpactMarket).mockResolvedValue({ code: 200, data: market })
  vi.mocked(loadFactorReport).mockResolvedValue({ code: 200, data: { status: 'no_report', run_id: null } })
  vi.mocked(loadIndustryReplay).mockResolvedValue({ code: 200, data: { status: 'no_report', run_id: null } })
  vi.mocked(loadFactorRegimes).mockResolvedValue({ code: 200, data: { status: 'no_report', study_id: null } })
  vi.mocked(loadFactorCatalog).mockResolvedValue({ code: 200, data: { factors: [
    { key: 'momentum_20d', name: '20 日动量', category: '价格与趋势', formula: '21 个收盘价', unit: 'ratio', recommended: true },
    { key: 'average_amount_20d', name: '20 日日均成交额', category: '成交与流动性', formula: '近 20 日日均成交额', unit: 'cny', recommended: true },
    { key: 'rsi_14d', name: 'RSI(14)', category: '价格与趋势', formula: 'TA-Lib RSI', unit: 'points', recommended: false },
  ] } })
})

describe('影响因子', () => {
  it('从研究导航进入行情适用性时只读取该视图的归档', async () => {
    const { wrapper, router } = await open('/impact-factors?view=research&study=industry-replay')
    await wrapper.get('a[href*="study=regimes"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.study).toBe('regimes')
    expect(wrapper.text()).toContain('暂无行情适用性归档')
    expect(loadFactorReport).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('因子研究导航可打开强势行业复验，旧报告读取保持独立', async () => {
    const { wrapper, router } = await open('/impact-factors?view=research')
    await wrapper.get('nav[aria-label="因子研究视图"] a[href*="industry-replay"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ view: 'research', study: 'industry-replay' })
    expect(wrapper.text()).toContain('暂无强势行业复验归档')
    expect(loadFactorReport).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('当前入口保留日期省略，显示空数据和覆盖信息', async () => {
    const { wrapper, router } = await open()
    expect(loadImpactMarket).toHaveBeenCalledWith({})
    expect(wrapper.text()).toContain('未来七日排期')
    expect(wrapper.text()).toContain('查询窗口有断档')
    expect(router.currentRoute.value.query.date).toBeUndefined()
    wrapper.unmount()
  })

  it('按所选的固定时点刷新，迟到的大盘响应无法替换板块选择', async () => {
    let resolvePrevious: (result: { code: number; data: ImpactObservation }) => void = () => {}
    vi.mocked(loadImpactMarket)
      .mockImplementationOnce(() => new Promise((resolve) => { resolvePrevious = resolve }))
      .mockResolvedValueOnce({
        code: 200, data: { ...market, scope: 'industry', schedule: { ...market.schedule, window: 'historical' } },
      })
    const { wrapper, router } = await open('/impact-factors?date=2026-12-04&known_at=2026-12-04T14:23:00%2B08:00')
    await wrapper.get('select').setValue('industry')
    await flushPromises()
    resolvePrevious({ code: 200, data: market })
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({
      date: '2026-12-04', known_at: '2026-12-04T14:23:00+08:00', scope: 'industry',
    })
    expect(wrapper.text()).toContain('历史当日排期')
    expect(wrapper.text()).not.toContain('未来七日排期')
    wrapper.unmount()
  })

  it('按报告的冻结定义显示新因子和样本外比较', async () => {
    const run_id = 'b'.repeat(32)
    vi.mocked(loadFactorReport).mockResolvedValue({
      code: 200, data: {
        run_id, status: 'ready',
        parameters: {
          start_date: '2026-09-21', end_date: '2026-11-19', out_of_sample_start: '2026-10-28',
          formula_version: 'factor_selection_v2', talib_version: '0.7.1',
          factor_definitions: [{
            key: 'rsi_14d', name: '冻结的 RSI(14)', category: '价格与趋势', formula: '冻结公式', unit: 'points', recommended: false,
          }],
        },
        factor_coverage: { rsi_14d: { computed: 10, prepared: 9, missing: 1 } },
        factor_correlations: [{ left: 'momentum_20d', right: 'rsi_14d', rank_correlation: 0.8, days: 2, paired: 9 }],
      },
    })
    const { wrapper } = await open(`/impact-factors?view=research&run_id=${run_id}`)
    expect(loadFactorReport).toHaveBeenCalledWith(run_id)
    expect(wrapper.text()).toContain('冻结的 RSI(14)')
    expect(wrapper.text()).toContain('样本外因子相关性')
    expect(wrapper.text()).toContain('0.8')
    expect(wrapper.text()).toContain('输入缺项')
    wrapper.unmount()
  })

  it('提交研究后定位同一个运行编号并显示运行状态', async () => {
    const run_id = 'a'.repeat(32)
    vi.mocked(submitFactorResearch).mockResolvedValue({ code: 200, data: { run_id, triggered: true } })
    vi.mocked(loadFactorReport).mockImplementation(async (id) => ({
      code: 200, data: id ? { status: 'running', run_id } : { status: 'no_report', run_id: null },
    }))
    const { wrapper, router } = await open('/impact-factors?view=research')
    expect(wrapper.text()).toContain('暂无报告')
    await wrapper.get('input[value="rsi_14d"]').setValue(true)
    const fields = wrapper.findAll('input[type="date"]')
    await fields[0].setValue('2026-09-21')
    await fields[1].setValue('2026-11-19')
    await fields[2].setValue('2026-10-28')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(submitFactorResearch).toHaveBeenCalledWith({
      start_date: '2026-09-21', end_date: '2026-11-19', out_of_sample_start: '2026-10-28',
      factor_keys: ['momentum_20d', 'average_amount_20d', 'rsi_14d'],
    })
    expect(router.currentRoute.value.query).toMatchObject({ view: 'research', run_id })
    expect(wrapper.text()).toContain('计算中')
    wrapper.unmount()
  })

  it('目录指定研究因子，报告可按样本段筛选并按需展示五分组', async () => {
    const metric: FactorMetric = {
      factor_key: 'rsi_14d', holding_days: 5, segment: 'out_of_sample', status: 'ready',
      paired: 250, ic_days: 20, ic_mean: 0.234, icir: 0.5, icir_reference_only: false,
      spread: 0.01, boundary_days: 0, groups: [{ group: 1, days: 20, count: 50, return: 0.123 }],
    }
    vi.mocked(loadFactorReport).mockResolvedValueOnce({
      code: 200, data: {
        status: 'ready', run_id: 'c'.repeat(32), metrics: [metric, { ...metric, segment: 'early', ic_mean: 0.456 }],
        selection_comparison: {
          recipes: { reference_10_equal: { name: '十因子等权', factors: [] } },
          limitations: ['历史行业成分缺证'],
          summary: [{
            recipe: 'reference_10_equal', segment: 'out_of_sample', holding_days: 5, eligible_days: 22,
            matched_days: 21, top_mean: 0.03, pool_mean: 0.01, excess_mean: 0.02, positive_days: 13,
          }],
        },
      },
    })
    const { wrapper } = await open('/impact-factors?view=research&factor=rsi_14d')

    expect(wrapper.findAll('input[name="factor_keys"]:checked').map((input) => input.attributes('value'))).toEqual(['rsi_14d'])
    expect(wrapper.text()).toContain('0.234')
    expect(wrapper.text()).toContain('全 A 同池 Top 5 对照')
    expect(wrapper.text()).toContain('21／22')
    expect(wrapper.text()).not.toContain('0.456')
    expect(wrapper.text()).not.toContain('12.3%')
    await wrapper.get('.report-check input').setValue(true)
    expect(wrapper.text()).toContain('12.3%')
    await wrapper.get('.report-filters select').setValue('early')
    expect(wrapper.text()).toContain('0.456')
    expect(wrapper.text()).not.toContain('0.234')
    wrapper.unmount()
  })
})
