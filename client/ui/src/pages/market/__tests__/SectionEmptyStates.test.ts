/**
 * 行情页 5 个 Section 空态行为测试（P2-5 三态统一）
 *
 * 回归目标（修复前的真实缺陷）：OverviewSection / SentimentSection 只有 `v-if`，
 * 接口返回 data=null 时卡片整块空白。现在必须渲染明确空态文案，且不得出现空白卡片。
 * 同时验证有数据时仍渲染正常内容（三态不误伤）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

// ── Mock API：默认全部返回 data=null（空数据） ──
vi.mock('@/api/market', () => ({
  getMarketOverview: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getMarketSentiment: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getSentimentHistory: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getSectorSentiment: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getMarketEnv: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getCalendarEvents: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getLimitUpDown: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getLimitUpDownByDate: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getLimitUpDownDates: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  getBatchIntraday: vi.fn().mockResolvedValue({ code: 200, data: {} }),
  getSectorRankings: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  getSectorPerformance: vi.fn().mockResolvedValue({ code: 200, data: null }),
}))

const routerPush = vi.hoisted(() => vi.fn())
vi.mock('vue-router', () => ({
  useRouter: () => ({ push: routerPush }),
  useRoute: () => ({ name: 'market' }),
}))

import OverviewSection from '../OverviewSection.vue'
import SentimentSection from '../SentimentSection.vue'
import MarketEnvSection from '../MarketEnvSection.vue'
import CalendarSection from '../CalendarSection.vue'
import LimitUpDownSection from '../LimitUpDownSection.vue'
import {
  getMarketOverview, getMarketSentiment, getMarketEnv, getCalendarEvents, getLimitUpDown, getSectorSentiment, getSentimentHistory,
} from '@/api/market'

const sections: Array<[string, any, RegExp]> = [
  ['OverviewSection', OverviewSection, /暂无大盘概览数据/],
  ['SentimentSection', SentimentSection, /暂无市场情绪数据/],
  ['MarketEnvSection', MarketEnvSection, /暂无市场环境数据/],
  ['CalendarSection', CalendarSection, /暂无财经日历数据/],
]

describe('行情页 Section 空数据不再空白（P2-5）', () => {
  let pinia: ReturnType<typeof createPinia>

  beforeEach(() => {
    pinia = createPinia()
    setActivePinia(pinia)
    vi.clearAllMocks()
  })

  it.each(sections)('%s：data=null 时渲染空态文案', async (_name, component, text) => {
    const wrapper = mount(component, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    const empty = wrapper.find('.section-empty')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toMatch(text)
    expect(wrapper.text().trim().length).toBeGreaterThan(0)
    wrapper.unmount()
  })

  it('LimitUpDownSection：data=null 时走错误态（非空白），未加载时为「暂无涨跌停数据」', async () => {
    // 接口返回 data=null → 组件按既有语义置 ludError，三态组件渲染错误块（同样不再是空白）
    const loaded = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (loaded.vm as any).load()
    await flushPromises()
    expect(loaded.find('.state-error').exists()).toBe(true)
    expect(loaded.find('.state-error').text()).toBe('获取涨跌停统计失败')
    expect(loaded.text()).not.toBe('')
    loaded.unmount()

    // 未触发 load（无数据也无错误）→ 空态文案兜底，而不是空白
    const idle = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await flushPromises()
    expect(idle.find('.section-empty').text()).toBe('暂无涨跌停数据')
    idle.unmount()
  })

  it('OverviewSection：有数据时不显示空态，渲染大盘概览内容', async () => {
    vi.mocked(getMarketOverview).mockResolvedValue({
      code: 200,
      data: {
        timestamp: '10:00:00',
        source: 'mysql', as_of: '2026-12-05', stale: true, date_basis: 'snapshot_saved',
        indices: [{ code: '000001.SH', name: '上证指数', last_price: 3000, change: 10, change_pct: 0.33 }],
        breadth: {
          total_stocks: 2, total_etfs: 0,
          stocks: { le_minus5: 0, minus5_minus3: 0, minus3_minus1: 0, minus1_0: 0, flat: 0, '0_1': 1, '1_3': 1, '3_5': 0, ge_5: 0 },
          etfs: { le_minus5: 0, minus5_minus3: 0, minus3_minus1: 0, minus1_0: 0, flat: 0, '0_1': 0, '1_3': 0, '3_5': 0, ge_5: 0 },
        },
      },
    } as any)

    const wrapper = mount(OverviewSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.find('.section-empty').exists()).toBe(false)
    expect(wrapper.find('.overview-body').exists()).toBe(true)
    expect(wrapper.text()).toContain('上证指数')
    expect(wrapper.get('.stale-badge').text()).toContain('保存于 2026-12-05')
    expect(wrapper.get('.overview-ts').text()).toBe('生成 10:00:00')
    wrapper.unmount()
  })

  it('大盘按同一行情日统计，标出未纳入样本，指数支持键盘选择', async () => {
    const stocks = { le_minus5: 0, minus5_minus3: 0, minus3_minus1: 0, minus1_0: 1, flat: 0,
      '0_1': 1, '1_3': 1, '3_5': 0, ge_5: 0 }
    const breadth = { stocks, etfs: stocks, total_stocks: 3, total_etfs: 3 }
    const indices = [{ code: '000001.SH', name: '上证指数', last_price: 3000, change: 0, change_pct: 0 }]
    vi.mocked(getMarketOverview).mockResolvedValueOnce({ code: 200, data: {
      timestamp: '05:24:58', indices, breadth: { ...breadth, stocks: { ...stocks, flat: 2 }, total_stocks: 5 },
      dated: { indices, breadth, as_of: '2026-12-18', date_basis: 'tick_trade_date',
        excluded_count: 3, excluded_reasons: { no_trade: 2, different_date: 1 } },
    } } as any)
    const w = mount(OverviewSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    expect(w.text()).toContain('行情日 2026-12-18')
    expect(w.text()).toContain('生成 05:24:58')
    expect(w.text()).toContain('个股（3）')
    expect(w.text()).toContain('未纳入 3 只')
    expect(w.text()).toContain('无成交 2')
    expect(w.text()).toContain('日期不同 1')
    expect(w.get('.idx-price').classes()).not.toContain('up')
    await w.get('button.index-card').trigger('click')
    expect(routerPush).toHaveBeenCalledWith('/stock/000001.SH')
    w.unmount()
  })

  it('历史快照保留原行情日和家数，同时标明统计口径未核实', async () => {
    const groups = { flat: 1 }
    const breadth = { stocks: groups, etfs: groups, total_stocks: 1, total_etfs: 1 }
    const warning = '历史快照统计口径未核实，涨跌家数不可直接比较。'
    vi.mocked(getMarketOverview).mockResolvedValueOnce({ code: 200, data: {
      timestamp: '10:01:01', indices: [], breadth, as_of: '2026-12-21', date_basis: 'snapshot_saved', stale: true,
      sample_version: 'legacy', sample_warning: warning,
      dated: { indices: [], breadth, as_of: '2026-12-18', date_basis: 'tick_trade_date' },
    } } as any)
    const w = mount(OverviewSection, { global: { plugins: [pinia] } })

    await (w.vm as any).load()

    expect(w.get('.sample-warning').text()).toBe(warning)
    expect(w.text()).toContain('行情日 2026-12-18')
    expect(w.get('.stale-badge').text()).toContain('保存于 2026-12-21')
    expect(w.text()).toContain('个股（1）')
    w.unmount()
  })

  it('同日尚无可用涨跌统计时仍显示排除的原因', async () => {
    vi.mocked(getMarketOverview).mockResolvedValueOnce({ code: 200, data: {
      timestamp: '10:01:01', indices: [], breadth: { total_stocks: 0, total_etfs: 0, stocks: {}, etfs: {} },
      dated: { indices: [], breadth: null, as_of: '2026-12-18', date_basis: 'tick_trade_date',
        excluded_count: 2, excluded_reasons: { missing_quote: 2 } },
    } } as any)
    const w = mount(OverviewSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    expect(w.text()).toContain('缺少同日涨跌分布')
    expect(w.text()).toContain('无报价 2')
    w.unmount()
  })

  it('日历核验不通过时不展示全量原始涨跌分布', async () => {
    vi.mocked(getMarketOverview).mockResolvedValueOnce({ code: 200, data: {
      timestamp: '10:01:01', indices: [], breadth: { total_stocks: 9, total_etfs: 1, stocks: {}, etfs: {} },
      trade_date_warning: '无法核验交易日',
    } } as any)
    const w = mount(OverviewSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    expect(w.text()).not.toContain('个股（9）')
    expect(w.text()).toContain('无法核验交易日')
    w.unmount()
  })

  it('同日样本无有效宽度时不得改用异日统计', async () => {
    vi.mocked(getMarketOverview).mockResolvedValueOnce({ code: 200, data: {
      timestamp: '10:01:01', indices: [], breadth: { total_stocks: 9, total_etfs: 1, stocks: {}, etfs: {} },
      dated: { indices: [], breadth: null, as_of: '2026-12-18', date_basis: 'tick_trade_date' },
    } } as any)
    const w = mount(OverviewSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    expect(w.text()).not.toContain('个股（9）')
    expect(w.get('[role=alert]').text()).toContain('同日')
    w.unmount()
  })

  it.each([
    [OverviewSection, getMarketOverview], [MarketEnvSection, getMarketEnv],
    [SentimentSection, getMarketSentiment], [CalendarSection, getCalendarEvents],
  ] as const)('加载失败显示真实原因，刷新后恢复（%#）', async (component, request) => {
    vi.mocked(request).mockRejectedValueOnce(new Error('行情连接超时'))
      .mockResolvedValueOnce({ code: 200, data: null } as any)
    const w = mount(component as any, { global: { plugins: [pinia] } })
    await w.get('.card-refresh-btn').trigger('click')
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('行情连接超时')
    expect(w.find('.section-empty').exists()).toBe(false)
    await w.get('.card-refresh-btn').trigger('click')
    await flushPromises()
    expect(w.find('[role=alert]').exists()).toBe(false)
    expect(w.find('.section-empty').exists()).toBe(true)
    w.unmount()
  })

  it('MarketEnvSection：样本数为 0 时沿用「数据不足」文案', async () => {
    vi.mocked(getMarketEnv).mockResolvedValue({
      code: 200,
      data: { date: '2026-09-23', label: '过渡市', stock_count: 0, avg_adx: 0, trending_ratio: 0, breakdown: { trend: 0, range: 0, transition: 0 } },
    } as any)

    const wrapper = mount(MarketEnvSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.find('.section-empty').text()).toContain('全市场日K数据不足')
    wrapper.unmount()
  })

  it('CalendarSection：去采集跳转到数据中心', async () => {
    const wrapper = mount(CalendarSection, { global: { plugins: [pinia] } })
    await wrapper.get('.btn-text').trigger('click')
    expect(routerPush).toHaveBeenCalledWith('/data-center?dataset=calendar')
    wrapper.unmount()
  })

  it('CalendarSection：有事件时渲染列表且无空态', async () => {
    vi.mocked(getCalendarEvents).mockResolvedValue({
      code: 200,
      data: [{ event_date: '2026-10-01', event_time: '09:30', country: '中国', title: 'PMI 公布', category: 'pmi', importance: 3, forecast_value: '50', previous_value: '49', actual_value: null }],
    } as any)

    const wrapper = mount(CalendarSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.find('.section-empty').exists()).toBe(false)
    expect(wrapper.findAll('.cal-item').length).toBe(1)
    expect(wrapper.text()).toContain('PMI 公布')
    await wrapper.get('button.cal-item').trigger('click')
    expect(wrapper.get('.cal-detail').text()).toContain('预期 50')
    expect(wrapper.get('.cal-item').attributes('aria-expanded')).toBe('true')
    wrapper.unmount()
  })

  it('大盘环境区分股票样本、非股票和异常数据', async () => {
    vi.mocked(getMarketEnv).mockResolvedValueOnce({ code: 200, data: {
      date: '2026-12-18', label: '震荡市', stock_count: 82, invalid_count: 2,
      excluded_count: 11, universe: '沪深京A股', avg_adx: 19, trending_ratio: 0.2,
      window_start: '2026-09-17', missing_dates: ['2026-12-16'],
      breakdown: { trend: 16, range: 53, transition: 13 },
    } })
    const wrapper = mount(MarketEnvSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    expect(wrapper.text()).toContain('沪深京A股')
    expect(wrapper.text()).toContain('排除 11 只非股票证券')
    expect(wrapper.text()).toContain('2026-09-17')
    expect(wrapper.text()).toContain('缺少 2026-12-16')
    expect(wrapper.text()).not.toContain('多数股票横盘')
    expect(wrapper.text()).toContain('共 2 只')
    wrapper.unmount()
  })

  it('情绪按实际交易日和样本显示，历史曲线从早到晚排列并解释缺数', async () => {
    vi.mocked(getMarketSentiment).mockResolvedValueOnce({ code: 200, data: {
      trade_date: '2026-12-18', as_of: '2026-12-18T09:35:00+08:00', latest_as_of: '2026-12-18T15:00:00+08:00',
      sample_count: 102, amount_missing: 2, total_amount: null, universe: '沪深A股',
      volume_warning: '上证指数日线缺少 2026-12-16。', history_warning: '同日趋势待核验', indicators: {},
    } } as any)
    vi.mocked(getSentimentHistory).mockResolvedValueOnce({ code: 200, data: [
      { recorded_at: '2026-12-21 10:41', composite_score: 80 },
      { recorded_at: '2026-12-18 10:45', composite_score: 70 },
      { recorded_at: '2026-12-18 10:40', composite_score: 40 },
    ] } as any)
    const wrapper = mount(SentimentSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    expect(wrapper.text()).toContain('行情日 2026-12-18')
    expect(wrapper.text()).toContain('沪深A股 102 只')
    expect(wrapper.text()).toContain('缺少 2 只成交额')
    expect(wrapper.text()).toContain('上证指数日线缺少 2026-12-16')
    expect(wrapper.text()).not.toContain('含多日')
    expect(wrapper.text()).toContain('同日趋势待核验')
    expect(wrapper.text()).toContain('12-18 10:45')
    expect(wrapper.findComponent({ name: 'MiniSparkline' }).props('prices')).toEqual([40, 70])
    wrapper.unmount()
  })

  it('LimitUpDownSection：接口正常返回时无错误态，渲染涨跌停网格', async () => {
    vi.mocked(getLimitUpDown).mockResolvedValue({
      code: 200,
      data: {
        is_trading_time: true, ratio: 2, blown_up_count: 1, blown_up_rate: 0.1,
        source: 'mysql', as_of: '2026-12-05', stale: true, date_basis: 'snapshot_saved',
        limit_up: { count: 10, stocks: [] }, limit_down: { count: 5, stocks: [] },
        blown_up: { count: 1, stocks: [] },
      },
    } as any)

    const wrapper = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.find('.state-error').exists()).toBe(false)
    expect(wrapper.find('.limit-grid').exists()).toBe(true)
    expect(wrapper.text()).toContain('涨停')
    expect(wrapper.get('.stale-badge').text()).toContain('保存于 2026-12-05')
    wrapper.unmount()
  })

  it('SentimentSection：有数据时渲染情绪主体（无空态）', async () => {
    vi.mocked(getMarketSentiment).mockResolvedValue({
      code: 200,
      data: {
        timestamp: '10:00:00', composite_score: 62, composite_label: '活跃', trend: '上升',
        total_amount: 1e9, market_breadth: 0.6,
        source: 'mysql', as_of: '2026-12-05', stale: true, date_basis: 'snapshot_saved',
        indicators: { up_down_ratio: { value: 1.5, signal: '偏多', score: 70 } },
      },
    } as any)

    const wrapper = mount(SentimentSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.find('.section-empty').exists()).toBe(false)
    expect(wrapper.find('.sentiment-body').exists()).toBe(true)
    expect(wrapper.text()).toContain('活跃')
    expect(wrapper.get('.stale-badge').text()).toContain('保存于 2026-12-05')
    expect(wrapper.get('.sentiment-ts').text()).toBe('生成 10:00:00')
    wrapper.unmount()
  })

  it('情绪指标沿用真实口径，次级数据失败不抹去主数据', async () => {
    vi.mocked(getMarketSentiment).mockResolvedValueOnce({ code: 200, data: {
      as_of: '2026-12-16', latest_as_of: '2026-12-18', total_amount: 0, market_breadth: 0.5,
      indicators: { up_down_count_ratio: { value: 1.25 }, volume_change: { value: -0.1 } },
    } } as any)
    vi.mocked(getSectorSentiment).mockRejectedValueOnce(new Error('板块连接中断'))
    vi.mocked(getSentimentHistory).mockResolvedValueOnce({ code: 500, message: '走势读取失败', data: [] })
    const w = mount(SentimentSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    expect(w.text()).toContain('涨跌家数比')
    expect(w.text()).toContain('1.25')
    expect(w.text()).toContain('-10%')
    expect(w.get('.hm-value').text()).toBe('0')
    expect(w.text()).toContain('2026-12-16 至 2026-12-18')
    expect(w.text()).toContain('板块连接中断')
    expect(w.text()).toContain('走势读取失败')
    w.unmount()
  })

  it('SentimentSection：接口抛错时不崩溃且不留白，显示真实原因', async () => {
    vi.mocked(getMarketSentiment).mockRejectedValue(new Error('boom'))

    const wrapper = mount(SentimentSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.get('.state-error[role=alert]').text()).toContain('boom')
    expect(wrapper.find('.section-empty').exists()).toBe(false)
    wrapper.unmount()
  })
})
