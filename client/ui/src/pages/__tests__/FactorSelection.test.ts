import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { loadSelectionBoards, loadSelectionRanking, type SelectionBoards, type SelectionFactor } from '@/api/impactFactors'
import FactorCatalog from '../impact/FactorCatalog.vue'
import FactorSelection from '../impact/FactorSelection.vue'

vi.mock('@/api/impactFactors', () => ({
  loadSelectionBoards: vi.fn(),
  loadSelectionRanking: vi.fn(),
}))

const catalog: SelectionFactor[] = [
  { key: 'momentum_63d', name: '63 日动量', category: '价格与趋势', formula: '复权收盘价计算', unit: 'ratio', selection_default: true, reference_preset: true, research: false, lookback: 64 },
  { key: 'reversal_5d', name: '5 日反转', category: '价格与趋势', formula: '负向五日收益率', unit: 'ratio', selection_default: true, reference_preset: true, research: true, lookback: 21 },
]
const boards: SelectionBoards = {
  status: 'ready', trade_date: '2026-12-04', evaluated_at: '2026-12-06T05:00:00+08:00',
  ranked_industries: 2, total_industries: 2,
  rows: [{ board_id: 'industry-one', name: '家电', rank: 1, score: 0.86, phase: '中性',
    momentum_21d: 0.03, relative_60d: 0.08, amount_ratio_5_60d: 1.2, coverage: 0.98, members: 12 }],
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(loadSelectionBoards).mockResolvedValue({ code: 200, data: boards })
  vi.mocked(loadSelectionRanking).mockResolvedValue({ code: 200, data: {
    status: 'ready', trade_date: '2026-12-04', window_start: '2026-08-31',
    factor_keys: ['momentum_63d', 'reversal_5d'], candidate_count: 8, complete_count: 8,
    candidates_by_industry: { 家电: 8 }, exclusions: {},
    rows: [{ rank: 1, code: '000001.SZ', name: '示例证券', industry: '家电',
      score: 0.5, raw_factors: { momentum_63d: 0.04, reversal_5d: 0.02 },
      contributions: { momentum_63d: 0.2, reversal_5d: 0.3 } }],
  } })
})

describe('多因子选股', () => {
  it('行业榜从空组合进入，应用参考预设并运行后可查看分项贡献', async () => {
    const unselected = catalog.map((factor) => ({ ...factor, selection_default: false }))
    const wrapper = mount(FactorSelection, { props: { catalog: unselected }, global: { stubs: { RouterLink: RouterLinkStub } } })
    await flushPromises()

    expect(loadSelectionRanking).not.toHaveBeenCalled()
    await wrapper.findAll('button').find((button) => button.text() === '应用十因子预设')?.trigger('click')
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeUndefined()
    expect(loadSelectionRanking).not.toHaveBeenCalled()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(loadSelectionRanking).toHaveBeenCalledWith({
      trade_date: '2026-12-04', board_ids: ['industry-one'], factor_keys: ['momentum_63d', 'reversal_5d'],
      top_stocks: 5, sample_per_industry: 15,
    })
    expect(wrapper.text()).toContain('家电')
    await wrapper.get('button[aria-label="查看示例证券的因子贡献"]').trigger('click')
    expect(wrapper.get('#selection-contributions').text()).toContain('63 日动量')
    expect(wrapper.get('#selection-contributions').text()).toContain('+0.2000')
    wrapper.unmount()
  })

  it('空行业时展示缺口且不会发出排名请求', async () => {
    vi.mocked(loadSelectionBoards).mockResolvedValueOnce({
      code: 200, data: { ...boards, status: 'unavailable', reason: '日线尚未就绪', rows: [] },
    })
    const wrapper = mount(FactorSelection, { props: { catalog }, global: { stubs: { RouterLink: RouterLinkStub } } })
    await flushPromises()

    expect(wrapper.text()).toContain('日线尚未就绪')
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeDefined()
    expect(loadSelectionRanking).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})

describe('分类因子库', () => {
  it('从指定因子输入 A 股代码并直达个股证据', async () => {
    const wrapper = mount(FactorCatalog, { props: { catalog }, global: { stubs: { RouterLink: RouterLinkStub } } })
    const destinations = wrapper.findAllComponents(RouterLinkStub).map(link => link.props('to'))
    expect(destinations).toContainEqual({ path: '/', hash: '#holding-risk' })
    expect(destinations).toContainEqual({ path: '/sector-rotation', query: { group: 'industry' } })
    expect(destinations).toContainEqual({ path: '/impact-factors', query: { view: 'research', study: 'regimes', factor: 'reversal_5d' } })
    await wrapper.get('button[aria-label="5 日反转个股诊断"]').trigger('click')
    await wrapper.get('input[placeholder="如 600519"]').setValue('920088')
    expect(wrapper.findAllComponents(RouterLinkStub).map((link) => link.props('to'))).toContainEqual(
      { path: '/stock/920088.BJ', query: { factor: 'reversal_5d' }, hash: '#stock-factors' },
    )
    wrapper.unmount()
  })
  it('用公式检索，并只给可检验的因子提供历史研究入口', async () => {
    const wrapper = mount(FactorCatalog, { props: { catalog }, global: { stubs: { RouterLink: RouterLinkStub } } })
    expect(wrapper.text()).toContain('63 日动量')

    await wrapper.get('input[type="search"]').setValue('五日收益')
    expect(wrapper.text()).not.toContain('63 日动量')
    expect(wrapper.text()).toContain('5 日反转')
    expect(wrapper.findAllComponents(RouterLinkStub).map((link) => link.props('to'))).toContainEqual(
      { path: '/impact-factors', query: { view: 'research', factor: 'reversal_5d' } },
    )
    await wrapper.get('input[type="search"]').setValue('无匹配因子')
    expect(wrapper.text()).toContain('未找到匹配因子')
    wrapper.unmount()
  })
})
