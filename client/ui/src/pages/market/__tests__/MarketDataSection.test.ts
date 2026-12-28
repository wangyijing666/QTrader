import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import MarketDataSection from '../MarketDataSection.vue'
import FundFlowPanel from '@/components/market/FundFlowPanel.vue'
import DisclosureList from '@/components/common/DisclosureList.vue'
import FeedCoverageList from '@/components/common/FeedCoverageList.vue'
import { getDisclosures, getFastNews, getIndexBasis, getMarketAuction, getMarketFundFlows } from '@/api/market'

vi.mock('@/api/market', () => ({
  getDisclosures: vi.fn(), getFastNews: vi.fn(), getIndexBasis: vi.fn(),
  getMarketAuction: vi.fn(), getMarketFundFlows: vi.fn(),
}))

const checkedAt = '2026-11-26T15:01:30+08:00'

describe('行情新增数据入口', () => {
  beforeEach(() => vi.resetAllMocks())

  it('空数据可打开快讯、显示各来源覆盖并重新查询', async () => {
    vi.mocked(getFastNews).mockResolvedValue({ code: 200, data: {
      items: [], coverage: [{ source: 'cls', status: 'partial', checked_at: checkedAt }],
    } })
    const page = mount(MarketDataSection)
    expect(getFastNews).not.toHaveBeenCalled()
    await page.get('button[aria-pressed="false"]').trigger('click')
    await flushPromises()
    expect(page.text()).toContain('财联社 · 部分覆盖')
    expect(page.text()).toContain('暂无已收录市场快讯')
    await page.get('section[aria-label="市场快讯"] button').trigger('click')
    expect(getFastNews).toHaveBeenCalledTimes(2)
    page.unmount()
  })

  it('竞价只展示已核验状态，按选定交易日回查', async () => {
    vi.mocked(getMarketAuction).mockResolvedValue({ code: 200, data: {
      trade_date: '2026-11-26', source: 'qmt_shared', status: 'field_verification_pending',
      checked_at: checkedAt, items: [], scope: ['600519.SH'], coverage: [], samples: [],
    } })
    const page = mount(MarketDataSection)
    await page.findAll('nav button')[1].trigger('click')
    await flushPromises()
    expect(page.text()).toContain('竞价字段待盘前核验')
    expect(page.find('table').exists()).toBe(false)
    await page.get('input[type=date]').setValue('2026-11-25')
    await flushPromises()
    expect(getMarketAuction).toHaveBeenLastCalledWith('2026-11-25')
    page.unmount()
  })

  it('竞价持仓范围未核实时明确提示，同一选项连点合并，返回错日时拒绝展示', async () => {
    vi.mocked(getMarketAuction).mockResolvedValue({ code: 200, data: {
      trade_date: '2026-11-26', source: 'qmt_shared', status: 'partial',
      checked_at: checkedAt, items: [], scope: ['600519.SH'], samples: [],
      coverage: [{ source: 'qmt_shared', status: 'partial', checked_at: checkedAt, reason: 'auction_positions_unavailable' }],
    } })
    const page = mount(MarketDataSection)
    const tab = page.findAll('nav button')[1]
    await tab.trigger('click')
    await tab.trigger('click')
    await flushPromises()
    expect(getMarketAuction).toHaveBeenCalledTimes(1)
    expect(page.text()).toContain('持仓范围未核实')
    await page.get('input[type=date]').setValue('2026-11-25')
    await flushPromises()
    expect(page.text()).toContain('竞价日期与查询不符')
    expect(page.text()).not.toContain('600519.SH')
    page.unmount()
  })

  it('变更合约后不展示上一份基差，迟到的报价也不能覆盖新输入', async () => {
    let resolve!: (value: any) => void
    vi.mocked(getIndexBasis).mockReturnValueOnce(new Promise(r => { resolve = r }))
    const page = mount(MarketDataSection)
    await page.findAll('nav button')[3].trigger('click')
    const input = page.get('input')
    await input.setValue('IF2612')
    await page.get('form').trigger('submit')
    await input.setValue('IF2701')
    resolve({ code: 200, data: { contract: 'IF2612', basis: 23.50, spot: null, future: null } })
    await flushPromises()
    expect(page.text()).not.toContain('23.50')
    expect(page.get('button[type=submit]').attributes('disabled')).toBeUndefined()
    page.unmount()
  })

  it('用明确 IF 合约查询，源时间错配时显示真实腿报价和原因', async () => {
    vi.mocked(getIndexBasis).mockResolvedValue({ code: 200, data: {
      contract: 'IF2612', spot_code: '000300.SH', checked_at: checkedAt, status: 'missing',
      reason: 'spot_minute_mismatch', basis: null, spot: null,
      future: { stock_code: 'IF2612', source: 'sina', price: 3849.8, as_of: '2026-11-26T15:00:00+08:00' },
    } })
    const page = mount(MarketDataSection)
    await page.findAll('nav button')[3].trigger('click')
    await page.get('input').setValue('if2612')
    await page.get('form').trigger('submit')
    await flushPromises()
    expect(getIndexBasis).toHaveBeenCalledWith('IF2612')
    expect(page.text()).toContain('期货与指数缺少同一分钟的有效记录')
    expect(page.text()).toContain('3849.8 点 · 新浪财经')
    page.unmount()
  })

  it('个股资金流保留源分钟、有效零及缺失', async () => {
    vi.mocked(getMarketFundFlows).mockResolvedValue({ code: 200, data: {
      source: 'eastmoney', unit: 'CNY', status: 'partial', trade_date: '2026-11-26',
      checked_at: checkedAt, classification: null, covered_from: null, covered_to: null,
      items: [{ stock_code: '600519.SH', name: '贵州茅台', as_of: checkedAt, main_cny: 0, small_cny: null }],
    } })
    const page = mount(FundFlowPanel, { props: { code: '600519.SH' } })
    await flushPromises()
    const cells = page.findAll('tbody td')
    expect(cells[1].text()).toBe('0')
    expect(cells[2].text()).toBe('缺失')
    expect(page.text()).toContain('人民币元')
    await page.get('button').trigger('click')
    expect(getMarketFundFlows).toHaveBeenLastCalledWith('600519.SH')
    page.unmount()
  })

  it('公告保留日期精度及同一原文，覆盖组件能处理空数组', async () => {
    vi.mocked(getDisclosures).mockResolvedValue({ code: 200, data: {
      items: [{ id: 'one', title: '公告样本', date: '2026-11-26', published_at: null, received_at: checkedAt,
        url: 'https://www.sse.com.cn/disclosure/one.pdf', sources: ['sse', 'cninfo'] }],
      coverage: [],
    } })
    const page = mount(DisclosureList, { props: { code: '600519.SH' } })
    await flushPromises()
    expect(page.get('time').text()).toBe('2026-11-26')
    expect(page.get('a').attributes('href')).toContain('one.pdf')
    expect(page.text()).toContain('上交所、巨潮资讯')
    expect(page.getComponent(FeedCoverageList).find('ul').exists()).toBe(false)
    await page.get('button').trigger('click')
    expect(getDisclosures).toHaveBeenCalledTimes(2)
    page.unmount()
  })
})
