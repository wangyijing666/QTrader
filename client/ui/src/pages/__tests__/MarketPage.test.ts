/**
 * MarketPage 可视区域懒加载与 KeepAlive 生命周期测试
 *
 * 断言要点：
 *   1. 首次进入不并发拉取全部行情接口；
 *   2. 区块进入视口附近后才挂载并按队列串行加载；
 *   3. 自动刷新只覆盖已经加载过的区块；
 *   4. 切页后停止定时器和 IntersectionObserver，未开始的懒加载不再启动。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, KeepAlive, ref, nextTick } from 'vue'

const mocks = vi.hoisted(() => ({ getMarketStatus: vi.fn() }))
vi.mock('@/api/market', () => ({ getMarketStatus: mocks.getMarketStatus }))

const c = vi.hoisted(() => ({
  overviewLoad: 0, overviewRefresh: 0,
  limitLoad: 0, limitSectors: 0, limitSectorsRefresh: 0,
  sentimentLoad: 0, sentimentRefresh: 0,
  envLoad: 0, envRefresh: 0, calendarLoad: 0,
  loadOrder: [] as string[],
}))

function sectionStub(tag: string, methods: Record<string, (...args: any[]) => unknown>) {
  return {
    default: {
      name: tag,
      template: `<div class="${tag}" />`,
      setup(_props: unknown, { expose }: { expose: (o: Record<string, unknown>) => void }) {
        expose(methods)
      },
    },
  }
}

vi.mock('@/pages/market/OverviewSection.vue', () => sectionStub('sec-overview', {
  load: async (refresh = false) => {
    c.overviewLoad++
    c.loadOrder.push('overview')
    if (refresh) c.overviewRefresh++
  },
  refresh: async () => { c.overviewRefresh++ },
}))
vi.mock('@/pages/market/SentimentSection.vue', () => sectionStub('sec-sentiment', {
  load: async (refresh = false) => {
    c.sentimentLoad++
    c.loadOrder.push('sentiment')
    if (refresh) c.sentimentRefresh++
  },
}))
vi.mock('@/pages/market/MarketEnvSection.vue', () => sectionStub('sec-env', {
  load: async (refresh = false) => {
    c.envLoad++
    c.loadOrder.push('env')
    if (refresh) c.envRefresh++
  },
}))
vi.mock('@/pages/market/LimitUpDownSection.vue', () => sectionStub('sec-limit', {
  load: async () => { c.limitLoad++; c.loadOrder.push('limit') },
  loadSectors: async (refresh = false) => {
    c.limitSectors++
    c.loadOrder.push('sectors')
    if (refresh) c.limitSectorsRefresh++
  },
}))
vi.mock('@/pages/market/CalendarSection.vue', () => sectionStub('sec-calendar', {
  load: async () => { c.calendarLoad++; c.loadOrder.push('calendar') },
}))

type ObserverCallback = (entries: IntersectionObserverEntry[], observer: IntersectionObserver) => void

class MockIntersectionObserver {
  static instances: MockIntersectionObserver[] = []
  readonly root = null
  readonly rootMargin = '300px 0px'
  readonly thresholds = [0]
  disconnect = vi.fn()
  observe = vi.fn()
  unobserve = vi.fn()
  takeRecords = vi.fn(() => [])

  constructor(private readonly callback: ObserverCallback) {
    MockIntersectionObserver.instances.push(this)
  }

  trigger(target: Element): void {
    this.callback(
      [{ isIntersecting: true, target } as unknown as IntersectionObserverEntry],
      this as unknown as IntersectionObserver,
    )
  }
}

import MarketPage from '../MarketPage.vue'

const OtherPage = defineComponent({ name: 'OtherPage', template: '<div class="other-page" />' })
const show = ref(true)
const Host = defineComponent({
  setup() {
    return () => h(KeepAlive, { include: ['MarketPage'] }, () =>
      show.value ? h(MarketPage) : h(OtherPage),
    )
  },
})

async function settle() {
  for (let i = 0; i < 20; i++) await flushPromises()
}

function triggerSection(wrapper: ReturnType<typeof mount>, key: string): void {
  const host = wrapper.find(`[data-section="${key}"]`).element
  MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1]?.trigger(host)
}

function resetCounters(): void {
  c.overviewLoad = 0; c.overviewRefresh = 0
  c.limitLoad = 0; c.limitSectors = 0; c.limitSectorsRefresh = 0
  c.sentimentLoad = 0; c.sentimentRefresh = 0
  c.envLoad = 0; c.envRefresh = 0; c.calendarLoad = 0
  c.loadOrder = []
}

describe('MarketPage（懒加载与 KeepAlive）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    resetCounters()
    show.value = true
    MockIntersectionObserver.instances = []
    vi.stubGlobal('IntersectionObserver', MockIntersectionObserver)
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    mocks.getMarketStatus.mockResolvedValue({ code: 200, data: { is_trading: true, is_closed: false } })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('首次进入只展示占位，不加载全部区块', async () => {
    const wrapper = mount(Host)
    await settle()

    expect(wrapper.findAll('.section-placeholder')).toHaveLength(5)
    expect(c.loadOrder).toEqual([])
    wrapper.unmount()
  })

  it('区块进入视口后才加载，并按触发顺序串行执行', async () => {
    const wrapper = mount(Host)
    await settle()

    triggerSection(wrapper, 'sentiment')
    triggerSection(wrapper, 'overview')
    await settle()

    expect(c.loadOrder).toEqual(['sentiment', 'overview'])
    expect(wrapper.find('.sec-sentiment').exists()).toBe(true)
    expect(wrapper.find('.sec-overview').exists()).toBe(true)
    expect(wrapper.findAll('.section-placeholder')).toHaveLength(3)
    wrapper.unmount()
  })

  it('加载完成后移除占位高度类，避免卡片下方留白', async () => {
    const wrapper = mount(Host)
    await settle()
    const host = wrapper.find('[data-section="overview"]')
    expect(host.classes()).toContain('host-overview')

    triggerSection(wrapper, 'overview')
    await settle()

    expect(host.classes()).not.toContain('host-overview')
    expect(wrapper.find('.sec-overview').exists()).toBe(true)
    wrapper.unmount()
  })

  it('涨跌停区块串行加载行情与板块，不重复入队', async () => {
    const wrapper = mount(Host)
    await settle()

    triggerSection(wrapper, 'limitUpDown')
    triggerSection(wrapper, 'limitUpDown')
    await settle()

    expect(c.limitLoad).toBe(1)
    expect(c.limitSectors).toBe(1)
    expect(c.loadOrder).toEqual(['limit', 'sectors'])
    wrapper.unmount()
  })

  it('交易时段自动刷新只覆盖已加载区块', async () => {
    const wrapper = mount(Host)
    await settle()
    triggerSection(wrapper, 'overview')
    await settle()

    vi.advanceTimersByTime(180000)
    await settle()

    expect(c.overviewLoad).toBe(2)
    expect(c.overviewRefresh).toBe(1)
    expect(c.sentimentLoad).toBe(0)
    wrapper.unmount()
  })

  it('收盘时段不启动自动刷新', async () => {
    mocks.getMarketStatus.mockResolvedValue({ code: 200, data: { is_trading: false, is_closed: true } })
    const wrapper = mount(Host)
    await settle()
    triggerSection(wrapper, 'overview')
    await settle()

    vi.advanceTimersByTime(180000 * 2)
    await settle()

    expect(c.overviewLoad).toBe(1)
    expect(c.overviewRefresh).toBe(0)
    wrapper.unmount()
  })

  it('盘前进入后跨过开盘会自动刷新，收盘后停止刷新行情', async () => {
    mocks.getMarketStatus.mockResolvedValueOnce({ code: 200, data: { is_trading: false, is_closed: true } })
    const w = mount(Host)
    await settle()
    triggerSection(w, 'overview')
    await settle()
    vi.advanceTimersByTime(180000)
    await settle()
    expect(c.overviewLoad).toBe(2)
    mocks.getMarketStatus.mockResolvedValue({ code: 200, data: { is_trading: false, is_closed: true } })
    vi.advanceTimersByTime(180000)
    await settle()
    expect(c.overviewLoad).toBe(2)
    w.unmount()
  })

  it('回到页面重新向服务取数，不强制清除市场环境缓存', async () => {
    const w = mount(Host)
    await settle()
    triggerSection(w, 'env')
    await settle()
    show.value = false
    await settle()
    show.value = true
    await settle()
    expect(c.envLoad).toBe(2)
    expect(c.envRefresh).toBe(0)
    w.unmount()
  })

  it('切走后清理定时器和观察器，再推进时间不刷新', async () => {
    const wrapper = mount(Host)
    await settle()
    triggerSection(wrapper, 'overview')
    await settle()
    const observer = MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1]

    show.value = false
    await nextTick()

    expect(observer?.disconnect).toHaveBeenCalled()
    vi.advanceTimersByTime(180000 * 2)
    await settle()
    expect(c.overviewLoad).toBe(1)
    wrapper.unmount()
  })

  it('切走前刚入队但尚未开始的区块不再加载', async () => {
    const wrapper = mount(Host)
    await settle()

    triggerSection(wrapper, 'overview')
    show.value = false
    await nextTick()
    await settle()

    expect(c.overviewLoad).toBe(0)
    wrapper.unmount()
  })

  it('说明 QMT 盘中统计和历史快照的时间口径', async () => {
    const wrapper = mount(Host)
    await settle()

    expect(wrapper.find('.mb-overview').exists()).toBe(false)
    expect(wrapper.find('.mb-picks').exists()).toBe(false)
    const note = wrapper.find('.page-note')
    expect(note.text()).toContain('盘中 QMT 快照')
    expect(note.text()).toContain('历史快照标注保存日期')
    expect(note.text()).toContain('盘后复盘')
    expect(note.text()).toContain('盘前晨报')
    wrapper.unmount()
  })
})
