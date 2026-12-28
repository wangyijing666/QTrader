/**
 * ClarifyCard 组件测试
 *
 * 覆盖候选展示、按澄清标识续接、旧卡点选及空候选等交互。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'

import ClarifyCard from '../ClarifyCard.vue'

const CLARIFY = {
  question: '你想了解哪方面？',
  options: [
    { label: '大盘走势', command: '看一下今天大盘和板块' },
    { label: '我的持仓', command: '分析我的持仓表现' },
  ],
  allow_free_input: true,
}

describe('ClarifyCard', () => {
  it('仅将答复发给指定的待澄清项', async () => {
    const wrapper = mount(ClarifyCard, {
      props: { clarify: { ...CLARIFY, id: 'request-1', task_question: '查股票报价', options: [] } },
    })
    await wrapper.get('input').setValue(' 600519 ')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.text()).toContain('查股票报价')
    expect(wrapper.emitted('reply')).toEqual([['600519', 'request-1']])
    expect(wrapper.emitted('select')).toBeUndefined()
  })

  it('点选候选对象继续指定的问题', async () => {
    const options = [
      { label: '科创50指数', command: '科创50指数' },
      { label: '上证50指数', command: '上证50指数' },
    ]
    const wrapper = mount(ClarifyCard, {
      props: { clarify: { ...CLARIFY, id: 'request-2', task_question: '它本周涨了多少？', options } },
    })

    await wrapper.get('.cl-options button').trigger('click')

    expect(wrapper.emitted('reply')).toEqual([['科创50指数', 'request-2']])
    expect(wrapper.emitted('select')).toBeUndefined()
    expect(wrapper.find('form input').exists()).toBe(true)
  })

  it('渲染问题与全部候选方向', () => {
    const wrapper = mount(ClarifyCard, { props: { clarify: CLARIFY } })

    expect(wrapper.text()).toContain('你想了解哪方面？')
    const buttons = wrapper.findAll('.cl-option')
    expect(buttons).toHaveLength(2)
    expect(buttons[0].text()).toBe('大盘走势')
    expect(buttons[1].text()).toBe('我的持仓')
  })

  it('标出模型推测，允许点选或输入自己的意思', async () => {
    const clarify = { ...CLARIFY, id: 'intent-1', model_suggested: true }
    const wrapper = mount(ClarifyCard, { props: { clarify } })
    const choices = wrapper.get('[role="group"][aria-label="你可能想问"]')
    expect(choices.text()).toContain('你可能想问')
    const input = wrapper.get('input')
    expect(input.attributes('placeholder')).toBe('也可以用自己的话说明')
    await choices.findAll('button')[0].trigger('click')
    expect(wrapper.emitted('reply')).toEqual([['看一下今天大盘和板块', 'intent-1']])
    await input.setValue('我想看上证指数')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('reply')?.[1]).toEqual(['我想看上证指数', 'intent-1'])
  })

  it('点击候选 emit select 并原样透传 command', async () => {
    const wrapper = mount(ClarifyCard, { props: { clarify: CLARIFY } })

    await wrapper.findAll('.cl-option')[1].trigger('click')

    expect(wrapper.emitted('select')).toBeTruthy()
    expect(wrapper.emitted('select')![0]).toEqual(['分析我的持仓表现'])
  })

  it('点击后按钮禁用，重复点击不再 emit', async () => {
    const wrapper = mount(ClarifyCard, { props: { clarify: CLARIFY } })
    const first = wrapper.findAll('.cl-option')[0]

    await first.trigger('click')
    await first.trigger('click')

    expect(wrapper.emitted('select')).toHaveLength(1)
    expect(wrapper.findAll('.cl-option')[0].attributes('disabled')).toBeDefined()
  })

  it('disabled 时不响应点击', async () => {
    const wrapper = mount(ClarifyCard, {
      props: { clarify: CLARIFY, disabled: true },
    })

    await wrapper.findAll('.cl-option')[0].trigger('click')

    expect(wrapper.emitted('select')).toBeFalsy()
  })

  it('空候选列表不崩溃，只展示问题', () => {
    const wrapper = mount(ClarifyCard, {
      props: { clarify: { ...CLARIFY, options: [] } },
    })

    expect(wrapper.text()).toContain('你想了解哪方面？')
    expect(wrapper.findAll('.cl-option')).toHaveLength(0)
  })

  it('allow_free_input=false 时不显示自由输入提示', () => {
    const wrapper = mount(ClarifyCard, {
      props: { clarify: { ...CLARIFY, allow_free_input: false } },
    })

    expect(wrapper.text()).not.toContain('直接在下方输入框描述')
  })
})
