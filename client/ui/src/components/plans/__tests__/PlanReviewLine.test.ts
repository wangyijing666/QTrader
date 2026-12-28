/**
 * PlanReviewLine 测试（spec 55 前端入口）
 *
 * 覆盖：四种 verdict 徽标 / 复盘日与摘要渲染 / 建议动作 / 无复盘时不渲染 / title 完整摘要。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import type { PlanReviewItem } from '@/types'
import PlanReviewLine from '../PlanReviewLine.vue'

function review(over: Partial<PlanReviewItem> = {}): PlanReviewItem {
  return {
    review_date: '2026-09-23',
    stock_code: '002292.SZ',
    stock_name: '奥飞娱乐',
    verdict: 'triggered',
    summary: '002292.SZ 奥飞娱乐：触及 止盈、止盈（收 9.13，+0.00%）',
    suggested_action: '执行计划',
    created_at: '2026-09-23 20:47:24',
    ...over,
  }
}

describe('PlanReviewLine', () => {
  it('渲染复盘日、摘要与建议动作', () => {
    const wrapper = mount(PlanReviewLine, { props: { review: review() } })
    const text = wrapper.text()
    expect(text).toContain('最近复盘')
    expect(text).toContain('2026-09-23')
    expect(text).toContain('触及 止盈、止盈')
    expect(text).toContain('执行计划')
    expect(wrapper.find('.review-line').attributes('title')).toContain('触及 止盈')
    wrapper.unmount()
  })

  it('verdict 徽标文案与色值（触及/偏离/未触及/无数据）', () => {
    const cases: [string, string][] = [
      ['triggered', '触及'],
      ['deviation', '偏离'],
      ['not_triggered', '未触及'],
      ['no_data', '证据不足或需核查'],
    ]
    for (const [verdict, label] of cases) {
      const wrapper = mount(PlanReviewLine, { props: { review: review({ verdict }) } })
      expect(wrapper.find('.rv-badge').text()).toBe(label)
      expect(wrapper.find('.rv-badge').attributes('style')).toContain('background')
      wrapper.unmount()
    }
  })

  it('未知 verdict 退化为原文案且不崩溃', () => {
    const wrapper = mount(PlanReviewLine, { props: { review: review({ verdict: 'weird' }) } })
    expect(wrapper.find('.rv-badge').text()).toBe('weird')
    wrapper.unmount()
  })

  it('没有复盘记录时不渲染（计划卡不留空行）', () => {
    const wrapper = mount(PlanReviewLine, { props: { review: null } })
    expect(wrapper.find('.review-line').exists()).toBe(false)
    wrapper.unmount()
  })

  it('缺少建议动作时只渲染摘要，不出现空白动作位', () => {
    const wrapper = mount(PlanReviewLine, { props: { review: review({ suggested_action: '' }) } })
    expect(wrapper.find('.rv-action').exists()).toBe(false)
    expect(wrapper.text()).toContain('最近复盘')
    wrapper.unmount()
  })
})
