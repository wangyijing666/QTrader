/**
 * Sidebar 键盘可达性测试（P2-5 无障碍）
 *
 * 背景：导航项原为可点击的 `<div class="menu-item">`，纯键盘用户无法 Tab 进入任何页面。
 * 现改为原生 `<button type="button">`（隐式 tabindex=0，Enter/Space 由浏览器原生激活）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'

const push = vi.fn()
let routeName = 'holdings'
vi.mock('vue-router', () => ({
  useRouter: () => ({ push }),
  useRoute: () => ({ name: routeName }),
}))

import Sidebar from '../Sidebar.vue'

describe('Sidebar 导航无障碍', () => {
  beforeEach(() => {
    push.mockClear()
    routeName = 'holdings'
    vi.stubEnv('VITE_QTRADER_GRAFANA_URL', undefined)
  })

  afterEach(() => {
    vi.unstubAllEnvs()
  })

  it('导航容器是 <nav> 且带 aria-label="主导航"', () => {
    const wrapper = mount(Sidebar)
    const nav = wrapper.find('nav.sidebar-menu')
    expect(nav.exists()).toBe(true)
    expect(nav.attributes('aria-label')).toBe('主导航')
    wrapper.unmount()
  })

  it('收窄窗口后仍能辨识名称相似的导航入口', () => {
    const w = mount(Sidebar)
    for (const item of w.findAll('button.menu-item')) {
      expect(item.attributes('title')).toBe(item.attributes('aria-label'))
    }
    expect(w.get('.ai-btn').attributes('aria-label')).toBe('AI 助手')
    w.unmount()
  })

  it('内部导航项是原生 <button type="button">（Tab 可达 + Enter/Space 可激活）', () => {
    const wrapper = mount(Sidebar)
    const items = wrapper.findAll('button.menu-item')
    const labels = items.map(item => item.text())
    expect(labels).toContain('数据中心')
    expect(labels).not.toContain('定时任务')
    for (const item of items) {
      expect(item.element.tagName).toBe('BUTTON')
      expect(item.attributes('type')).toBe('button')
      // 原生 button 默认 tabindex=0，不应被显式移出 Tab 序列
      expect(item.attributes('tabindex')).toBeUndefined()
      expect(item.attributes('disabled')).toBeUndefined()
    }
    wrapper.unmount()
  })

  it('盘前晨报 / 盘后复盘 均已入侧边栏（spec 54 §2.5 / spec 55 §2.6）', async () => {
    // 背景：晨报此前只有「行情页顶部卡片」、复盘只有「交易计划页卡片底部一行小字」，
    // 用户反馈「只在定时任务里看到能触发，看不见展示」→ 两者各自升为侧边栏独立页。
    const wrapper = mount(Sidebar)
    const labels = wrapper.findAll('.menu-item').map(i => i.text())
    expect(labels).toContain('盘前晨报')
    expect(labels).toContain('盘后复盘')
    // 位置：紧跟在「交易计划」之后（同一组日常操作入口）
    const plansIdx = labels.indexOf('交易计划')
    expect(labels[plansIdx + 1]).toBe('盘前晨报')
    expect(labels[plansIdx + 2]).toBe('盘后复盘')

    const items = wrapper.findAll('.menu-item')
    await items[plansIdx + 1].trigger('click')
    await items[plansIdx + 2].trigger('click')
    expect(push.mock.calls.map(c => c[0])).toEqual(['/brief', '/review'])
    wrapper.unmount()
  })

  it('Tab 焦点落点：导航项均在文档 Tab 序列内，且点击/键盘激活走同一 navigate 路径', async () => {
    const wrapper = mount(Sidebar, { attachTo: document.body })
    const first = wrapper.findAll('.menu-item')[0]
    ;(first.element as HTMLElement).focus()
    // happy-dom 下 activeElement 可为 body（未实现完整焦点模型），故仅断言可聚焦属性 + 元素类型
    expect((first.element as HTMLElement).tabIndex).toBe(0)

    // 激活（鼠标点击 == 浏览器对 button 上 Enter/Space 的合成 click）→ 导航
    await first.trigger('click')
    expect(push).toHaveBeenCalledWith('/')
    wrapper.unmount()
  })

  it('点击各导航项跳转对应路由（Enter 激活与 click 等价）', async () => {
    const wrapper = mount(Sidebar)
    const items = wrapper.findAll('.menu-item')
    const labels = items.map(i => i.text())
    expect(labels).toContain('行情')
    await items[labels.indexOf('行情')].trigger('click')
    await items[labels.indexOf('交易计划')].trigger('click')
    await items[labels.indexOf('设置')].trigger('click')
    await items[labels.indexOf('数据中心')].trigger('click')
    expect(push.mock.calls.map(c => c[0])).toEqual(['/market', '/plans', '/settings', '/data-center'])
    wrapper.unmount()
  })

  it('当前页导航项带 aria-current="page"，其余不带', () => {
    const wrapper = mount(Sidebar)   // route.name = 'holdings'
    const items = wrapper.findAll('.menu-item')
    expect(items[0].classes()).toContain('active')
    expect(items[0].attributes('aria-current')).toBe('page')
    expect(items[1].attributes('aria-current')).toBeUndefined()
    wrapper.unmount()
  })

  it('行情下方的板块轮动进入独立路由并单独高亮', async () => {
    routeName = 'sector-rotation'
    const wrapper = mount(Sidebar)
    const items = wrapper.get('[aria-label="主导航"]').findAll('button.menu-item')
    const index = items.findIndex(item => item.text() === '行情')
    expect(items[index].attributes('aria-current')).toBeUndefined()
    expect(items[index + 1].text()).toBe('板块轮动')
    expect(items[index + 1].attributes('aria-current')).toBe('page')
    await items[index + 1].trigger('click')
    expect(push).toHaveBeenCalledWith('/sector-rotation')
    wrapper.unmount()
  })

  it('AI 助手按钮为 button 且可点击（触发 toggle-ai）', async () => {
    const wrapper = mount(Sidebar)
    const aiBtn = wrapper.find('.ai-btn')
    expect(aiBtn.element.tagName).toBe('BUTTON')
    expect(aiBtn.attributes('aria-expanded')).toBe('false')
    await wrapper.setProps({ aiOpen: true })
    expect(aiBtn.attributes('aria-expanded')).toBe('true')
    await aiBtn.trigger('click')
    expect(wrapper.emitted('toggle-ai')).toBeTruthy()
    wrapper.unmount()
  })

  it('板块轮动下方的影响因子直接进入多因子选股', async () => {
    const wrapper = mount(Sidebar)
    const items = wrapper.findAll('button.menu-item')
    const index = items.findIndex((item) => item.text() === '板块轮动')
    expect(items[index + 1].text()).toBe('影响因子')
    await items[index + 1].trigger('click')
    expect(push).toHaveBeenCalledWith({ name: 'impact-factors', query: { view: 'selection' } })
    wrapper.unmount()
  })

  it('将运行监控和指标看板放在同一观测分组，各自打开对应页面', async () => {
    const wrapper = mount(Sidebar)
    const group = wrapper.get('[role="group"][aria-label="观测"]')
    expect(group.findAll('.menu-item').map(item => item.text())).toEqual(['运行监控', '指标看板'])

    const labels = wrapper.findAll('.menu-item').map(item => item.text())
    const logsIdx = labels.indexOf('日志')
    expect(labels.slice(logsIdx + 1, logsIdx + 4)).toEqual(['运行监控', '指标看板', '设置'])

    const monitorLink = group.get('a.menu-item')
    expect(monitorLink.attributes()).toMatchObject({
      href: 'http://127.0.0.1:3000/',
      target: '_blank',
      rel: 'noopener noreferrer',
      'aria-label': '运行监控（在新标签页打开 Grafana）',
    })
    expect((monitorLink.element as HTMLAnchorElement).tabIndex).toBe(0)
    expect(monitorLink.attributes('aria-current')).toBeUndefined()

    await group.get('button.menu-item').trigger('click')
    expect(push.mock.calls).toEqual([['/observability']])
    wrapper.unmount()
  })

  it('使用配置的 Grafana 地址作为运行监控链接', () => {
    vi.stubEnv('VITE_QTRADER_GRAFANA_URL', 'http://127.0.0.1:3300/')
    const wrapper = mount(Sidebar)
    expect(wrapper.get('[role="group"][aria-label="观测"] a').attributes('href'))
      .toBe('http://127.0.0.1:3300/')
    wrapper.unmount()
  })
})
