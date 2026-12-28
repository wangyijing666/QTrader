import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import KlineOperationProgress from '../KlineOperationProgress.vue'

const props = { label: '日线导入进度', message: '正在写入日线及校验记录…' }

describe('日线操作进度', () => {
  it('仅按已提交记录显示写入数量和百分比，响应后续进度', async () => {
    const wrapper = mount(KlineOperationProgress, { props: { ...props, writeProgress: { processed: 500, total: 2000 } } })
    expect(wrapper.text()).toContain('本阶段已写入 500 / 2,000 条 · 25%')
    expect(wrapper.get('progress').attributes()).toMatchObject({ value: '500', max: '2000', 'aria-label': props.label })
    await wrapper.setProps({ writeProgress: { processed: 2000, total: 2000 } })
    expect(wrapper.text()).toContain('本阶段已写入 2,000 / 2,000 条 · 100%')
    wrapper.unmount()
  })

  it('从零开始写入时显示真实的零进度', () => {
    const wrapper = mount(KlineOperationProgress, { props: { ...props, writeProgress: { processed: 0, total: 2000 } } })
    expect(wrapper.get('progress').attributes('value')).toBe('0')
    expect(wrapper.text()).toContain('本阶段已写入 0 / 2,000 条 · 0%')
    wrapper.unmount()
  })

  it.each([null, undefined, { processed: 0, total: 0 }])('未取得可计数的写入总量 %s 时不生成百分比', writeProgress => {
    const wrapper = mount(KlineOperationProgress, { props: { ...props, writeProgress } })
    expect(wrapper.get('progress').attributes('value')).toBeUndefined()
    expect(wrapper.text()).not.toContain('%')
    expect(wrapper.get('[role="status"]').text()).toBe(props.message)
    wrapper.unmount()
  })

  it('文件处理继续使用文件单位，不将文件数标成写入记录', () => {
    const wrapper = mount(KlineOperationProgress, { props: { ...props, fileProgress: { processed: 4600, total: 13160 } } })
    expect(wrapper.text()).toContain('已处理 4,600 / 13,160 个文件')
    expect(wrapper.text()).not.toContain('本阶段已写入')
    wrapper.unmount()
  })
})
