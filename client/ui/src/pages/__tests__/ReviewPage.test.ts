import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ReviewPage from '../ReviewPage.vue'

const mocks = vi.hoisted(() => ({ read: vi.fn(), run: vi.fn(), replace: vi.fn() }))
vi.mock('@/api/reviews', () => ({ getReviewReport: mocks.read, runReview: mocks.run }))
vi.mock('vue-router', () => ({ useRouter: () => ({ replace: mocks.replace }) }))

const date = '2026-12-02'
const metric = { value: -0.15, unit: '%', valid: 2, candidates: 2, representative: true }
function response(day = date, status = 'waiting') {
  return { code: 200, data: { trade_date: day, status, report: {
    trade_date: day, mode: 'formal', baseline_as_of: '2026-12-01',
    pending: [{ section: 'rotation', reason: '行业当日资金待核验', coverage: { observed_board_count: 98, board_count: 128 } }],
    sections: {
      market: { status: 'ready', data: { r1: metric, breadth: [{ ...metric, value: 68.26, valid: 5567 }] } },
      rotation: { status: 'partial', data: { groups: {} } },
      brief_check: { status: 'unavailable', reason: '晨报原记录缺失' },
    },
  } } }
}

beforeEach(() => {
  vi.resetAllMocks()
  mocks.read.mockResolvedValue(response())
})

describe('公共盘后复盘', () => {
  it('晨报逐项保留盘中有效数与固定时点链接', async () => {
    const archive = response()
    const url = '/sector-rotation?mode=intraday&date=2026-12-02&slot=11%3A30&board_id=concept-BK1128'
    Object.assign(archive.data.report.sections.brief_check, { status: 'partial', data: { items: [{
      board_id: 'concept-BK1128', stage: '延续', name: 'CPO概念', checks: [], intraday_link: url,
      intraday: { observed: 7, expected: 48, first_slot: '09:35', last_slot: '11:30' },
    }] } })
    mocks.read.mockResolvedValue(archive)
    const wrapper = mount(ReviewPage)
    await flushPromises()
    expect(wrapper.text()).toContain('7 / 48')
    expect(wrapper.get('a[href*="mode=intraday"]').attributes('href')).toBe(url)
  })
  it('展示资金等待与同日可用行情，采用直达日期', async () => {
    const wrapper = mount(ReviewPage, { props: { reportDate: date } })
    await flushPromises()
    expect(mocks.read).toHaveBeenCalledWith(date)
    expect(wrapper.get('[role="status"]').text()).toContain('等待')
    expect(wrapper.text()).toContain('98/128')
    expect(wrapper.text()).toContain('68.26%')
    expect(wrapper.text()).toContain('晨报原记录缺失')
    expect(wrapper.text()).not.toContain('持仓')
  })

  it('支持空报告和明确的交易日期切换', async () => {
    mocks.read.mockResolvedValue({ code: 200, data: { trade_date: date, status: 'unavailable', report: null, reason: '尚未收盘' } })
    const wrapper = mount(ReviewPage)
    await flushPromises()
    expect(wrapper.text()).toContain('尚未收盘')
    await wrapper.get('input[type=date]').setValue('2026-12-01')
    expect(mocks.replace).toHaveBeenCalledWith({ path: '/review', query: { date: '2026-12-01' } })
  })

  it('保存正式稿门槛未通过时显示实际等待状态', async () => {
    mocks.run.mockResolvedValue(response())
    const wrapper = mount(ReviewPage, { props: { reportDate: date } })
    await flushPromises()
    await wrapper.get('[data-testid=generate-review]').trigger('click')
    await flushPromises()
    expect(mocks.run).toHaveBeenCalledWith(date)
    expect(wrapper.get('[role="status"]').text()).toContain('等待')
    expect(wrapper.text()).toContain('行业当日资金待核验')
  })

  it('切换日期时忽略迟到的旧响应', async () => {
    let resolveOld: (value: unknown) => void = () => {}
    mocks.read.mockReset().mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve }))
      .mockResolvedValueOnce(response('2026-12-01', 'archived'))
    const wrapper = mount(ReviewPage, { props: { reportDate: date } })
    await wrapper.setProps({ reportDate: '2026-12-01' })
    await flushPromises()
    resolveOld(response())
    await flushPromises()
    expect(wrapper.get('input').element.value).toBe('2026-12-01')
    expect(wrapper.get('[role="status"]').text()).toContain('已归档')
  })
})
