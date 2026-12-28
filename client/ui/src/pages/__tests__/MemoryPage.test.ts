/**
 * MemoryPage 组件测试（spec 43 §3.6）
 *
 * 关键约束：
 * 1. 空数据不崩：`items: []` 与 `data: null` 都渲染空态；
 * 2. 删除必须二次确认，取消时不得调 API；
 * 3. 页面只读 + 删除，不提供编辑入口。
 *
 * 命名必须是 `*.test.ts`（vitest.config.ts 的 include 只收 `.test.ts`）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  getKnowledge: vi.fn(),
  searchKnowledge: vi.fn(),
  deleteKnowledge: vi.fn(),
  archiveMemory: vi.fn(),
}))

vi.mock('@/api/memory', () => ({
  getKnowledge: mocks.getKnowledge,
  searchKnowledge: mocks.searchKnowledge,
  deleteKnowledge: mocks.deleteKnowledge,
  archiveMemory: mocks.archiveMemory,
}))

import MemoryPage from '../MemoryPage.vue'

const ITEM = {
  id: 1,
  kind: 'rule' as const,
  content: '单只股票不超过总仓位 20%',
  stock_code: '600519.SH',
  tags: '仓位,风控',
  source: 'manual',
  source_session: '',
  created_at: '2026-10-19 10:00:00',
}

function listPayload(items = [ITEM]) {
  return { total: items.length, page: 1, page_size: 20, items }
}

async function mountPage() {
  const wrapper = mount(MemoryPage)
  await flushPromises()
  return wrapper
}

describe('MemoryPage', () => {
  beforeEach(() => {
    mocks.getKnowledge.mockReset()
    mocks.searchKnowledge.mockReset()
    mocks.deleteKnowledge.mockReset()
    mocks.archiveMemory.mockReset()
    mocks.getKnowledge.mockResolvedValue(listPayload())
    mocks.searchKnowledge.mockResolvedValue([])
    mocks.deleteKnowledge.mockResolvedValue(undefined)
    mocks.archiveMemory.mockResolvedValue({ archived: 1, embedded: 1 })
  })

  it('渲染列表：内容 / 类型徽标 / 股票 / 来源', async () => {
    const wrapper = await mountPage()
    const items = wrapper.findAll('.memory-item')
    expect(items).toHaveLength(1)
    expect(items[0].text()).toContain('单只股票不超过总仓位 20%')
    expect(items[0].text()).toContain('规则')
    expect(items[0].text()).toContain('600519.SH')
    expect(items[0].text()).toContain('manual')
    wrapper.unmount()
  })

  it('空数据渲染空态，不崩', async () => {
    mocks.getKnowledge.mockResolvedValue(listPayload([]))
    const wrapper = await mountPage()
    expect(wrapper.find('.memory-empty').exists()).toBe(true)
    expect(wrapper.findAll('.memory-item')).toHaveLength(0)
    wrapper.unmount()
  })

  it('data 为 null 时仍渲染空态，不抛异常', async () => {
    mocks.getKnowledge.mockResolvedValue(null)
    const wrapper = await mountPage()
    expect(wrapper.find('.memory-empty').exists()).toBe(true)
    wrapper.unmount()
  })

  it('切换类型触发带 kind 的重新加载', async () => {
    const wrapper = await mountPage()
    await wrapper.find('select.memory-kind').setValue('lesson')
    await flushPromises()
    expect(mocks.getKnowledge).toHaveBeenLastCalledWith(
      expect.objectContaining({ kind: 'lesson', page: 1 }),
    )
    wrapper.unmount()
  })

  it('关键词搜索走 /search，而不是分页接口', async () => {
    const wrapper = await mountPage()
    await wrapper.find('input.memory-search').setValue('仓位')
    await wrapper.find('button.memory-search-btn').trigger('click')
    await flushPromises()
    expect(mocks.searchKnowledge).toHaveBeenCalledWith('仓位', 50)
    wrapper.unmount()
  })

  it('删除需二次确认；确认后调用 API 并刷新', async () => {
    const confirmSpy = vi.fn().mockReturnValue(true)
    vi.stubGlobal('confirm', confirmSpy)
    const wrapper = await mountPage()
    await wrapper.find('.memory-delete').trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalled()
    expect(mocks.deleteKnowledge).toHaveBeenCalledWith(1)
    expect(mocks.getKnowledge).toHaveBeenCalledTimes(2) // 初次 + 删除后刷新
    vi.unstubAllGlobals()
    wrapper.unmount()
  })

  it('取消确认时不删除', async () => {
    const confirmSpy = vi.fn().mockReturnValue(false)
    vi.stubGlobal('confirm', confirmSpy)
    const wrapper = await mountPage()
    await wrapper.find('.memory-delete').trigger('click')
    await flushPromises()

    expect(mocks.deleteKnowledge).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
    wrapper.unmount()
  })

  it('加载失败显示错误态', async () => {
    mocks.getKnowledge.mockRejectedValue(new Error('boom'))
    const wrapper = await mountPage()
    expect(wrapper.find('.memory-error').text()).toContain('加载失败')
    wrapper.unmount()
  })

  it('归档按钮触发归档并刷新', async () => {
    const wrapper = await mountPage()
    await wrapper.find('button.memory-archive').trigger('click')
    await flushPromises()

    expect(mocks.archiveMemory).toHaveBeenCalledWith(5)
    expect(wrapper.find('.memory-notice').text()).toContain('归档完成')
    expect(mocks.getKnowledge).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('不提供编辑入口（只读 + 删除）', async () => {
    const wrapper = await mountPage()
    const text = wrapper.text()
    expect(text).not.toContain('编辑')
    expect(wrapper.find('input.memory-content').exists()).toBe(false)
    wrapper.unmount()
  })
})
