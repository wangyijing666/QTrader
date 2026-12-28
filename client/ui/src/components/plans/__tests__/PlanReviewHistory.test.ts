import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import PlanReviewHistory from '../PlanReviewHistory.vue'

const mock = vi.hoisted(() => vi.fn())
vi.mock('@/api/reviews', () => ({ getReviewList: mock }))

beforeEach(() => mock.mockReset())

describe('交易计划的历史核对', () => {
  it('展开时按需读取，空结果有明确状态', async () => {
    mock.mockResolvedValue({ code: 200, data: { date: null, items: [] } })
    const wrapper = mount(PlanReviewHistory)
    expect(mock).not.toHaveBeenCalled()
    wrapper.get('details').element.setAttribute('open', '')
    await wrapper.get('details').trigger('toggle')
    await flushPromises()
    expect(mock).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[role="status"]').text()).toBe('该日暂无计划核对记录')
  })

  it('选择交易日展示对应版本和提醒', async () => {
    const day = '2026-12-02'
    mock.mockResolvedValue({ code: 200, data: { date: day, items: [{
      stock_code: '600000.SH', stock_name: '浦发银行', summary: '已触及',
      versions: [{
        plan_version_id: 12, confirmed_at: day, effective_until: day, legacy: false,
        minute_coverage: { available: 240, expected: 240, complete: true },
        conditions: [{ condition_id: 'c1', condition: '达到对应价位', result: 'touched', evidence: null }],
        recorded_alerts: [{ alert_id: 'r1', fired_at: day, quotes: [] }],
      }],
    }] } })
    const wrapper = mount(PlanReviewHistory)
    await wrapper.get('input[type=date]').setValue(day)
    await flushPromises()
    expect(mock).toHaveBeenCalledWith({ date: day })
    expect(wrapper.text()).toContain('计划版本 #12')
    expect(wrapper.text()).toContain('已记录提醒 r1')
  })
})
