/**
 * StockDetailPage 错误态测试（六轮审查：store.error 从不渲染）
 *
 * 背景：页面此前只有 loading 与「暂无图表数据」空态，请求失败时用户看到的是
 * 「暂无图表数据」，无法区分「无数据」与「请求失败」。
 *
 * 断言要点：
 *   1. 请求失败 → 渲染错误文案 + 重试按钮，且不显示「暂无图表数据」
 *   2. 点击重试 → 重新请求；成功后错误态消失
 *   3. 请求成功但无数据 → 显示「暂无图表数据」，不显示错误块（边界）
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { useMarketStore } from '@/stores/market'

const api = vi.hoisted(() => ({
  getQuote: vi.fn(),
  getIntraday: vi.fn(),
  get5DayIntraday: vi.fn(),
  getKline: vi.fn(),
  getNews: vi.fn(),
  triggerFetchNews: vi.fn(),
  getReportConsensus: vi.fn(),
  postReportCollect: vi.fn(),
  getFinancialData: vi.fn(),
  postFinancialCollect: vi.fn(),
  getIntradayMlSignals: vi.fn(),
}))
vi.mock('@/api/market', () => api)
vi.mock('../impact/StockFactorDiagnosis.vue', () => ({
  default: { props: ['code'], template: '<section class="diagnosis-stub">{{ code }}</section>' },
}))

// 自选股 composable 首载会请求后端 → mock 之（本页仅读状态与 toggle）
vi.mock('@/api/watchlist', () => ({
  getWatchlist: vi.fn(() => Promise.resolve({ code: 200, data: { codes: [] } })),
  addWatchlist: vi.fn(() => Promise.resolve({ code: 200, data: { codes: [] } })),
  removeWatchlist: vi.fn(() => Promise.resolve({ code: 200, data: { codes: [] } })),
  importWatchlist: vi.fn(() => Promise.resolve({ code: 200, data: { codes: [] } })),
}))

vi.mock('@/api/ws', () => ({
  marketWS: {
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
    on: vi.fn(() => () => {}),
  },
}))

// AI 对话 store：快捷入口只调 openPanel / sendMessage
const chatMock = vi.hoisted(() => ({
  panelOpen: false,
  openPanel: vi.fn(),
  sendMessage: vi.fn(),
}))
vi.mock('@/stores/chat', () => ({ useChatStore: () => chatMock }))

const route = vi.hoisted(() => ({ params: { code: '600519.SH' } }))
vi.mock('vue-router', () => ({ useRoute: () => route }))

// ── 子组件占位（图表依赖 echarts，测试只关心错误态分支） ──
vi.mock('@/components/common/Card.vue', () => ({
  default: {
    name: 'Card',
    template: '<div class="card-mock"><slot name="header" /><slot /></div>',
    props: ['title'],
  },
}))
vi.mock('@/components/common/Modal.vue', () => ({
  default: { name: 'Modal', template: '<div v-if="show" class="modal-mock"><slot /></div>', props: ['show', 'title'] },
}))
vi.mock('@/components/common/Spinner.vue', () => ({
  default: { name: 'Spinner', template: '<div class="spinner-stub">{{ text }}</div>', props: ['text'] },
}))
vi.mock('@/components/chart/IntradayChart.vue', () => ({
  default: { name: 'IntradayChart', props: ['tradeMarks', 'mlProbability'], template: '<div class="intraday-stub" />' },
}))
vi.mock('@/components/chart/OpeningAuctionChart.vue', () => ({
  default: { name: 'OpeningAuctionChart', props: ['code'], template: '<div class="auction-stub" />' },
}))
vi.mock('@/components/chart/FiveDayChart.vue', () => ({
  default: { name: 'FiveDayChart', template: '<div class="fiveday-stub" />' },
}))
vi.mock('@/components/chart/KlineChart.vue', () => ({
  default: { name: 'KlineChart', template: '<div class="kline-stub" />' },
}))
vi.mock('@/components/common/NewsList.vue', () => ({
  default: { name: 'NewsList', template: '<div class="news-stub" />' },
}))
vi.mock('@/components/common/ReportList.vue', () => ({
  default: { name: 'ReportList', template: '<div class="report-stub" />' },
}))
vi.mock('@/components/chart/FinancialChart.vue', () => ({
  default: { name: 'FinancialChart', template: '<div class="fin-stub" />' },
}))

import StockDetailPage from '../StockDetailPage.vue'

/** 所有行情请求失败 */
function failAll() {
  api.getQuote.mockRejectedValue(new Error('网络错误'))
  api.getIntraday.mockRejectedValue(new Error('网络错误'))
  api.getKline.mockRejectedValue(new Error('网络错误'))
}

/** 所有行情请求成功但无数据 */
function emptyAll() {
  api.getQuote.mockResolvedValue({ code: 200, data: null })
  api.getIntraday.mockResolvedValue({ code: 200, data: null })
  api.getKline.mockResolvedValue({ code: 200, data: null })
}

async function mountPage() {
  const wrapper = mount(StockDetailPage)
  await flushPromises()
  return wrapper
}

describe('StockDetailPage 错误态', () => {
  it('按路由证券打开收盘诊断', async () => {
    emptyAll()
    const wrapper = await mountPage()
    expect(wrapper.get('.diagnosis-stub').text()).toBe('600519.SH')
    wrapper.unmount()
  })
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    api.get5DayIntraday.mockResolvedValue({ code: 200, data: null })
    api.getNews.mockResolvedValue({ code: 200, data: { items: [], total: 0 } })
    api.triggerFetchNews.mockResolvedValue({ code: 200 })
    api.getReportConsensus.mockResolvedValue({ code: 200, data: { items: [], total: 0, page: 1, rating_dist: [] } })
    api.postReportCollect.mockResolvedValue({ code: 200 })
    api.getFinancialData.mockResolvedValue({ code: 200, data: [] })
    api.postFinancialCollect.mockResolvedValue({ code: 200 })
    api.getIntradayMlSignals.mockReset().mockImplementation(async (code, date) => ({
      code: 200, data: { code, trade_date: date, through: '15:00', markers: [], probability: {
        buy_threshold: 0.83, sell_threshold: 0.88, points: [{ time: '15:00', buy_prob: 0.2, sell_prob: 0.3 }],
      } },
    }))
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('请求失败时渲染错误文案与重试按钮，且不误报「暂无图表数据」', async () => {
    failAll()
    const wrapper = await mountPage()

    expect(wrapper.find('.sd-error').exists()).toBe(true)
    expect(wrapper.find('.sd-error-text').text()).toContain('加载失败')
    expect(wrapper.find('.sd-error-text').text()).toContain('网络错误')
    expect(wrapper.find('.sd-retry-btn').exists()).toBe(true)
    // 关键回归：失败不再被显示成「暂无图表数据」
    expect(wrapper.text()).not.toContain('暂无图表数据')

    wrapper.unmount()
  })

  it('点击重试后重新请求，成功后错误态消失', async () => {
    failAll()
    const wrapper = await mountPage()
    const callsBefore = api.getQuote.mock.calls.length
    expect(wrapper.find('.sd-retry-btn').exists()).toBe(true)

    // 恢复成功响应后重试
    emptyAll()
    await wrapper.find('.sd-retry-btn').trigger('click')
    await flushPromises()

    expect(api.getQuote.mock.calls.length).toBe(callsBefore + 1)
    expect(wrapper.find('.sd-error').exists()).toBe(false)

    wrapper.unmount()
  })

  it('请求成功但无数据时显示「暂无图表数据」且无错误块', async () => {
    emptyAll()
    const wrapper = await mountPage()

    expect(wrapper.find('.sd-error').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂无图表数据')
    expect(wrapper.getComponent({ name: 'OpeningAuctionChart' }).props('code')).toBe('600519.SH')

    wrapper.unmount()
  })

  it('指数绘制分时并显示真实名称和来源，无需请求个股 ML 拐点', async () => {
    emptyAll()
    route.params.code = '000001.SH'
    api.getQuote.mockResolvedValue({ code: 200, data: {
      name: '上证指数', code: route.params.code, instrument_kind: 'index', last_price: 3618.69, change_pct: -1.24,
    } })
    api.getIntraday.mockResolvedValue({ code: 200, data: {
      code: route.params.code, instrument_kind: 'index', trade_date: '20261204', source: 'tencent', pre_close: 3664.02,
      times: ['0930', '1500'], prices: [3685.62, 3618.69], opens: [], avg_prices: [], volumes: [], amounts: [],
    } })
    const wrapper = await mountPage()
    try {
      expect(wrapper.get('.sd-name').text()).toBe('上证指数')
      expect(wrapper.get('.sd-badge').text()).toBe('指数')
      expect(wrapper.get('.sd-intraday-date').text()).toContain('2026-12-04 · 腾讯财经')
      expect(wrapper.find('[aria-label="分时图"]').exists()).toBe(true)
      expect(wrapper.find('.sd-ml-toggle').exists()).toBe(false)
      expect(api.getIntradayMlSignals).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      route.params.code = '600519.SH'
    }
  })

  it('在报价和分时上分别显示实际数据时间', async () => {
    emptyAll()
    api.getQuote.mockResolvedValue({ code: 200, data: {
      name: '贵州茅台', code: '600519.SH', last_price: 1402.3, change: -36.7,
      change_pct: -2.55, exchange: 'SH', amplitude: 3.2, up_stop: 1582.9, down_stop: 1295.1,
      as_of: '2026-11-11T15:00:00+08:00',
    } })
    api.getIntraday.mockResolvedValue({ code: 200, data: {
      code: '600519.SH', trade_date: '20261110', pre_close: 1444.99,
      times: ['1500'], prices: [1439], avg_prices: [1439], volumes: [100], amounts: [143900], opens: [1439],
    } })

    const wrapper = await mountPage()

    expect(wrapper.get('time[datetime="2026-11-11T15:00:00+08:00"]').text()).toContain('2026-11-11 15:00:00')
    expect(wrapper.get('time[datetime="2026-11-10"]').text()).toContain('分时日期 2026-11-10')
    expect(api.getIntradayMlSignals).toHaveBeenCalledWith('600519.SH', '2026-11-10', '1500')
    expect(wrapper.get('.sd-ml-status').text()).toContain('暂无达到阈值的信号')
    expect(wrapper.get('.sd-ml-status').text()).toContain('买入概率 20.0%')
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('mlProbability')).toMatchObject({
      points: [{ time: '15:00', buy_prob: 0.2, sell_prob: 0.3 }],
    })
    wrapper.unmount()
  })

  it.each([
    ['verified_close', '已核验收盘价'],
    ['unknown_time', '参考价 · 源时间待核验'],
  ])('独立显示收盘交易日和网页更新时间（%s）', async (status, label) => {
    emptyAll()
    api.getQuote.mockResolvedValue({ code: 200, data: {
      name: '贵州茅台', code: '600519.SH', last_price: 1513, as_of: null, source: 'tencent', status,
      trade_date: '2026-12-04', source_updated_at: '2026-12-04T16:14:53+08:00',
    } })

    const wrapper = await mountPage()

    const source = wrapper.get('.sd-quote-source')
    expect(source.text()).toContain(label)
    if (status === 'verified_close') expect(source.get('time[datetime="2026-12-04"]').text()).toBe('2026-12-04')
    const updated = wrapper.get('.sd-quote-web-update')
    expect(updated.text()).toContain('网页更新')
    expect(updated.get('time').attributes('datetime')).toBe('2026-12-04T16:14:53+08:00')
    expect(updated.text()).toContain('2026-12-04 16:14:53')
    expect(wrapper.text()).not.toContain('行情截至')
    wrapper.unmount()
  })

  it('池外股票显示真实概率，刷新失败时保留同日已取得的曲线', async () => {
    emptyAll()
    const market = useMarketStore()
    const chart = { code: '600519.SH', trade_date: '20261120', source: 'tencent', pre_close: 20,
      times: ['0931'], prices: [20.1], avg_prices: [20.1], volumes: [100], amounts: [201000], opens: [20.1] }
    api.getIntraday.mockResolvedValue({ code: 200, data: chart })
    const probability = {
      buy_threshold: 0.83, sell_threshold: 0.88,
      points: [{ time: '09:31', buy_prob: 0.28, sell_prob: 0.31 }],
    }
    api.getIntradayMlSignals.mockResolvedValueOnce({ code: 200, data: {
      code: chart.code, trade_date: '2026-11-20', through: '09:31', in_training_pool: false, markers: [], probability,
    } })
    let rejectRefresh!: (reason: Error) => void
    api.getIntradayMlSignals.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectRefresh = reject }))
    const wrapper = await mountPage()
    const node = wrapper.get('.intraday-stub').element

    expect(wrapper.get('.sd-intraday-date').text()).toContain('腾讯财经')
    expect(wrapper.get('.sd-ml-status').text()).toContain('训练池外推理')
    expect(wrapper.get('.sd-ml-status').text()).toContain('买入概率 28.0%')
    market.intraday = { ...chart, times: ['0931', '0932'] }
    await flushPromises()
    expect(wrapper.get('.sd-ml-status').text()).toContain('截至 09:31')

    rejectRefresh(new Error('本分钟概率暂不可用'))
    await flushPromises()
    expect(wrapper.get('.sd-ml-status').text()).toContain('本分钟概率暂不可用')
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('mlProbability')).toEqual(probability)
    expect(wrapper.get('.intraday-stub').element).toBe(node)
    wrapper.unmount()
  })

  it('使用图表末根分钟加载 ML 拐点，更新后忽略上一个分钟的迟到结果', async () => {
    emptyAll()
    const market = useMarketStore()
    const chart = { code: '600519.SH', trade_date: '20261120', source: 'tencent', pre_close: 20,
      times: ['0931'], prices: [20.1], avg_prices: [20.1], volumes: [100], amounts: [201000], opens: [20.1] }
    api.getIntraday.mockResolvedValue({ code: 200, data: chart })
    let resolveFirst!: (result: unknown) => void
    api.getIntradayMlSignals.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve }))
    const marker = { time: '09:32', signal: 'sell', score: 0.89 }
    const probability = { buy_threshold: 0.83, sell_threshold: 0.88,
      points: [{ time: '09:32', buy_prob: 0.24, sell_prob: 0.89 }] }
    api.getIntradayMlSignals.mockResolvedValueOnce({ code: 200, data: {
      code: chart.code, trade_date: '2026-11-20', through: '09:32', markers: [marker], probability,
    } })
    const wrapper = await mountPage()

    market.intraday = { ...chart, times: [...chart.times, '0932'] }
    await flushPromises()
    resolveFirst({ code: 200, data: { code: chart.code, trade_date: '2026-11-20', through: '09:31', markers: [] } })
    await flushPromises()

    expect(api.getIntradayMlSignals.mock.calls).toEqual([
      [chart.code, '2026-11-20', '0931'], [chart.code, '2026-11-20', '0932'],
    ])
    expect(wrapper.get('.sd-ml-status').text()).toContain('09:32 卖出候选 89.0%')
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('tradeMarks')).toEqual([
      { time: '09:32', signal: 'sell', reason: 'LightGBM 拐点模型分数 89.0%' },
    ])
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('mlProbability')).toEqual(probability)
    expect(wrapper.text()).not.toContain('战术信号')
    await wrapper.get('.sd-ml-toggle').trigger('click')
    expect(wrapper.get('.sd-ml-toggle').attributes('aria-pressed')).toBe('false')
    expect(wrapper.find('.sd-ml-status').exists()).toBe(false)
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('tradeMarks')).toEqual([])
    expect(wrapper.getComponent({ name: 'IntradayChart' }).props('mlProbability')).toBeUndefined()
    wrapper.unmount()
  })
})

describe('StockDetailPage 分时分析快捷入口（07-02）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  function emptyAll() {
    api.getQuote.mockResolvedValue({ code: 200, data: null })
    api.getIntraday.mockResolvedValue({ code: 200, data: null })
    api.getKline.mockResolvedValue({ code: 200, data: null })
    api.get5DayIntraday.mockResolvedValue({ code: 200, data: null })
    api.getNews.mockResolvedValue({ code: 200, data: { items: [], total: 0 } })
    api.getReportConsensus.mockResolvedValue({ code: 200, data: { items: [], total: 0, page: 1, rating_dist: [] } })
    api.getFinancialData.mockResolvedValue({ code: 200, data: [] })
  }

  async function mountPage() {
    const wrapper = mount(StockDetailPage)
    await flushPromises()
    return wrapper
  }

  it('按钮位于图表下方，不与 MACDFS/九转 指标按钮并列', async () => {
    emptyAll()
    const wrapper = await mountPage()

    expect(wrapper.find('.sd-analysis-btn').exists()).toBe(true)
    const indicatorLabels = wrapper.findAll('.sd-ind-btn').map(b => b.text().trim())
    expect(indicatorLabels).not.toContain('分时分析')

    wrapper.unmount()
  })

  it('点击后打开 AI 对话面板并发送预置提问（用户无需手打）', async () => {
    emptyAll()
    const wrapper = await mountPage()
    chatMock.openPanel.mockClear()
    chatMock.sendMessage.mockClear()

    await wrapper.find('.sd-analysis-btn').trigger('click')

    expect(chatMock.openPanel).toHaveBeenCalledTimes(1)
    expect(chatMock.sendMessage).toHaveBeenCalledTimes(1)
    expect(chatMock.sendMessage.mock.calls[0][0]).toContain('600519.SH')

    wrapper.unmount()
  })

  it('切到非分时周期时不显示快捷入口', async () => {
    emptyAll()
    const wrapper = await mountPage()
    const dayTab = wrapper.findAll('.sd-tab').find(t => t.text().trim() === '日K')
    expect(dayTab).toBeTruthy()
    await dayTab!.trigger('click')
    await flushPromises()

    expect(wrapper.find('.sd-analysis-btn').exists()).toBe(false)

    wrapper.unmount()
  })

  it('分时图提供默认开启的 ML 拐点开关', async () => {
    emptyAll()
    const wrapper = await mountPage()

    const labels = wrapper.findAll('.sd-ind-btn').map(b => b.text().trim())
    expect(labels).toContain('ML 拐点')
    expect(wrapper.get('.sd-ml-toggle').attributes('aria-pressed')).toBe('true')

    wrapper.unmount()
  })
})
