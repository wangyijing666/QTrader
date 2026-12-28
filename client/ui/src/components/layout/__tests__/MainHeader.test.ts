/**
 * MainHeader 顶栏搜索测试（六轮审查 P1-7：后缀推断与后端统一）
 *
 * 断言要点：
 *   1. 渲染不报错 + 空输入不跳转（边界）
 *   2. 6 位代码按后端同表推断后缀：沪 600519 → .SH / 深 000001 → .SZ / 北交所 920001 → .BJ
 *   3. 已带后缀的输入原样大写，非代码输入（名称）不跳转
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const push = vi.fn()
vi.mock('vue-router', () => ({
  useRouter: () => ({ push }),
}))
vi.mock('@/api/market', () => ({
  searchStocks: vi.fn().mockResolvedValue({ code: 200, data: [] }),
}))
vi.mock('@/api/notifications', () => ({
  getUnreadCount: vi.fn().mockResolvedValue({ code: 200, data: { count: 0 } }),
}))

import MainHeader from '../MainHeader.vue'
import { searchStocks } from '@/api/market'

async function searchWith(value: string) {
  const wrapper = mount(MainHeader, { props: { title: '持仓' } })
  const input = wrapper.find('.stock-search input')
  await input.setValue(value)
  await input.trigger('keyup.enter')
  await flushPromises()
  wrapper.unmount()
}

describe('MainHeader 搜索代码规范化', () => {
  beforeEach(() => {
    push.mockClear()
  })

  afterEach(() => {
    vi.clearAllMocks()
  })

  it('渲染标题且不报错', () => {
    const wrapper = mount(MainHeader, { props: { title: '行情' } })
    expect(wrapper.find('h1.header-title').text()).toBe('行情')
    expect(wrapper.find('.stock-search input').attributes('aria-label')).toBe('搜索股票或指数')
    expect(wrapper.find('.search-btn').attributes('aria-label')).toBe('搜索股票或指数')
    wrapper.unmount()
  })

  it('空输入不跳转', async () => {
    await searchWith('')
    expect(push).not.toHaveBeenCalled()
  })

  it('沪市 6 位代码补 .SH', async () => {
    await searchWith('600519')
    expect(push).toHaveBeenCalledWith('/stock/600519.SH')
  })

  it('深市 6 位代码补 .SZ（修复前被误判为 .SH）', async () => {
    await searchWith('000001')
    expect(push).toHaveBeenCalledWith('/stock/000001.SZ')
  })

  it('创业板/科创板上交所/北交所前缀分别推断', async () => {
    push.mockClear()
    await searchWith('300750')
    expect(push).toHaveBeenLastCalledWith('/stock/300750.SZ')
    await searchWith('688111')
    expect(push).toHaveBeenLastCalledWith('/stock/688111.SH')
    await searchWith('920001')
    expect(push).toHaveBeenLastCalledWith('/stock/920001.BJ')
    await searchWith('830799')
    expect(push).toHaveBeenLastCalledWith('/stock/830799.BJ')
  })

  it('已带后缀的输入原样大写', async () => {
    await searchWith('000001.sz')
    expect(push).toHaveBeenCalledWith('/stock/000001.SZ')
  })

  it('列出同号指数与股票，并按选择跳转', async () => {
    vi.mocked(searchStocks).mockResolvedValueOnce({ code: 200, data: [
      { code: '000001.SH', name: '上证指数', kind: 'index' },
      { code: '000001.SZ', name: '平安银行' },
    ] })
    const wrapper = mount(MainHeader, { props: { title: '行情' } })
    await wrapper.get('input').setValue('000001')
    await vi.waitFor(() => expect(wrapper.findAll('.search-dropdown button')).toHaveLength(2))
    expect(searchStocks).toHaveBeenCalledWith('000001', 10, true)
    expect(wrapper.get('.search-dropdown').text()).toContain('平安银行')
    await wrapper.get('.search-dropdown button').trigger('click')
    expect(push).toHaveBeenCalledWith('/stock/000001.SH')
    wrapper.unmount()
  })

  it('键盘可选择同号指数并直接回车，不能又按股票前缀跳转', async () => {
    vi.mocked(searchStocks).mockResolvedValueOnce({ code: 200, data: [
      { code: '000001.SH', name: '上证指数', kind: 'index' },
      { code: '000001.SZ', name: '平安银行' },
    ] })
    const w = mount(MainHeader, { props: { title: '个股详情' } })
    const input = w.get('input')
    await input.setValue('000001')
    await vi.waitFor(() => expect(w.findAll('.search-dropdown button')).toHaveLength(2))
    await input.trigger('keydown.down')
    expect(input.attributes('aria-activedescendant')).toBe(w.get('[aria-selected=true]').attributes('id'))
    await input.trigger('keyup.enter')
    expect(push.mock.calls).toEqual([['/stock/000001.SH']])
    expect(w.find('.search-dropdown').exists()).toBe(false)
    w.unmount()
  })

  it('没有匹配和断网都向用户解释，退出搜索后迟到的请求不能跳转', async () => {
    const w = mount(MainHeader, { props: { title: '行情' } })
    const input = w.get('input')
    await input.setValue('不存在的指数')
    await input.trigger('keyup.enter')
    await flushPromises()
    expect(w.get('[role=status]').text()).toContain('未找到')
    vi.mocked(searchStocks).mockRejectedValueOnce(new Error('请求失败'))
    await input.trigger('keyup.enter')
    await flushPromises()
    expect(w.get('[role=status]').text()).toContain('查询失败')
    let resolve!: (value: any) => void
    vi.mocked(searchStocks).mockReturnValueOnce(new Promise(r => { resolve = r }))
    await input.setValue('上证指数')
    await input.trigger('keyup.enter')
    await input.trigger('keydown.esc')
    resolve({ code: 200, data: [{ code: '000001.SH', name: '上证指数' }] })
    await flushPromises()
    expect(push).not.toHaveBeenCalled()
    expect(w.find('.search-dropdown').exists()).toBe(false)
    w.unmount()
  })

  it('输入指数全名立即回车也能打开详情', async () => {
    vi.mocked(searchStocks).mockResolvedValueOnce({ code: 200, data: [
      { code: '000001.SH', name: '上证指数', kind: 'index' },
    ] })
    await searchWith('上证指数')
    expect(push).toHaveBeenCalledWith('/stock/000001.SH')
  })

  it('非股票代码输入（名称）不跳转，避免空白详情页', async () => {
    await searchWith('贵州茅台')
    expect(push).not.toHaveBeenCalled()
  })
})
