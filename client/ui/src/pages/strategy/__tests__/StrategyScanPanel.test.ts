import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import StrategyScanPanel from '../StrategyScanPanel.vue'
import { getScannableStrategies, scanStrategy } from '@/api/strategies'

vi.mock('@/api/strategies', () => ({
  getScannableStrategies: vi.fn(),
  scanStrategy: vi.fn(),
}))

const mockSupported = vi.mocked(getScannableStrategies)
const mockScan = vi.mocked(scanStrategy)

function mountPanel(key = 'golden-pit') {
  return mount(StrategyScanPanel, {
    props: { strategyKey: key },
    global: { stubs: { RouterLink: { template: '<a class="stub-link"><slot /></a>' } } },
  })
}

describe('StrategyScanPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockSupported.mockResolvedValue({ code: 200, data: ['golden-pit'] } as never)
  })

  it('支持的策略：渲染回看天数与开始选股按钮', async () => {
    const w = mountPanel()
    await flushPromises()
    expect(w.find('.scan-btn').exists()).toBe(true)
    expect(w.find('.scan-input').exists()).toBe(true)
    expect(w.find('.scan-unsupported').exists()).toBe(false)
  })

  it('不支持的策略：显示提示且不给扫描按钮', async () => {
    const w = mountPanel('ma-crossover')
    await flushPromises()
    expect(w.find('.scan-unsupported').exists()).toBe(true)
    expect(w.find('.scan-btn').exists()).toBe(false)
  })

  it('支持列表接口失败：降级为「暂未支持」而非崩溃', async () => {
    mockSupported.mockRejectedValue(new Error('boom'))
    const w = mountPanel()
    await flushPromises()
    expect(w.find('.scan-unsupported').exists()).toBe(true)
    expect(w.text()).toContain('暂未支持')
  })

  it('扫描结果为空：提示近 N 日无买入信号', async () => {
    mockScan.mockResolvedValue({
      code: 200, data: { hits: [], scanned: 6910, hit_count: 0, elapsed_ms: 16000 },
    } as never)
    const w = mountPanel()
    await flushPromises()
    await w.find('.scan-btn').trigger('click')
    await flushPromises()
    expect(w.find('.scan-empty').text()).toContain('无买入信号')
    expect(w.find('.scan-table').exists()).toBe(false)
  })

  it('有命中：渲染表格行与汇总（日期格式化）', async () => {
    mockScan.mockResolvedValue({
      code: 200,
      data: {
        hits: [{
          code: '000001.SZ', name: '平安银行', date: '20260924',
          signal: 'buy', reason: '收盘 10.50 上穿 MA20 10.20', price: 10.5,
        }],
        scanned: 6910, hit_count: 1, elapsed_ms: 16000,
      },
    } as never)
    const w = mountPanel()
    await flushPromises()
    await w.find('.scan-btn').trigger('click')
    await flushPromises()
    const rows = w.findAll('.scan-table tbody tr')
    expect(rows).toHaveLength(1)
    expect(rows[0].text()).toContain('000001.SZ')
    expect(rows[0].text()).toContain('平安银行')
    expect(rows[0].text()).toContain('2026-09-24')
    expect(w.find('.scan-summary').text()).toContain('6910')
  })

  it('名称为空时用占位符而不是 undefined', async () => {
    mockScan.mockResolvedValue({
      code: 200,
      data: {
        hits: [{
          code: '688027.SH', name: '', date: '20260924',
          signal: 'buy', reason: '上穿 MA20', price: 364.0,
        }],
        scanned: 6910, hit_count: 1, elapsed_ms: 16000,
      },
    } as never)
    const w = mountPanel()
    await flushPromises()
    await w.find('.scan-btn').trigger('click')
    await flushPromises()
    expect(w.find('.scan-table tbody tr').text()).toContain('-')
    expect(w.text()).not.toContain('undefined')
  })

  it('扫描失败：显示错误信息而非崩溃', async () => {
    mockScan.mockRejectedValue(new Error('后端超时'))
    const w = mountPanel()
    await flushPromises()
    await w.find('.scan-btn').trigger('click')
    await flushPromises()
    expect(w.find('.scan-error').text()).toContain('后端超时')
  })

  it('切换策略时清空上一次结果', async () => {
    mockScan.mockResolvedValue({
      code: 200,
      data: {
        hits: [{
          code: '000001.SZ', name: '平安银行', date: '20260924',
          signal: 'buy', reason: '上穿 MA20', price: 10.5,
        }],
        scanned: 100, hit_count: 1, elapsed_ms: 900,
      },
    } as never)
    const w = mountPanel()
    await flushPromises()
    await w.find('.scan-btn').trigger('click')
    await flushPromises()
    expect(w.find('.scan-table').exists()).toBe(true)

    await w.setProps({ strategyKey: 'golden-pit-2' })
    await flushPromises()
    expect(w.find('.scan-table').exists()).toBe(false)
  })
})
