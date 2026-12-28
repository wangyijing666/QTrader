import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import StatCard from '../StatCard.vue'

describe('StatCard', () => {
  it('直接显示中文说明并与卡片关联', () => {
    const description = '约 95% 的工具调用在此时长内完成。'
    const wrapper = mount(StatCard, {
      props: { title: '工具执行耗时（P95）', subtitle: '全部', description, value: '0.480', unit: '秒' },
    })
    expect(wrapper.find('.stat-card-title').text()).toBe('工具执行耗时（P95）')
    expect(wrapper.find('.stat-card-subtitle').text()).toBe('全部')
    const help = wrapper.get('.stat-card-description')
    expect(help.text()).toBe(description)
    expect(help.isVisible()).toBe(true)
    expect(wrapper.attributes('aria-describedby')).toBe(help.attributes('id'))
    expect(wrapper.find('.stat-card-value').text()).toContain('0.480')
    expect(wrapper.find('.stat-card-unit').text()).toBe('秒')
    wrapper.unmount()
  })

  it('错误态只显示加载失败，不渲染数值', () => {
    const wrapper = mount(StatCard, {
      props: { title: '工具 P95', value: '0.480', error: true },
    })
    expect(wrapper.find('.stat-card-error').text()).toBe('加载失败')
    expect(wrapper.find('.stat-card-value').exists()).toBe(false)
    expect(wrapper.find('.stat-card-description').exists()).toBe(false)
    wrapper.unmount()
  })

  it('默认插槽与 footer 插槽均可渲染', () => {
    const wrapper = mount(StatCard, {
      props: { title: 'Token' },
      slots: { default: '<div class="body-slot">body</div>', footer: '<div class="foot-slot">foot</div>' },
    })
    expect(wrapper.find('.body-slot').text()).toBe('body')
    expect(wrapper.find('.foot-slot').text()).toBe('foot')
    wrapper.unmount()
  })
})
