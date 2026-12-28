import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'

const chart = vi.hoisted(() => ({
  setOption: vi.fn(),
  clear: vi.fn(),
  dispose: vi.fn(),
}))

vi.mock('echarts', () => ({ init: () => chart }))

import TrendChart from '../TrendChart.vue'

describe('TrendChart', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('空数据只显示占位，不初始化图表', () => {
    const wrapper = mount(TrendChart, { props: { points: [] } })
    expect(wrapper.find('.trend-empty').text()).toBe('当前窗口暂无数据')
    expect(wrapper.find('.trend-canvas').exists()).toBe(false)
    expect(chart.setOption).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('有数据时初始化图表并写入序列', async () => {
    const wrapper = mount(TrendChart, {
      props: {
        points: [
          { ts: 1, ts_iso: '2026-10-20 09:30:00', count: 2, sum: 2, p95: null },
          { ts: 2, ts_iso: '2026-10-20 09:35:00', count: 3, sum: 3, p95: null },
        ],
        valueKey: 'count',
        unit: ' 次',
      },
    })
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.trend-canvas').exists()).toBe(true)
    expect(chart.setOption).toHaveBeenCalled()
    const option = chart.setOption.mock.calls[0][0]
    expect(option.series[0].data).toEqual([2, 3])
    wrapper.unmount()
    expect(chart.dispose).toHaveBeenCalled()
  })
})
