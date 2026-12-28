/**
 * LimitUpDownSection 组件测试
 * 验证：渲染 / 挂载不报错 / 暴露 load 方法 / Tab 切换 / API mock
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'

// ── Mock API ──
vi.mock('@/api/market', () => ({
  getLimitUpDown: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getLimitUpDownByDate: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getLimitUpDownDates: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  getBatchIntraday: vi.fn().mockResolvedValue({ code: 200, data: {} }),
  getSectorRankings: vi.fn().mockResolvedValue({ code: 200, data: [] }),
  getSectorPerformance: vi.fn().mockResolvedValue({ code: 200, data: null }),
  getMarketAnomalies: vi.fn().mockResolvedValue({ code: 200, data: null }),
}))

// ── Mock vue-router ──
vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
}))

// ── Mock child components ──
vi.mock('@/components/common/Card.vue', () => ({
  default: {
    name: 'Card',
    template: '<div class="card-mock"><slot name="header" /><slot name="extra" /><slot /></div>',
    props: ['title'],
  },
}))
vi.mock('@/components/common/Modal.vue', () => ({
  default: {
    name: 'Modal',
    template: '<div v-if="show" class="modal-mock"><slot /></div>',
    props: ['show', 'title'],
    emits: ['update:show'],
  },
}))
vi.mock('@/components/chart/MiniSparkline.vue', () => ({
  default: { name: 'MiniSparkline', template: '<div class="sparkline-stub" />', props: ['prices'] },
}))

// ── Import component under test ──
import LimitUpDownSection from '../LimitUpDownSection.vue'
import { getBatchIntraday, getLimitUpDown, getLimitUpDownByDate, getLimitUpDownDates, getSectorRankings, getMarketAnomalies } from '@/api/market'

function snapshot(day: string, count: number) {
  const stocks = Array.from({ length: count }, (_, i) => ({
    code: `${600000 + i}.SH`, name: day + ' 样本', change_pct: 10,
  }))
  return { code: 200, data: {
    timestamp: '15:00:00', trade_date: day, is_trading_time: false, ratio: 1, blown_up_count: 0, blown_up_rate: 0,
    limit_up: { count, stocks }, limit_down: { count: 0, stocks: [] }, blown_up: { count: 0, stocks: [] },
  } } as any
}

describe('LimitUpDownSection', () => {
  let pinia: ReturnType<typeof createPinia>

  beforeEach(() => {
    pinia = createPinia()
    setActivePinia(pinia)
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('首次只读取可见的十只分时，不能和全表预取、第二轮请求重叠', async () => {
    vi.useFakeTimers()
    vi.mocked(getLimitUpDown).mockResolvedValueOnce(snapshot('2026-12-18', 57))
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    await vi.advanceTimersByTimeAsync(550)
    expect(getBatchIntraday).toHaveBeenCalledTimes(1)
    expect(vi.mocked(getBatchIntraday).mock.calls[0][0]).toHaveLength(10)
    w.unmount()
  })

  it('日期快速切换，过期榜单和其他交易日分时不能覆盖当前日期', async () => {
    vi.useFakeTimers()
    const days = ['2026-12-17', '2026-12-16']
    vi.mocked(getLimitUpDownDates).mockResolvedValueOnce({ code: 200, data: days })
    vi.mocked(getLimitUpDown).mockResolvedValueOnce(snapshot('2026-12-18', 1))
    vi.mocked(getBatchIntraday).mockResolvedValueOnce({ code: 200, data: { '600000.SH': [10, 11] },
      trade_dates: { '600000.SH': '2026-12-18' } } as any)
      .mockResolvedValueOnce({ code: 200, data: { '600000.SH': [9, 10] }, trade_dates: { '600000.SH': days[0] } } as any)
    let resolve!: (value: any) => void
    vi.mocked(getLimitUpDownByDate).mockReturnValueOnce(new Promise(r => { resolve = r }))
      .mockResolvedValueOnce(snapshot(days[1], 1))
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    await vi.advanceTimersByTimeAsync(500)
    expect(w.find('.sparkline-stub').exists()).toBe(true)
    await w.get('select.date-select').setValue(days[0])
    expect(w.find('.sparkline-stub').exists()).toBe(false)
    await w.get('select.date-select').setValue(days[1])
    await vi.advanceTimersByTimeAsync(500)
    resolve(snapshot(days[0], 1))
    await flushPromises()
    expect(w.get('.stock-main').text()).toContain(days[1])
    expect(w.find('.sparkline-stub').exists()).toBe(false)
    expect(w.text()).toContain('日期不符')
    w.unmount()
  })

  it('旧快照只有保存日时不展示其他交易日的分时', async () => {
    vi.useFakeTimers()
    const old = snapshot('2026-12-18', 1)
    Object.assign(old.data, { trade_date: null, as_of: '2026-12-19', date_basis: 'snapshot_saved', stale: true })
    vi.mocked(getLimitUpDown).mockResolvedValueOnce(old)
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    await vi.advanceTimersByTimeAsync(31000)
    expect(getBatchIntraday).not.toHaveBeenCalled()
    expect(w.text()).toContain('行情日未核实')
    expect(w.text()).toContain('保存于 2026-12-19')
    w.unmount()
  })

  it('翻至末页仅取末页标的，返回复用同批榜单分时，刷新后收回空页', async () => {
    vi.useFakeTimers()
    const day = '2026-12-18'
    vi.mocked(getLimitUpDown).mockResolvedValueOnce(snapshot(day, 11)).mockResolvedValueOnce(snapshot(day, 1))
    const prices = (codes: string[]) => Promise.resolve({ code: 200,
      data: Object.fromEntries(codes.map(code => [code, [10, 11]])),
      trade_dates: Object.fromEntries(codes.map(code => [code, day])),
    })
    vi.mocked(getBatchIntraday).mockImplementationOnce(prices).mockImplementationOnce(prices)
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    await vi.advanceTimersByTimeAsync(500)
    await w.findAll('.page-btn')[1].trigger('click')
    await vi.advanceTimersByTimeAsync(500)
    expect(vi.mocked(getBatchIntraday).mock.calls[1][0]).toEqual(['600010.SH'])
    await w.findAll('.page-btn')[0].trigger('click')
    await vi.advanceTimersByTimeAsync(500)
    expect(getBatchIntraday).toHaveBeenCalledTimes(2)
    expect(w.findAll('.sparkline-stub')).toHaveLength(10)
    await w.findAll('.page-btn')[1].trigger('click')
    await (w.vm as any).load(true)
    expect(w.findAll('.stock-main')).toHaveLength(1)
    w.unmount()
  })

  it('没有跌停样本时涨跌停比应显示缺失，不显示虚构比值', async () => {
    const result = snapshot('2026-12-18', 1)
    result.data.ratio = null
    result.data.universe = '沪深A股'
    result.data.sample_count = 8
    vi.mocked(getLimitUpDown).mockResolvedValueOnce(result)
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    expect(w.get('.limit-metrics').text()).toContain('涨跌停比--')
    expect(w.text()).toContain('沪深A股 8 只')
    w.unmount()
  })

  it('renders section container', () => {
    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    // 组件挂载后应该有 limit-card 根容器（Card mock 内部）
    expect(wrapper.find('.limit-card').exists()).toBe(true)
    wrapper.unmount()
  })

  it('mounts without crashing', () => {
    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    // 挂载后组件实例应存在且可卸载
    expect(wrapper.vm).toBeTruthy()
    wrapper.unmount()
  })

  it('exposes load method', () => {
    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    // 组件通过 defineExpose 暴露 load 和 loadSectors
    expect(typeof (wrapper.vm as any).load).toBe('function')
    expect(typeof (wrapper.vm as any).loadSectors).toBe('function')
    wrapper.unmount()
  })

  it('calls getLimitUpDown when load is invoked', async () => {
    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    await (wrapper.vm as any).load()
    await flushPromises()

    expect(getLimitUpDown).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('calls getLimitUpDownDates on first load', async () => {
    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    await (wrapper.vm as any).load()
    await flushPromises()

    expect(getLimitUpDownDates).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('calls getSectorRankings when loadSectors is invoked', async () => {
    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    await (wrapper.vm as any).loadSectors()
    await flushPromises()

    expect(getSectorRankings).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows a QMT disconnection and clears the old rankings, then recovers on refresh', async () => {
    const rank = [{ name: '半导体', type: 'industry', change_pct: 1, up_count: 2, down_count: 1 }]
    vi.mocked(getSectorRankings)
      .mockResolvedValueOnce({ code: 200, data: rank })
      .mockResolvedValueOnce({ code: 503, data: null, msg: '实时板块行情暂不可用：QMT 未连接' } as any)
      .mockResolvedValueOnce({ code: 200, data: rank })
    const wrapper = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (wrapper.vm as any).loadSectors()
    const tab = wrapper.findAll('button').find(button => button.text().startsWith('板块'))
    await tab!.trigger('click')
    expect(wrapper.find('.sector-table').text()).toContain('半导体')
    const refresh = wrapper.get('.sector-toolbar button')
    await refresh.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('QMT 未连接')
    expect(wrapper.find('.sector-table').exists()).toBe(false)
    await refresh.trigger('click')
    await flushPromises()
    expect(wrapper.find('.sector-table').text()).toContain('半导体')
    wrapper.unmount()
  })

  it('shows loading state during load', async () => {
    // Make API hang so loading stays true
    let resolvePromise: (v: any) => void
    const hangingPromise = new Promise((resolve) => { resolvePromise = resolve })
    vi.mocked(getLimitUpDown).mockReturnValueOnce(hangingPromise as any)

    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    const loadPromise = (wrapper.vm as any).load()
    await flushPromises()

    // Loading state should be active — "扫描全市场..." text should appear
    expect(wrapper.find('.state-loading').exists()).toBe(true)

    // Resolve the hanging API call
    resolvePromise!({ code: 200, data: null })
    await loadPromise
    await flushPromises()

    wrapper.unmount()
  })

  it('离开 KeepAlive 页面后停止 sparkline 与补下载轮询', async () => {
    vi.useFakeTimers()
    vi.mocked(getLimitUpDown).mockResolvedValue({
      code: 200,
      data: {
        timestamp: '2026-10-24',
        is_trading_time: true,
        ratio: 1,
        blown_up_count: 0,
        blown_up_rate: 0,
        limit_up: { stocks: [{ code: '600000.SH', name: '浦发银行', sector: '银行', change_pct: 10 }] },
        limit_down: { stocks: [] },
        blown_up: { stocks: [] },
      },
    } as any)

    const show = ref(true)
    let section: any = null
    const OtherPage = defineComponent({ name: 'OtherPage', template: '<div class="other-page" />' })
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, { include: ['LimitUpDownSection'] }, () =>
          show.value
            ? h(LimitUpDownSection, { ref: (el: any) => { section = el } })
            : h(OtherPage),
        )
      },
    })

    const wrapper = mount(Host, { global: { plugins: [pinia] } })
    await flushPromises()
    await section.load()
    await vi.advanceTimersByTimeAsync(50)
    await flushPromises()

    const callsBeforeLeave = vi.mocked(getBatchIntraday).mock.calls.length
    show.value = false
    await nextTick()
    await vi.advanceTimersByTimeAsync(120000)
    await flushPromises()

    expect(vi.mocked(getBatchIntraday).mock.calls.length).toBe(callsBeforeLeave)
    wrapper.unmount()
  })

  it('行业分布 tab 使用全市场聚合结果', async () => {
    vi.mocked(getLimitUpDown).mockResolvedValue({
      code: 200,
      data: {
        timestamp: '2026-11-03', is_trading_time: false, ratio: 1,
        limit_up: { count: 1, stocks: [] }, limit_down: { count: 0, stocks: [] },
        blown_up_count: 0, blown_up_rate: 0, blown_up: { stocks: [] },
        sector_distribution: [{
          sector: '银行', limit_up_count: 1, limit_down_count: 0,
          blown_up_count: 0, total_count: 1, limit_up_ratio: 1,
          limit_down_ratio: 0, blown_up_ratio: 0,
          leader_code: '600000.SH', leader_name: '浦发银行', leader_change_pct: 10,
        }],
      },
    } as any)
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    await flushPromises()
    await w.findAll('.tab-btn').find(b => b.text().includes('行业分布'))!.trigger('click')
    expect(w.text()).toContain('银行')
    expect(w.text()).toContain('浦发银行')
    expect(w.text()).toContain('100.0%')
    w.unmount()
  })

  it('异动 tab 展示急升与封板事件', async () => {
    vi.mocked(getLimitUpDown).mockResolvedValue({
      code: 200,
      data: {
        timestamp: '2026-11-03', is_trading_time: false, ratio: 1,
        limit_up: { count: 0, stocks: [] }, limit_down: { count: 0, stocks: [] },
        blown_up_count: 0, blown_up_rate: 0, blown_up: { stocks: [] },
        sector_distribution: [],
      },
    } as any)
    vi.mocked(getMarketAnomalies).mockResolvedValue({
      code: 200,
      data: {
        timestamp: '10:05:00', scanned: 5000, elapsed_seconds: 10,
        events: [{
          type: 'quick_rise', label: '快速拉升', stock_code: '600000.SH',
          stock_name: '浦发银行', last_price: 10.4, change_pct: 4,
          delta_pct: 4, detected_at: '10:05:00',
        }],
      },
    } as any)
    const w = mount(LimitUpDownSection, { global: { plugins: [pinia] } })
    await (w.vm as any).load()
    await w.findAll('.tab-btn').find(b => b.text().includes('异动'))!.trigger('click')
    await flushPromises()
    expect(getMarketAnomalies).toHaveBeenCalled()
    expect(w.text()).toContain('快速拉升')
    expect(w.text()).toContain('浦发银行')
    expect(w.text()).toContain('区间变化 +4.00%')
    w.unmount()
  })

  it('shows error state on API failure', async () => {
    vi.mocked(getLimitUpDown).mockRejectedValue(new Error('网络错误'))

    const wrapper = mount(LimitUpDownSection, {
      global: { plugins: [pinia] },
    })

    await (wrapper.vm as any).load()
    await flushPromises()

    expect(wrapper.find('.state-error').exists()).toBe(true)
    expect(wrapper.find('.state-error').text()).toContain('网络错误')
    wrapper.unmount()
  })
})
