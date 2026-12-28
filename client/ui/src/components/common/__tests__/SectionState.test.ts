/**
 * SectionState 组件测试（P2-5 三态统一）
 *
 * 覆盖四态：loading / empty / error / 正常（插槽），以及优先级、
 * 自定义文案与「5 个 market Section 已统一改用」的守卫。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import SectionState from '../SectionState.vue'

function mountState(props: Record<string, unknown> = {}, slot = '<div class="content">内容</div>') {
  return mount(SectionState, { props, slots: { default: slot } })
}

describe('SectionState 四态', () => {
  it('正常态：渲染默认插槽，无状态块', () => {
    const wrapper = mountState({ loading: false, empty: false, error: '' })
    expect(wrapper.find('.content').exists()).toBe(true)
    expect(wrapper.find('.state-loading').exists()).toBe(false)
    expect(wrapper.find('.section-empty').exists()).toBe(false)
    expect(wrapper.find('.state-error').exists()).toBe(false)
  })

  it('loading 态：默认与自定义加载文案', () => {
    const def = mountState({ loading: true })
    expect(def.find('.state-loading').text()).toBe('加载中...')
    expect(def.find('.content').exists()).toBe(false)

    const custom = mountState({ loading: true, loadingText: '扫描全市场计算情绪指标...' })
    expect(custom.find('.state-loading').text()).toBe('扫描全市场计算情绪指标...')
  })

  it('empty 态：默认「暂无数据」与自定义文案（数据为 null 不再空白）', () => {
    const def = mountState({ empty: true })
    expect(def.find('.section-empty').text()).toBe('暂无数据')
    expect(def.find('.content').exists()).toBe(false)

    const custom = mountState({ empty: true, emptyText: '暂无大盘概览数据' })
    expect(custom.find('.section-empty').text()).toBe('暂无大盘概览数据')
  })

  it('error 态：展示错误信息并带 role="alert"', () => {
    const wrapper = mountState({ error: '网络错误' })
    const err = wrapper.find('.state-error')
    expect(err.exists()).toBe(true)
    expect(err.text()).toBe('网络错误')
    expect(err.attributes('role')).toBe('alert')
    expect(wrapper.find('.content').exists()).toBe(false)
  })

  it('优先级：error > loading > empty > 插槽', () => {
    const all = mountState({ error: '出错', loading: true, empty: true })
    expect(all.find('.state-error').exists()).toBe(true)
    expect(all.find('.state-loading').exists()).toBe(false)
    expect(all.find('.section-empty').exists()).toBe(false)

    const loadEmpty = mountState({ loading: true, empty: true })
    expect(loadEmpty.find('.state-loading').exists()).toBe(true)
    expect(loadEmpty.find('.section-empty').exists()).toBe(false)
  })

  it('error 为空字符串时不进入错误态（errorText 仅作默认值语义）', () => {
    const wrapper = mountState({ error: '', empty: false })
    expect(wrapper.find('.state-error').exists()).toBe(false)
    expect(wrapper.find('.content').exists()).toBe(true)
  })

  it('插槽缺省时正常态渲染为空（父级仍可只用状态区）', () => {
    const wrapper = mount(SectionState, { props: { loading: false, empty: false } })
    expect(wrapper.text()).toBe('')
  })
})

describe('market Section 三态已统一', () => {
  const here = dirname(fileURLToPath(import.meta.url))
  const marketDir = resolve(here, '..', '..', '..', 'pages', 'market')
  const files = ['OverviewSection.vue', 'SentimentSection.vue', 'MarketEnvSection.vue', 'CalendarSection.vue', 'LimitUpDownSection.vue']
  const read = (f: string) => readFileSync(join(marketDir, f), 'utf-8')

  it.each(files)('%s 引入并使用 SectionState', (file) => {
    const src = read(file)
    expect(src).toMatch(/import SectionState from '@\/components\/common\/SectionState\.vue'/)
    expect(src).toContain('<SectionState')
  })

  it.each(['OverviewSection.vue', 'SentimentSection.vue'])(
    '%s 数据为 null 时给出空态文案（不再只有 v-if 造成整块空白）',
    (file) => {
      const src = read(file)
      expect(src).toMatch(/:empty="!/)
      expect(src).toMatch(/empty-text="暂无/)
    },
  )

  it('5 个 Section 均不再各自实现 .state-loading 样式', () => {
    for (const file of files) {
      expect(read(file)).not.toContain('.state-loading {')
    }
  })

  it('插槽内容不使用裸 <template>（Vue 会渲染成真实 <template> 元素，内容在浏览器中不显示）', () => {
    for (const file of files) {
      const src = read(file)
      expect(src).not.toMatch(/<SectionState[\s\S]{0,400}?>\s*<template>\s*\n/)
    }
  })
})
