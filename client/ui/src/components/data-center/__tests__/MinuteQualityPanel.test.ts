import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import MinuteQualityPanel from '../MinuteQualityPanel.vue'
import { getMinuteQuality } from '@/api/market'

vi.mock('@/api/market', () => ({ getMinuteQuality: vi.fn() }))

describe('分时质量看板', () => {
  beforeEach(() => vi.clearAllMocks())

  it('区分价格点、完整分钟和逐源缺口', async () => {
    const price = { expected: 3, valid: 2, coverage: 2 / 3, missing: ['0932'], latest: '0933' }
    const ohlcv = { ...price, valid: 1 }
    vi.mocked(getMinuteQuality).mockResolvedValue({
      code: 200,
      data: { reports: [{
        code: '399001.SZ', trade_date: '2026-11-26', status: 'available',
        quote: { source: 'qmt_shared', status: 'live' },
        suspended_minutes: 1,
        sources: { qmt_shared: { price, ohlcv, status: 'available', opening_price: 112,
          after_close_points: [{ minute: '1501', price: 118 }] } },
        merged: { price, ohlcv },
      }] },
    })
    const page = mount(MinuteQualityPanel)
    await flushPromises()
    expect(page.text()).toContain('399001.SZ')
    expect(page.text()).toContain('2 / 3')
    expect(page.text()).toContain('1 / 3')
    expect(page.text()).toContain('09:32')
    expect(page.text()).toContain('已剔除 1 个完整停牌分钟')
    expect(page.text()).toContain('开盘基准 09:30 · 112')
    expect(page.findAll('summary').map(summary => summary.text())).toContain('盘后 1 条')
    expect(page.text()).toContain('15:01 118')
    await page.get('button').trigger('click')
    expect(getMinuteQuality).toHaveBeenCalledTimes(2)
  })

  it('空结果显示暂无核验数据', async () => {
    vi.mocked(getMinuteQuality).mockResolvedValue({ code: 200, data: { reports: [] } })
    const page = mount(MinuteQualityPanel)
    await flushPromises()
    expect(page.text()).toContain('暂无核验数据')
  })
})
