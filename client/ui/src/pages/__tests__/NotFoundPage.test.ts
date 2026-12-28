/**
 * NotFoundPage + catch-all 路由测试（六轮审查 P3：未知路径内容区空白）
 *
 * 断言要点：
 *   1. 渲染 404 文案与返回首页按钮
 *   2. 点击按钮跳转首页
 *   3. 路由表含 catch-all：未知路径解析到 not-found（而不是无匹配导致空白）
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'

const push = vi.fn()
// 部分 mock：保留 createRouter/createWebHistory 供 router/index.ts 使用，只替换 useRouter
vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vue-router')>()),
  useRouter: () => ({ push }),
}))

import NotFoundPage from '../NotFoundPage.vue'
import router from '@/router'

describe('NotFoundPage', () => {
  beforeEach(() => {
    push.mockClear()
  })

  it('渲染 404 提示与返回首页按钮', () => {
    const wrapper = mount(NotFoundPage)
    expect(wrapper.text()).toContain('404')
    expect(wrapper.text()).toContain('页面不存在')
    const btn = wrapper.find('.nf-back')
    expect(btn.exists()).toBe(true)
    expect(btn.text()).toContain('返回首页')
    wrapper.unmount()
  })

  it('点击返回首页跳转 /', async () => {
    const wrapper = mount(NotFoundPage)
    await wrapper.find('.nf-back').trigger('click')
    expect(push).toHaveBeenCalledWith('/')
    wrapper.unmount()
  })

  it('未知路径由 catch-all 路由匹配到 not-found', () => {
    const resolved = router.resolve('/this-route-does-not-exist')
    expect(resolved.name).toBe('not-found')
    expect(resolved.meta.title).toBe('页面不存在')

    // 深层未知路径同样兜底
    expect(router.resolve('/foo/bar/baz').name).toBe('not-found')
    // 已知路径不受影响
    expect(router.resolve('/market').name).toBe('market')
  })
})
