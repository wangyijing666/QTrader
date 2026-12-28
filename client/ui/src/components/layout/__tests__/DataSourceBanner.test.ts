/**
 * DataSourceBanner 组件测试（Spec 104、111）
 *
 * 三类最低标准（见 `spec/governance (治理)/前端测试治理SPEC.md`）：
 *  1. 渲染不报错
 *  2. 空数据 / 异常数据不崩
 *  3. 关键行为：degraded 才显示、恢复正常后隐藏、后端不可达时不误报
 *
 * 注意：文件名必须是 `*.test.ts` —— `client/ui/vitest.config.ts:15` 的 include 只收
 * `*.test.ts`/`*.test.tsx`，写成 `*.spec.ts` 会被静默跳过（假绿）。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const getHealth = vi.fn()

vi.mock('@/api/system', () => ({
  getHealth: (...args: unknown[]) => getHealth(...args),
}))

import DataSourceBanner from '../DataSourceBanner.vue'

const PUBLIC_MARKET_NOTICE = '公开行情请查看各页面标注的来源和时间'

function healthOf(degraded: boolean, reason = 'qmt_shared 未连接', disabled = false) {
  return {
    status: 'ok',
    python: '3.11.0',
    data_source: {
      source: 'qmt_shared', connected: !degraded, disabled,
      degraded, reason, checked_at: '00:31:02',
    },
  }
}

describe('DataSourceBanner', () => {
  beforeEach(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
    vi.useFakeTimers()
    getHealth.mockReset()
  })

  afterEach(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('数据源正常时不渲染横幅', async () => {
    getHealth.mockResolvedValue(healthOf(false))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(false)
    wrapper.unmount()
  })

  it('断连时说明 QMT 依赖功能的限制，并引导查看公开行情的来源', async () => {
    getHealth.mockResolvedValue(healthOf(true))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()

    const banner = wrapper.find('.data-source-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('QMT 未连接')
    expect(banner.text()).toContain('账户、持仓与实时行业排行暂不可用')
    expect(banner.text()).toContain(PUBLIC_MARKET_NOTICE)
    expect(banner.text()).toContain('qmt_shared 未连接')
    expect(banner.attributes('role')).toBe('status')
    wrapper.unmount()
  })

  it('手动停用时显示停用文案，不提示启动 QMT', async () => {
    getHealth.mockResolvedValue(healthOf(true, 'QMT 已手动停用', true))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()

    const text = wrapper.find('.data-source-banner').text()
    expect(text).toContain('QMT 已手动停用')
    expect(text).toContain(PUBLIC_MARKET_NOTICE)
    expect(text).not.toContain('QMT 未连接')
    wrapper.unmount()
  })

  // ── 空数据 / 异常数据边界（不得崩、不得误报） ──

  it('data_source 为 undefined 时不崩且不误报', async () => {
    getHealth.mockResolvedValue({ status: 'ok', python: '3.11.0' } as never)
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(false)
    wrapper.unmount()
  })

  it('响应为 null 时不崩', async () => {
    getHealth.mockResolvedValue(null as never)
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(false)
    wrapper.unmount()
  })

  it('reason 缺失时仍显示横幅（只隐藏原因行）', async () => {
    getHealth.mockResolvedValue(healthOf(true, ''))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(true)
    expect(wrapper.find('.banner-reason').exists()).toBe(false)
    wrapper.unmount()
  })

  it('后端不可达时不显示横幅（避免把「服务挂了」误报成「QMT 没启动」）', async () => {
    getHealth.mockRejectedValue(new Error('network'))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(false)
    wrapper.unmount()
  })

  // ── 轮询与恢复 ──

  it('按 60s 轮询，恢复后横幅消失', async () => {
    getHealth.mockResolvedValue(healthOf(true))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(true)

    getHealth.mockResolvedValue(healthOf(false))
    await vi.advanceTimersByTimeAsync(60000)
    await flushPromises()
    expect(wrapper.find('.data-source-banner').exists()).toBe(false)
    wrapper.unmount()
  })

  it('页面隐藏时暂停轮询，恢复可见后立即刷新', async () => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
    getHealth.mockResolvedValue(healthOf(true))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    const callsAfterMount = getHealth.mock.calls.length

    await vi.advanceTimersByTimeAsync(120000)
    expect(getHealth.mock.calls.length).toBe(callsAfterMount)

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(getHealth.mock.calls.length).toBe(callsAfterMount + 1)
    wrapper.unmount()
  })
  it('卸载后停止轮询（不泄漏定时器）', async () => {
    getHealth.mockResolvedValue(healthOf(true))
    const wrapper = mount(DataSourceBanner)
    await flushPromises()
    const callsAfterMount = getHealth.mock.calls.length

    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(120000)
    expect(getHealth.mock.calls.length).toBe(callsAfterMount)
  })
})
