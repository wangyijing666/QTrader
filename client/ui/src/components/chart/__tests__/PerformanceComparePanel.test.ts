import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import PerformanceComparePanel from '../PerformanceComparePanel.vue'
import type { PerformanceCompare } from '@/api/performance'

function compare(overrides: Partial<PerformanceCompare> = {}): PerformanceCompare {
  return {
    days: 90,
    aligned_days: 2,
    real: {
      source: 'real', days: 90, points: 2, start: '2026-11-01', end: '2026-11-02',
      return_pct: 1.2, aligned_return_pct: 1.2,
      nav: [
        { snap_date: '2026-11-01', total_asset: 100, nav_index: 1 },
        { snap_date: '2026-11-02', total_asset: 101.2, nav_index: 1.012 },
      ],
    },
    backtest: {
      source: 'backtest', days: 90, points: 2, start: '2026-11-01', end: '2026-11-02',
      return_pct: 2.2, aligned_return_pct: 2.2,
      nav: [
        { snap_date: '2026-11-01', total_asset: 100, nav_index: 1 },
        { snap_date: '2026-11-02', total_asset: 102.2, nav_index: 1.022 },
      ],
    },
    divergence_pct: -1,
    ...overrides,
  }
}

describe('PerformanceComparePanel', () => {
  it('展示实盘与回测曲线及差异', () => {
    const w = mount(PerformanceComparePanel, {
      props: { compare: compare(), loading: false, snapshotLoading: false, canSnapshot: true },
    })
    expect(w.findAllComponents({ name: 'PerformanceCurve' })).toHaveLength(2)
    expect(w.text()).toContain('共同日期 2 天')
    expect(w.text()).toContain('差异 -1.00 个百分点')
  })

  it('没有快照时显示记录引导，点击按钮上抛事件', async () => {
    const w = mount(PerformanceComparePanel, {
      props: {
        compare: compare({
          aligned_days: 0,
          real: { source: 'real', days: 90, points: 0, start: null, end: null, return_pct: null, nav: [] },
          backtest: { source: 'backtest', days: 90, points: 0, start: null, end: null, return_pct: null, nav: [] },
          error: undefined,
        }),
        loading: false,
        snapshotLoading: false,
        canSnapshot: true,
      },
    })
    expect(w.text()).toContain('还没有净值快照')
    await w.find('.snapshot-btn').trigger('click')
    expect(w.emitted('snapshot')).toBeTruthy()
  })

  it('loading 与 notice 可见，快照按钮记录中禁用', () => {
    const w = mount(PerformanceComparePanel, {
      props: {
        compare: compare(), loading: false, snapshotLoading: true,
        canSnapshot: true, notice: '已记录 2 条净值快照',
      },
    })
    expect(w.text()).toContain('已记录 2 条净值快照')
    expect(w.find('.snapshot-btn').attributes('disabled')).toBeDefined()
    expect(w.find('.snapshot-btn').text()).toContain('记录中')
  })
})
