/** LogsPage 渲染、轮询与容量边界测试。 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const fetchLogs = vi.fn()

vi.mock('@/api/logs', () => ({
  fetchLogs: (...args: unknown[]) => fetchLogs(...args),
}))

import LogsPage from '../LogsPage.vue'

describe('LogsPage', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    fetchLogs.mockReset()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.clearAllMocks()
  })

  it('渲染并加载日志增量', async () => {
    fetchLogs.mockResolvedValue({
      lines: ['2026-11-03 | ERROR | demo'],
      next: 1,
      total: 1,
    })
    const wrapper = mount(LogsPage)
    await flushPromises()

    expect(wrapper.find('.logs-line').text()).toContain('ERROR')
    expect(wrapper.find('.logs-footer').text()).toContain('已加载 1 行')
    wrapper.unmount()
  })

  it('每 5 秒轮询一次', async () => {
    fetchLogs.mockResolvedValue({ lines: [], next: 0, total: 0 })
    const wrapper = mount(LogsPage)
    await flushPromises()
    const initialCalls = fetchLogs.mock.calls.length

    await vi.advanceTimersByTimeAsync(4999)
    expect(fetchLogs.mock.calls.length).toBe(initialCalls)
    await vi.advanceTimersByTimeAsync(1)
    await flushPromises()
    expect(fetchLogs.mock.calls.length).toBe(initialCalls + 1)
    wrapper.unmount()
  })

  it('可见日志最多保留 2000 行，避免 DOM 无限增长', async () => {
    const first = Array.from({ length: 1200 }, (_, i) => `first-${i}`)
    const second = Array.from({ length: 1200 }, (_, i) => `second-${i}`)
    fetchLogs
      .mockResolvedValueOnce({ lines: first, next: 1200, total: 1200 })
      .mockResolvedValueOnce({ lines: second, next: 2400, total: 2400 })

    const wrapper = mount(LogsPage)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()

    expect(wrapper.find('.logs-footer').text()).toContain('已加载 2000 行')
    wrapper.unmount()
  })

  it('筛选执行标识时重新读取，暂停刷新期间不拉取下一页', async () => {
    fetchLogs.mockResolvedValue({ lines: ['INFO | 执行证据已终结 trace=abc'], next: 1, total: 1 })
    const wrapper = mount(LogsPage)
    await flushPromises()
    const buttons = () => wrapper.findAll('button')
    await buttons().find((button) => button.text() === '暂停')!.trigger('click')
    const initial = fetchLogs.mock.calls.length
    await vi.advanceTimersByTimeAsync(5000)
    expect(fetchLogs).toHaveBeenCalledTimes(initial)

    const keyword = wrapper.get('input[aria-label="搜索日志关键字"]')
    await keyword.setValue('trace=a')
    await keyword.setValue('trace=abc')
    await vi.advanceTimersByTimeAsync(299)
    expect(fetchLogs).toHaveBeenCalledTimes(initial)
    await vi.advanceTimersByTimeAsync(1)
    await flushPromises()
    expect(fetchLogs).toHaveBeenLastCalledWith({ after: undefined, level: '', keyword: 'trace=abc', limit: 500 })
    expect(wrapper.get('.logs-line').text()).toContain('trace=abc')

    await buttons().find((button) => button.text() === '清屏')!.trigger('click')
    expect(wrapper.text()).toContain('暂无日志')
    await wrapper.get('input[type="checkbox"]').setValue(false)
    await buttons().find((button) => button.text() === '恢复')!.trigger('click')
    await vi.advanceTimersByTimeAsync(5000)
    expect(fetchLogs).toHaveBeenLastCalledWith({ after: 1, level: '', keyword: 'trace=abc', limit: 500 })
    wrapper.unmount()
  })
})
