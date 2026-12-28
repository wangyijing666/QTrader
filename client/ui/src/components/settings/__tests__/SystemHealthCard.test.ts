/**
 * SystemHealthCard 测试（53-SPEC 系统体检卡片）
 *
 * 覆盖：渲染 / 空数据 / 请求失败 / overall 与逐项状态映射 / 汇总 chips /
 * detail 展示 / 刷新交互。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const getSystemHealth = vi.fn()
vi.mock('@/api/system', () => ({
  getSystemHealth: (...a: any[]) => getSystemHealth(...a),
}))

import SystemHealthCard from '../SystemHealthCard.vue'

function report(over: Record<string, any> = {}) {
  return {
    checked_at: '2026-09-23 20:30:00',
    overall: 'warn',
    summary: { ok: 2, warn: 1, error: 0, unknown: 0 },
    items: [
      { item: 'mysql', label: 'MySQL 连接', status: 'ok', value: '94ms', detail: null },
      { item: 'qmt', label: 'QMT 行情桥接', status: 'ok', value: '已连接 188ms', detail: null },
      {
        item: 'data', label: '采集数据新鲜度', status: 'warn', value: '应采集至 2026-09-23',
        detail: '5 项滞后: news, financial, macro, report, calendar',
      },
    ],
    ...over,
  }
}

describe('SystemHealthCard', () => {
  beforeEach(() => getSystemHealth.mockReset())

  it('渲染体检项与 overall', async () => {
    getSystemHealth.mockResolvedValue({ code: 200, data: report() })
    const w = mount(SystemHealthCard)
    await flushPromises()
    expect(w.findAll('.sh-item')).toHaveLength(3)
    expect(w.find('.sh-overall').text()).toBe('注意')     // overall=warn
    expect(w.text()).toContain('MySQL 连接')
    expect(w.text()).toContain('94ms')
    expect(w.text()).toContain('2026-09-23 20:30:00')
    expect(w.text()).toContain('5 项滞后')
    w.unmount()
  })

  it('状态映射：ok/warn/error/unknown 全部有中文文案', async () => {
    getSystemHealth.mockResolvedValue({
      code: 200,
      data: report({
        overall: 'error',
        summary: { ok: 0, warn: 0, error: 1, unknown: 1 },
        items: [
          { item: 'a', label: 'A', status: 'error', value: 'x', detail: 'down' },
          { item: 'b', label: 'B', status: 'unknown', value: null, detail: null },
        ],
      }),
    })
    const w = mount(SystemHealthCard)
    await flushPromises()
    const badges = w.findAll('.sh-badge').map((b) => b.text())
    expect(badges).toEqual(['异常', '未知'])
    expect(w.find('.sh-overall').text()).toBe('异常')
    w.unmount()
  })

  it('汇总 chips 只显示非零项', async () => {
    getSystemHealth.mockResolvedValue({ code: 200, data: report() })
    const w = mount(SystemHealthCard)
    await flushPromises()
    const chips = w.findAll('.sh-chip').map((c) => c.text())
    expect(chips).toEqual(['正常 2', '注意 1'])
    w.unmount()
  })

  it('data 为空时不崩溃', async () => {
    getSystemHealth.mockResolvedValue({ code: 200, data: null })
    const w = mount(SystemHealthCard)
    await flushPromises()
    expect(w.find('.sh-empty').exists()).toBe(true)
    expect(w.find('.sh-list').exists()).toBe(false)
    w.unmount()
  })

  it('items 为空数组时不崩溃', async () => {
    getSystemHealth.mockResolvedValue({
      code: 200, data: report({ items: [], summary: {}, overall: 'ok' }),
    })
    const w = mount(SystemHealthCard)
    await flushPromises()
    expect(w.find('.sh-empty').text()).toContain('暂无体检项')
    w.unmount()
  })

  it('请求失败显示错误且不崩溃', async () => {
    // 让错误发生在组件 try 块内部（读取响应属性时抛出），而不是从 mock 调用本身
    // 抛出——后者会被 Vitest 归属为该测试的失败对象（实测），即使组件已正确处理。
    getSystemHealth.mockResolvedValue({ code: 200, data: report() })
    const w = mount(SystemHealthCard)
    await flushPromises()

    getSystemHealth.mockImplementation(() => ({
      code: 500,
      get data(): never {
        throw new Error('网络异常')
      },
    }) as any)
    await (w.vm as any).load()
    await flushPromises()

    expect(w.find('.sh-err').text()).toContain('加载失败')
    expect(w.find('.sh-err').text()).toContain('网络异常')
    expect(w.find('.sh-list').exists()).toBe(false)
    expect(w.find('.sh-empty').exists()).toBe(false)
    w.unmount()
  })

  it('点击重新体检会再次请求', async () => {
    getSystemHealth.mockResolvedValue({ code: 200, data: report() })
    const w = mount(SystemHealthCard)
    await flushPromises()
    expect(getSystemHealth).toHaveBeenCalledTimes(1)
    await w.find('.sh-refresh').trigger('click')
    await flushPromises()
    expect(getSystemHealth).toHaveBeenCalledTimes(2)
    w.unmount()
  })
})
