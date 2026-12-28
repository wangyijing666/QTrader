import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { getStockAuction, type StockAuctionData } from '@/api/market'
import OpeningAuctionChart from '../OpeningAuctionChart.vue'

const plot = vi.hoisted(() => ({ setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn() }))
vi.mock('echarts', () => ({ init: vi.fn(() => plot) }))
vi.mock('@/api/market', () => ({ getStockAuction: vi.fn() }))

const observed: StockAuctionData = {
  code: '600519.SH', trade_date: '2026-11-27', source: 'qmt_shared', status: 'available',
  points: [{ source_at: '2026-11-27T09:24:51+08:00', price: 1475 }],
  opening_match: { source_at: '2026-11-27T09:25:00+08:00', price: 1469.99 },
  refresh_after_seconds: null,
}

describe('开盘竞价分区', () => {
  afterEach(() => {
    vi.clearAllMocks()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('独立画出盘前参考价格和撮合结果，提供实际时点的数据表', async () => {
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
    vi.mocked(getStockAuction).mockResolvedValue({ code: 200, data: observed })
    const view = mount(OpeningAuctionChart, { props: { code: observed.code } })
    await flushPromises()

    expect(getStockAuction).toHaveBeenCalledWith(observed.code)
    expect(view.text()).toContain('2026-11-27')
    expect(view.text()).toContain('国金 QMT')
    expect(view.get('summary').text()).toContain('竞价记录')
    expect(view.get('table').text()).toContain('09:24:51')
    expect(view.get('table').text()).toContain('09:25:00')
    const options = plot.setOption.mock.lastCall?.[0]
    expect(options.series).toEqual([
      expect.objectContaining({ name: '盘前参考价', type: 'line', data: [[591, 1475]] }),
      expect.objectContaining({ name: '开盘撮合价', type: 'scatter', data: [[600, 1469.99]] }),
    ])
    view.unmount()
    expect(plot.dispose).toHaveBeenCalledOnce()
  })

  it('空记录显示状态，后台计划的刷新在组件卸载后取消', async () => {
    vi.useFakeTimers()
    vi.mocked(getStockAuction).mockResolvedValue({ code: 200, data: {
      ...observed, status: 'waiting', points: [], opening_match: null, refresh_after_seconds: 10,
    } })
    const view = mount(OpeningAuctionChart, { props: { code: observed.code } })
    await flushPromises()
    expect(view.text()).toContain('等待有效竞价数据')
    expect(plot.setOption).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(10000)
    expect(getStockAuction).toHaveBeenCalledTimes(2)

    view.unmount()
    await vi.advanceTimersByTimeAsync(10000)
    expect(getStockAuction).toHaveBeenCalledTimes(2)
  })
})
