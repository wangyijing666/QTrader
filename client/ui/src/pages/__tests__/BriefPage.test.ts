import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { BriefReport, ReportMetric } from '@/api/brief'
import BriefPage from '../BriefPage.vue'

const mocks = vi.hoisted(() => ({
  getBriefReportDates: vi.fn(), getBriefReport: vi.fn(),
}))

vi.mock('@/api/brief', () => mocks)

const DAY = '2026-11-16'
const HISTORY = '2026-11-13'

function metric(value: number | null, window = 5, representative = true): ReportMetric {
  return { as_of: HISTORY, window, unit: '百分点', value, source: '通达信同批前复权',
    valid: representative ? 238 : 9, candidates: 241, reason: representative ? null : 'low_coverage',
    representative, small_direction: null }
}

function briefResponse(overrides: Partial<BriefReport> = {}) {
  const session = overrides.market_as_of ?? HISTORY
  return {
    code: 200,
    data: {
      trade_date: DAY, mode: 'formal', market_as_of: HISTORY, generated_at: `${DAY}T08:45:00+08:00`,
      status: 'available', coverage: { count: 7281, baseline: 7287 },
      rotation: { trade_date: session, known_at: `${DAY}T08:45:00+08:00`, window: 5, status: 'partial', reason: null,
        groups: { industry: { status: 'partial', reason: '部分板块待核验', version: '117.2-r1', fund_version: 'fund-r3',
          coverage: { board_count: 128, states_observed: 74, price_flow_pairs: 112 } } },
        stages: [{ key: 'strengthening', label: '接棒候选', basis: '5 日超额转正。', matched_count: 1,
          watch: '盘中观察相对强势。', boards: [{
            board_id: 'industry-1', name: '汽车零部件', group: 'industry', previous_state: '当前偏弱',
            return_1d_pct: 2.3, return_pct: 7.4, excess_1d_pp: 1.2, excess_pp: 2.7, net_inflow_cny: -140000000,
            net_inflow_1d_cny: 0, fund_observed_days: 5, fund_positive_days: 2, breadth_pct: 65,
            price_flow: '5 日上涨，主力净流出，价资分歧', duration: '状态连续至少 2 日',
            evidence_link: `/sector-rotation?date=${session}&board_id=industry-1&version=117.2-r1&comparison_version=fund-r3`,
          }] }, { key: 'continuing', label: '强势延续', basis: '单日继续相对领先。', matched_count: 0, watch: '', boards: [] },
        { key: 'cooling', label: '开始降温', basis: '5 日超额转为非正。', matched_count: 0, watch: '', boards: [] }],
      },
      market: { r1: metric(-0.68, 1), r5: metric(-0.94), breadth: [metric(25, 1, false)], turnover_ratio: metric(1) },
      picks: { picks: [{ stock_code: '601000.SH', stock_name: '研究标的', industry: '运输', score: 1.2,
        momentum_pct: 2, turnover_rate: null, roe: null }],
        picks_total: 1, universe: 5000, industries: 60, coverage: {} },
      ...overrides,
    } satisfies BriefReport,
  }
}

async function mountPage(reportDate?: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { template: '<div />' } },
    { path: '/sector-rotation', component: { template: '<div />' } },
    { path: '/stock/:code', component: { template: '<div />' } },
  ] })
  await router.push('/')
  const wrapper = mount(BriefPage, { props: { reportDate }, global: { plugins: [createPinia(), router] } })
  await flushPromises()
  return wrapper
}

describe('BriefPage 盘前观察', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    mocks.getBriefReportDates.mockResolvedValue({ code: 200, data: { today: DAY, trading: true, dates: [HISTORY] } })
    mocks.getBriefReport.mockResolvedValue(briefResponse())
  })

  it('首屏给出三类公开轮动判断，证据链接带所选日及资金版本', async () => {
    const response = briefResponse()
    Object.assign(response.data, { holdings: [{ industry: '个人持仓测试值' }], plans: ['个人计划测试值'] })
    mocks.getBriefReport.mockResolvedValue(response)
    const wrapper = await mountPage()
    expect(wrapper.text()).not.toContain('推送飞书')
    const analysis = wrapper.get('.rotation-context')
    expect(analysis.text()).toContain(`${HISTORY} 日终归档`)
    expect(analysis.text()).toContain('接棒候选')
    expect(analysis.text()).toContain('强势延续')
    expect(analysis.text()).toContain('开始降温')
    expect(analysis.text()).toContain('−1.40 亿元')
    expect(analysis.text()).toContain('1 日 0 元')
    expect(analysis.text()).toContain('价资分歧')
    expect(analysis.text()).toContain('状态连续至少 2 日')
    expect(analysis.text()).toContain('状态已核验 74/128 个')
    expect(analysis.get('a').attributes('href')).toContain('version=117.2-r1&comparison_version=fund-r3')
    expect(analysis.get('[role="region"]').attributes('tabindex')).toBe('0')
    expect(wrapper.text()).not.toContain('个人持仓测试值')
    expect(wrapper.text()).not.toContain('个人计划测试值')
    expect(wrapper.get('.research').attributes('open')).toBeUndefined()
    expect(wrapper.get('.research a').attributes('href')).toBe('/stock/601000.SH')
    expect(wrapper.get('.market-context').text()).toContain('上涨占比待核验')
    wrapper.unmount()
  })

  it('选历史日时清空正式晨报并展示实际行情截点', async () => {
    const wrapper = await mountPage()
    mocks.getBriefReport.mockResolvedValue(briefResponse({ trade_date: HISTORY, market_as_of: '2026-11-12',
      mode: 'market_recalculation', picks: undefined }))
    await wrapper.get('select').setValue(HISTORY)
    await flushPromises()
    expect(mocks.getBriefReport).toHaveBeenLastCalledWith(HISTORY)
    expect(wrapper.text()).toContain('行情截至 2026-11-12')
    expect(wrapper.get('.report').text()).toContain('本次读取时即时回算')
    expect(wrapper.get('.rotation-context').text()).toContain('2026-11-12 日终归档')
    expect(wrapper.text()).not.toContain('盘中观察相对强势')
    expect(wrapper.text()).not.toContain('推送飞书')
    wrapper.unmount()
  })

  it('从数据中心打开较早的日期时选中该日并展示行情回算', async () => {
    const reportDate = '2026-10-09'
    mocks.getBriefReport.mockResolvedValue(briefResponse({
      trade_date: reportDate, market_as_of: '2026-09-30', mode: 'market_recalculation',
    }))
    const wrapper = await mountPage(reportDate)
    expect(mocks.getBriefReport).toHaveBeenCalledExactlyOnceWith(reportDate)
    expect(wrapper.get('select').element.value).toBe(reportDate)
    expect(wrapper.text()).toContain('行情截至 2026-09-30')
    expect(wrapper.text()).toContain('盘前行情回算')
    wrapper.unmount()
  })

  it('历史回算展示已归档来源、成交额、日 K 覆盖及五日广度的核验情况', async () => {
    const samples = ['2026-11-06', '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12']
    mocks.getBriefReport.mockResolvedValue(briefResponse({
      trade_date: HISTORY, market_as_of: samples[4], mode: 'market_recalculation', archived: true,
      coverage: { count: 7283, baseline: 7285 },
      market: {
        r1: metric(-1.65, 1), r5: metric(-2.15), turnover_ratio: metric(0.95),
        amount: metric(1404097904270.01, 0),
        breadth: samples.map((day, i) => ({ ...metric(i === 0 ? 30 : 10.5, 1, i !== 0), as_of: day })),
      },
    }))
    const wrapper = await mountPage(HISTORY)
    expect(wrapper.get('.report').text()).toContain('已归档的历史行情回算')
    const context = wrapper.get('.market-context')
    expect(context.text()).toContain('14,040.98 亿元')
    expect(context.text()).toContain('7,283 / 7,285 只')
    const rows = context.findAll('tbody tr')
    expect(rows).toHaveLength(5)
    expect(rows[0].text()).toContain('2026-11-06')
    expect(rows[0].text()).toContain('30.0%（样本）')
    expect(rows[0].text()).toContain('可比样本不足')
    expect(rows[0].text()).toContain('9 / 241 只')
    expect(rows[4].text()).toContain('2026-11-12')
    expect(rows[4].text()).toContain('10.5%')
    expect(rows[4].text()).not.toContain('样本不足')
    wrapper.unmount()
  })

  it('历史回算仍可打开缺少成交额及广度明细的旧归档', async () => {
    mocks.getBriefReport.mockResolvedValue(briefResponse({
      trade_date: HISTORY, mode: 'market_recalculation', archived: true,
      market: { r1: metric(-1, 1), r5: metric(-2), turnover_ratio: metric(0.95) },
    }))
    const wrapper = await mountPage(HISTORY)
    expect(wrapper.get('.report').text()).toContain('已归档的历史行情回算')
    expect(wrapper.get('.market-context').text()).toContain('0.95 倍')
    expect(wrapper.find('.market-context table').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('undefined')
    wrapper.unmount()
  })

  it('休市时明确显示最近交易日入口，点击才读该日报表', async () => {
    mocks.getBriefReportDates.mockResolvedValue({ code: 200, data: { today: '2026-11-15', trading: false, dates: [HISTORY] } })
    const wrapper = await mountPage()
    expect(wrapper.text()).toContain('今天休市')
    expect(mocks.getBriefReport).not.toHaveBeenCalled()
    await wrapper.get('.report button').trigger('click')
    expect(mocks.getBriefReport).toHaveBeenCalledWith(HISTORY)
    wrapper.unmount()
  })

  it('没有上一日轮动归档时显示对应缺口，市场背景仍可查看', async () => {
    mocks.getBriefReport.mockResolvedValue(briefResponse({ rotation: { ...briefResponse().data.rotation,
      status: 'unavailable', reason: '该交易日缺少可核验的板块轮动归档', stages: [], groups: {} } }))
    const wrapper = await mountPage()
    expect(wrapper.text()).toContain('该交易日缺少可核验的板块轮动归档')
    expect(wrapper.text()).toContain('沪深 300 · 5 日')
    expect(wrapper.find('.rotation-table').exists()).toBe(false)
    wrapper.unmount()
  })

  it('拒绝偏离上一交易日的轮动响应', async () => {
    mocks.getBriefReport.mockResolvedValue(briefResponse({ rotation: { ...briefResponse().data.rotation, trade_date: DAY } }))
    const wrapper = await mountPage()
    expect(wrapper.get('[role="alert"]').text()).toContain('轮动归档日期与晨报行情截止日不一致')
    wrapper.unmount()
  })

  it('拒绝错误交易日的响应', async () => {
    mocks.getBriefReport.mockResolvedValue(briefResponse({ trade_date: HISTORY }))
    const wrapper = await mountPage()
    expect(wrapper.get('[role="alert"]').text()).toContain('与所选日期不一致')
    wrapper.unmount()
  })

  it('空响应和请求失败都呈现明确状态', async () => {
    mocks.getBriefReport.mockResolvedValue({ code: 200, data: null })
    const wrapper = await mountPage()
    expect(wrapper.text()).toContain('未取得晨报')
    mocks.getBriefReport.mockRejectedValue(new Error('行情读取失败'))
    await wrapper.get('.controls button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('行情读取失败')
    wrapper.unmount()
  })
})
