import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('../Spinner.vue', () => ({
  default: { name: 'Spinner', template: '<div class="spinner-mock" />', props: ['text'] },
}))

import ReportList from '../ReportList.vue'
import { useMarketStore } from '@/stores/market'

describe('ReportList', () => {
  let pinia: ReturnType<typeof createPinia>

  beforeEach(() => {
    pinia = createPinia()
    setActivePinia(pinia)
    // 注意：不能 stubGlobal('window', {...})——会替换掉 window 导致事件派发失败（happy-dom）
    vi.spyOn(window, 'open').mockImplementation(() => null)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders component', () => {
    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    expect(wrapper.find('.report-list').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders empty state when no report data', () => {
    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    expect(wrapper.text()).toContain('暂无研报数据')
    wrapper.unmount()
  })

  it('shows collecting message when reportCollecting is true', async () => {
    const store = useMarketStore()
    store.reportCollecting = true
    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    expect(wrapper.text()).toContain('正在采集研报')
    wrapper.unmount()
  })

  it('研报读取失败显示实际原因并提供重试', async () => {
    const store = useMarketStore()
    store.code = '600519.SH'
    store.reportError = '研报服务连接超时'
    const reload = vi.spyOn(store, 'fetchReport').mockResolvedValue(undefined)
    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    expect(wrapper.get('[role="alert"]').text()).toContain('研报服务连接超时')
    expect(wrapper.text()).not.toContain('暂无研报数据')
    await wrapper.get('.report-retry').trigger('click')
    expect(reload).toHaveBeenCalledWith('600519.SH', 1)
    wrapper.unmount()
  })

  it('shows spinner when loading with no items', async () => {
    const store = useMarketStore()
    store.reportLoading = true
    store.reportItems = []
    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    expect(wrapper.findComponent({ name: 'Spinner' }).exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders rating items when data exists', async () => {
    const store = useMarketStore()
    store.reportLoading = false
    store.reportCollecting = false
    store.reportItems = [
      { broker: '中信证券', report_date: '2026-01-01', rating: '买入', target_price: 2000, title: '业绩超预期', url: 'https://example.com', eps_forecast_current: 50, eps_forecast_next: 55, revenue_forecast: 1000, source_file: 'eastmoney' as const, created_at: '2026-01-01' },
      { broker: '华泰证券', report_date: '2026-01-02', rating: '增持', target_price: 1900, title: '稳健增长', url: 'https://example.com/2', eps_forecast_current: 48, eps_forecast_next: 52, revenue_forecast: 950, source_file: 'eastmoney' as const, created_at: '2026-01-02' },
    ]
    store.reportTotal = 2

    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    const items = wrapper.findAll('.report-item')
    expect(items.length).toBe(2)
    expect(items[0].text()).toContain('中信证券')
    wrapper.unmount()
  })

  it('renders report item with clickable class', async () => {
    const store = useMarketStore()
    store.reportItems = [
      { broker: '中信', report_date: '2026-01-01', rating: '买入', target_price: null, title: '报告', url: 'https://example.com/report', eps_forecast_current: null, eps_forecast_next: null, revenue_forecast: null, source_file: 'eastmoney' as const, created_at: '2026-01-01' },
    ]
    store.reportTotal = 1

    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    const item = wrapper.find('.report-item')
    expect(item.exists()).toBe(true)
    expect(item.classes()).toContain('clickable')
    expect(item.text()).toContain('中信')
    expect(item.text()).toContain('买入')
    wrapper.unmount()
  })

  // P2-5：分页改用共享 Pagination 组件后的端到端接线（点击页码 → store 换页）
  it('共用 Pagination：点击页码触发 switchReportPage(目标页)，并展示总条数', async () => {
    const store = useMarketStore()
    store.reportItems = [
      { broker: '中信证券', report_date: '2026-01-01', rating: '买入', target_price: 2000, title: '业绩超预期', url: '', eps_forecast_current: 50, eps_forecast_next: 55, revenue_forecast: 1000, source_file: 'eastmoney' as const, created_at: '2026-01-01' },
    ]
    store.reportTotal = 25   // → 3 页
    store.reportPage = 1
    const switchSpy = vi.spyOn(store, 'switchReportPage').mockImplementation(() => {})

    const wrapper = mount(ReportList, { global: { plugins: [pinia] } })
    expect(wrapper.find('.pagination').exists()).toBe(true)
    expect(wrapper.find('.page-total').text()).toBe('共 25 条')

    await wrapper.findAll('.page-btn').find(b => b.text() === '3')!.trigger('click')
    expect(switchSpy).toHaveBeenCalledWith(3)

    // 末页时下一页禁用
    store.reportPage = 3
    await wrapper.vm.$nextTick()
    const btns = wrapper.findAll('.page-btn')
    expect(btns[btns.length - 1].attributes('disabled')).toBeDefined()

    wrapper.unmount()
  })
})
