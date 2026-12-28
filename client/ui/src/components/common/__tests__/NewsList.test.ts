import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('../Spinner.vue', () => ({
  default: { name: 'Spinner', template: '<div class="spinner-mock" />', props: ['text'] },
}))

const mocks = vi.hoisted(() => ({ searchNews: vi.fn(), getFastNews: vi.fn() }))
vi.mock('@/api/market', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/market')>()
  return { ...actual, searchNews: mocks.searchNews, getFastNews: mocks.getFastNews }
})

import NewsList from '../NewsList.vue'
import { useMarketStore } from '@/stores/market'

describe('NewsList', () => {
  let pinia: ReturnType<typeof createPinia>

  beforeEach(() => {
    pinia = createPinia()
    setActivePinia(pinia)
    mocks.getFastNews.mockReset().mockResolvedValue({ code: 200, data: { items: [] } })
    // 注意：不能 stubGlobal('window', {...})——会替换掉 window 导致事件派发失败（happy-dom）
    vi.spyOn(window, 'open').mockImplementation(() => null)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders component', () => {
    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    expect(wrapper.find('.news-list').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders empty state when no news data', () => {
    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    expect(wrapper.text()).toContain('暂无相关新闻')
    wrapper.unmount()
  })

  it('按标的读取快讯，单独显示且可刷新', async () => {
    const store = useMarketStore()
    store.code = '002409.SZ'
    mocks.getFastNews.mockResolvedValueOnce({ code: 200, data: null })
    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    await flushPromises()
    const panel = wrapper.get('.fast-news')
    expect(panel.text()).toContain('暂无关联快讯')
    expect(mocks.getFastNews).toHaveBeenLastCalledWith('002409.SZ')

    mocks.getFastNews.mockResolvedValueOnce({ code: 200, data: { items: [{
      news_id: '123', published_at: '2026-11-12 10:00:00', title: '关联快讯',
      summary: '摘要', url: 'https://finance.eastmoney.com/a/123.html',
    }] } })
    await panel.get('button').trigger('click')
    await flushPromises()

    expect(panel.get('a').text()).toBe('关联快讯')
    expect(wrapper.findAll('.news-item')).toHaveLength(0)
    wrapper.unmount()
  })

  it('shows spinner when loading with no items', async () => {
    const store = useMarketStore()
    store.newsLoading = true
    store.newsItems = []
    store.newsTotal = 0

    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    const spinner = wrapper.findComponent({ name: 'Spinner' })
    expect(spinner.exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders news items when data exists', async () => {
    const store = useMarketStore()
    store.newsLoading = false
    store.newsRefreshing = false
    store.newsItems = [
      { id: 1, title: '测试新闻一', source: '东方财富', url: 'https://example.com/1', sentiment: 'bullish', analyzed_at: '2026-01-01', publish_time: '2026-01-01 10:00', fetched_at: '', summary: '摘要内容', sentiment_reason: '', related_stocks: [], related_sectors: [] },
      { id: 2, title: '测试新闻二', source: '同花顺', url: 'https://example.com/2', sentiment: 'bearish', analyzed_at: '2026-01-01', publish_time: '2026-01-01 11:00', fetched_at: '', summary: '另一摘要', sentiment_reason: '', related_stocks: [], related_sectors: [] },
    ] as any
    store.newsTotal = 2
    store.newsPage = 1

    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    const items = wrapper.findAll('.news-item')
    expect(items.length).toBe(2)
    expect(items[0].text()).toContain('测试新闻一')
    wrapper.unmount()
  })

  it('shows pending sentiment for unanalyzed news', async () => {
    const store = useMarketStore()
    store.newsItems = [
      { id: 1, title: '未分析新闻', source: '财联社', url: '', sentiment: null, analyzed_at: null, publish_time: '2026-01-01', fetched_at: '', summary: '', sentiment_reason: '', related_stocks: [], related_sectors: [] },
    ] as any
    store.newsTotal = 1

    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    const tag = wrapper.find('.news-tag')
    expect(tag.text()).toBe('分析中...')
    wrapper.unmount()
  })

  // P2-5：分页改用共享 Pagination 组件后的端到端接线（点击页码 → store 换页）
  it('共用 Pagination：点击页码触发 switchNewsPage(目标页)', async () => {
    const store = useMarketStore()
    store.newsItems = [
      { id: 1, title: '新闻', source: '东财', url: '', sentiment: 'bullish', analyzed_at: '2026-01-01', publish_time: '2026-01-01', fetched_at: '', summary: '', sentiment_reason: '', related_stocks: [], related_sectors: [] },
    ] as any
    store.newsTotal = 30   // → 3 页
    store.newsPage = 1
    const switchSpy = vi.spyOn(store, 'switchNewsPage').mockImplementation(() => {})

    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    expect(wrapper.find('.pagination').exists()).toBe(true)
    expect(wrapper.find('.page-btn.active').text()).toBe('1')

    await wrapper.findAll('.page-btn').find(b => b.text() === '2')!.trigger('click')
    expect(switchSpy).toHaveBeenCalledWith(2)

    // 下一页按钮同样走 store（页码由 store.newsPage 驱动）
    store.newsPage = 2
    await wrapper.vm.$nextTick()
    const btns = wrapper.findAll('.page-btn')
    await btns[btns.length - 1].trigger('click')
    expect(switchSpy).toHaveBeenCalledWith(3)

    wrapper.unmount()
  })

  it('共用 Pagination：单页数据不渲染分页条', () => {
    const store = useMarketStore()
    store.newsItems = [
      { id: 1, title: '新闻', source: '东财', url: '', sentiment: null, analyzed_at: null, publish_time: '', fetched_at: '', summary: '', sentiment_reason: '', related_stocks: [], related_sectors: [] },
    ] as any
    store.newsTotal = 3

    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    expect(wrapper.find('.pagination').exists()).toBe(false)
    wrapper.unmount()
  })

  it('搜索失败有独立提示，保留关键词供再次查询', async () => {
    const store = useMarketStore()
    store.code = '600438.SH'
    mocks.searchNews.mockResolvedValueOnce({ code: 503, msg: '索引未就绪' })
    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    await wrapper.get('.news-search-input').setValue('光伏')
    await wrapper.get('.news-search-btn').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('索引未就绪')
    expect(wrapper.text()).not.toContain('无匹配新闻')
    expect(wrapper.get<HTMLInputElement>('.news-search-input').element.value).toBe('光伏')
    wrapper.unmount()
  })

  it('搜索期间切股，旧股票结果不能串入新股票', async () => {
    const store = useMarketStore()
    store.code = '600438.SH'
    let finish!: () => void
    mocks.searchNews.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ code: 200, data: { items: [{ id: 1, title: '旧股票新闻' }] } })
    }))
    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    await wrapper.get('.news-search-input').setValue('光伏')
    await wrapper.get('.news-search-btn').trigger('click')
    store.code = '600519.SH'
    await flushPromises()
    finish()
    await flushPromises()
    expect(wrapper.text()).not.toContain('旧股票新闻')
    expect(wrapper.get<HTMLInputElement>('.news-search-input').element.value).toBe('')
    wrapper.unmount()
  })

  it('全文搜索：输入关键词点搜索显示结果并隐藏分页', async () => {
    mocks.searchNews.mockResolvedValue({
      code: 200,
      data: {
        keyword: '光伏', total: 1,
        items: [{
          id: 9, stock_code: '600438.SH', title: '光伏新闻', source: '东财', url: '',
          sentiment: 'bullish', analyzed_at: '2026-01-01', publish_time: '2026-01-01',
          fetched_at: '', summary: '', sentiment_reason: '', related_stocks: [], related_sectors: [],
        }],
      },
    })
    const store = useMarketStore()
    store.code = '600438.SH'
    store.newsItems = []
    store.newsTotal = 0
    store.newsLoading = false

    const wrapper = mount(NewsList, { global: { plugins: [pinia] } })
    await wrapper.find('.news-search-input').setValue('光伏')
    await wrapper.find('.news-search-btn').trigger('click')
    await flushPromises()

    expect(mocks.searchNews).toHaveBeenCalledWith('光伏', '600438.SH')
    expect(wrapper.text()).toContain('光伏新闻')
    expect(wrapper.find('.pagination').exists()).toBe(false)   // 搜索模式隐藏分页
    wrapper.unmount()
  })
})
