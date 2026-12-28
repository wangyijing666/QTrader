import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import MetricInfo from '../MetricInfo.vue'

describe('MetricInfo', () => {
  it('渲染说明按钮与 tooltip 文本', () => {
    const wrapper = mount(MetricInfo, {
      props: { text: 'P95 表示 95% 的请求快于该值', label: 'P95' },
    })
    const button = wrapper.find('.metric-info-btn')
    expect(button.exists()).toBe(true)
    expect(button.attributes('aria-label')).toBe('P95说明')
    const tip = wrapper.find('[role="tooltip"]')
    expect(tip.exists()).toBe(true)
    expect(tip.text()).toContain('95%')
    expect(button.attributes('aria-describedby')).toBe(tip.attributes('id'))
    wrapper.unmount()
  })

  it('说明在视口内定位，按 Escape 可收起并可再次打开', async () => {
    const wrapper = mount(MetricInfo, { props: { text: '说明' } })
    const button = wrapper.get('.metric-info-btn')
    const tip = wrapper.get('[role="tooltip"]')
    expect(tip.attributes('hidden')).toBeDefined()
    await button.trigger('focus')
    expect(tip.attributes('hidden')).toBeUndefined()
    expect(parseFloat((tip.element as HTMLElement).style.left)).toBeGreaterThanOrEqual(8)
    await button.trigger('keydown', { key: 'Escape' })
    expect(tip.attributes('hidden')).toBeDefined()
    await button.trigger('mouseenter')
    expect(tip.attributes('hidden')).toBeUndefined()
    wrapper.unmount()
  })

  it('键盘 focus 不报错（可聚焦按钮）', async () => {
    const wrapper = mount(MetricInfo, { props: { text: '说明' } })
    await wrapper.find('.metric-info-btn').trigger('focus')
    expect(wrapper.find('[role="tooltip"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
