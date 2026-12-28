import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { loadStockClose, loadWatchClose, type DailyFactor, type StockClose, type WatchClose } from '@/api/closeFactors'
import StockFactorDiagnosis from '../impact/StockFactorDiagnosis.vue'
import WatchFactorChanges from '../impact/WatchFactorChanges.vue'

vi.mock('@/api/closeFactors', async (original) => ({
  ...(await original<typeof import('@/api/closeFactors')>()), loadStockClose: vi.fn(), loadWatchClose: vi.fn(),
}))
const head = { trade_date: '2026-12-04', previous_date: '2026-12-03', input_version: 'a'.repeat(64),
  previous_version: 'b'.repeat(64), industry_version: '117.3-r176', published_at: '2026-12-06T18:00:00',
  qfq_version: 'tdx', formula_version: 'v1', stock_count: 110 }
const factor: DailyFactor = { key: 'momentum_63d', name: '63 日动量', unit: 'ratio', raw: .1, percentile: 70,
  previous_raw: .08, previous_percentile: 60, delta: 10, peer_count: 19, formula: '收盘价比值减一',
  window_days: 64, window_start: '2026-09-01', reason: null }
const stock: StockClose = { ...head, status: 'ready', code: '600519.SH', name: '贵州茅台', industry: '白酒Ⅱ',
  industry_size: 20, bar_count: 130, focus: ['momentum_63d', 'reversal_5d'], factors: [
    factor, { ...factor, key: 'reversal_5d', name: '5 日反转', raw: .02 },
  ] }
const change = { code: stock.code, name: stock.name, industry: '白酒Ⅱ', key: factor.key, factor_name: factor.name,
  unit: 'ratio', raw: .1, previous_raw: .08, percentile: 70, previous_percentile: 60, delta: 10,
  peer_count: 19, previous_peer_count: 18, momentum_declining: false, momentum_path: null }
const watch: WatchClose = { ...head, status: 'ready', total: 6, compared_count: 6, earlier_date: null, gaps: [],
  rows: [change, ...Array.from({ length: 5 }, (_, i) => ({ ...change, code: '60000' + i + '.SH' }))] }
const stubs = { RouterLink: RouterLinkStub }
beforeEach(() => vi.resetAllMocks())

describe('个股诊断', () => {
  it('读指定输入版本，展开原值、两期行业位置及窗口', async () => {
    vi.mocked(loadStockClose).mockResolvedValue({ code: 200, data: stock })
    const page = mount(StockFactorDiagnosis, { props: { code: stock.code, date: head.trade_date,
      version: head.input_version, factor: factor.key } })
    await flushPromises()
    expect(loadStockClose).toHaveBeenCalledWith(stock.code, head.trade_date, head.input_version)
    expect(page.text()).toContain('中期上涨，近期回调')
    expect(page.get('details').element.open).toBe(true)
    expect(page.get('tbody').text()).toContain('收盘价比值减一')
    expect(page.get('tbody').text()).toContain('2026-09-01')
    expect(page.text()).toContain(head.input_version)
    page.unmount()
  })
  it('切换证券后忽略较晚返回的旧结果，缺档显示具体日期', async () => {
    let finish!: (response: { code: number; data: StockClose }) => void
    vi.mocked(loadStockClose).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
      .mockResolvedValueOnce({ code: 200, data: { status: 'pending', trade_date: head.trade_date, reason: '尚未归档' } })
    const page = mount(StockFactorDiagnosis, { props: { code: stock.code } })
    await page.setProps({ code: '000001.SZ' })
    finish({ code: 200, data: stock })
    await flushPromises()
    expect(page.text()).toContain('尚未归档')
    expect(page.text()).not.toContain('白酒Ⅱ')
    page.unmount()
  })
})

describe('自选股变化', () => {
  it('先显示五只，展开其余并用同版链接查看证券证据', async () => {
    vi.mocked(loadWatchClose).mockResolvedValue({ code: 200, data: watch })
    const page = mount(WatchFactorChanges, { props: { codes: watch.rows.map((r) => r.code) }, global: { stubs } })
    await flushPromises()
    expect(page.findAll('tbody tr')).toHaveLength(5)
    await page.get('button[aria-expanded]').trigger('click')
    expect(page.findAll('tbody tr')).toHaveLength(6)
    expect(page.findAllComponents(RouterLinkStub)[0].props('to')).toEqual({
      path: '/stock/600519.SH', query: { factor: factor.key, factor_date: head.trade_date, factor_version: head.input_version },
      hash: '#stock-factors',
    })
    page.unmount()
  })
  it('空自选不查询，加入股票后失败可重试', async () => {
    vi.mocked(loadWatchClose).mockRejectedValueOnce(new Error('读取中断'))
      .mockResolvedValueOnce({ code: 200, data: { ...watch, rows: [], compared_count: 0, previous_version: null } })
    const page = mount(WatchFactorChanges, { props: { codes: [] }, global: { stubs } })
    expect(loadWatchClose).not.toHaveBeenCalled()
    await page.setProps({ codes: [stock.code] })
    await flushPromises()
    expect(page.get('[role=alert]').text()).toContain('读取中断')
    await page.get('button').trigger('click')
    await flushPromises()
    expect(page.text()).toContain('前一交易日')
    page.unmount()
  })
})
