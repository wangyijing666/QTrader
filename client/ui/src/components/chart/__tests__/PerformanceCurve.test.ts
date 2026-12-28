import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import PerformanceCurve from '../PerformanceCurve.vue'

describe('PerformanceCurve', () => {
  it('两个以上净值点渲染曲线和区间收益', () => {
    const w = mount(PerformanceCurve, {
      props: {
        label: '实盘账户',
        points: [
          { snap_date: '2026-11-01', total_asset: 100, nav_index: 1 },
          { snap_date: '2026-11-02', total_asset: 102, nav_index: 1.02 },
          { snap_date: '2026-11-03', total_asset: 101, nav_index: 1.01 },
        ],
      },
    })
    expect(w.find('svg').exists()).toBe(true)
    expect(w.find('polyline').attributes('points')).toBeTruthy()
    expect(w.text()).toContain('+1.00%')
  })

  it('净值点不足时显示空态', () => {
    const w = mount(PerformanceCurve, {
      props: { label: '策略回测', points: [] },
    })
    expect(w.find('svg').exists()).toBe(false)
    expect(w.text()).toContain('净值点不足 2 个')
  })
})
