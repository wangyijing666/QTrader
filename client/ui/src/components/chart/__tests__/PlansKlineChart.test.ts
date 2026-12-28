/**
 * PlansKlineChart 组件测试 — 「默认进入不绘制」回归（2026-09-24）
 *
 * 背景（用户反馈）：交易计划页的 K 线图**默认进入是空白的，侧边栏切走再切回才显示**。
 *
 * 根因：组件只有 `watch(() => [code, planDetail])` 且**没有 immediate**，而计划页那张卡是
 * `v-if="planDetail"` —— 组件正是在"数据到位"那一刻才被创建，props 在挂载时就已存在，
 * 于是 watch 注册后永远不会触发：实测默认进入 **0 次** `/kline` 请求、容器 630×400 但无
 * canvas；切页回来时 `onActivated` 重新 loadPlans() 让 `planDetail` 换了对象引用，
 * watch 才被触发画出图。
 *
 * 因此本文件的**核心断言**是：带着已有 props 挂载 → 必须立刻请求并绘制。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// ─── Mock ECharts ──────────────────────────────────────────────────────
const mockChart = {
  setOption: vi.fn(),
  clear: vi.fn(),
  dispose: vi.fn(),
  resize: vi.fn(),
  on: vi.fn(),
  off: vi.fn(),
}

vi.mock('echarts', () => ({
  init: vi.fn(() => mockChart),
  default: { init: vi.fn(() => mockChart) },
}))

// ─── Mock K 线接口 ─────────────────────────────────────────────────────
const mocks = vi.hoisted(() => ({ getKline: vi.fn() }))
vi.mock('@/api/market', () => ({ getKline: mocks.getKline }))

import PlansKlineChart from '../PlansKlineChart.vue'
import type { PlanPreview } from '@/types'

const KLINE = {
  code: '603178.SH',
  dates: ['20260901', '20260902', '20260903'],
  open: [15.5, 15.8, 16.0],
  close: [15.8, 16.0, 16.02],
  high: [15.9, 16.1, 16.2],
  low: [15.4, 15.7, 15.9],
}

const PLAN: NonNullable<PlanPreview['plan']> = {
  conditions_version: 1,
  target_weight: '12%',
  take_profit: [{ kind: 'price_threshold', price: '19.00', condition: '股价上涨至19.00元', action: '减仓' }],
  stop_loss: [{ kind: 'price_threshold', price: '16.50', condition: '股价下跌至16.50元', action: '止损' }],
  add_plan: [
    { kind: 'price_threshold', price: '16.00', type: '回调', condition: '回调至16.00元', action: '加仓' },
    { kind: 'manual_check', condition: '收盘站上 20 元且放量', action: '复核' },
  ],
}

function mountChart(props: {
  code?: string
  planDetail?: typeof PLAN | null
} = {}) {
  return mount(PlansKlineChart, {
    props: {
      code: props.code ?? '603178.SH',
      planDetail: props.planDetail === undefined ? PLAN : props.planDetail,
    },
  })
}

describe('PlansKlineChart（默认进入即绘制）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getKline.mockResolvedValue({ code: 200, data: KLINE })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('**回归**：带着已存在的 props 挂载 → 立刻请求 K 线并绘制（不再需要切页）', async () => {
    const wrapper = mountChart()
    expect(wrapper.find('.kline-container').exists()).toBe(true)
    // 关键：此前这里是 0 —— 请求根本没发出去
    expect(mocks.getKline).toHaveBeenCalledWith('603178.SH', 120)
    await flushPromises()
    expect(mockChart.setOption).toHaveBeenCalledTimes(1)
  })

  it('绘制内容包含 K 线 + MA20/MA60 + 计划位标线', async () => {
    const wrapper = mountChart()
    await flushPromises()
    const opt = mockChart.setOption.mock.calls[0][0]
    expect(opt.series.map((s: any) => s.name)).toEqual(['K线', 'MA20', 'MA60'])
    expect(opt.title.text).toContain('603178.SH')
    // 止盈 19 / 止损 16.5 / 加仓 16 三条 markLine
    expect(opt.series[0].markLine.data).toHaveLength(3)
    expect(opt.series[0].markLine.data.map((m: any) => m.yAxis))
      .toEqual([19, 16.5, 16])
    wrapper.unmount()
  })

  it('旧计划原文的价格不画成提醒线', async () => {
    mountChart({ planDetail: { ...PLAN, conditions_version: undefined } })
    await flushPromises()
    expect(mockChart.setOption.mock.calls[0][0].series[0].markLine.data).toEqual([])
  })

  it('缺 code 或缺计划时不请求、不绘制', async () => {
    const w1 = mountChart({ planDetail: null })
    await flushPromises()
    expect(mocks.getKline).not.toHaveBeenCalled()
    expect(mockChart.setOption).not.toHaveBeenCalled()
    w1.unmount()

    vi.clearAllMocks()
    mocks.getKline.mockResolvedValue({ code: 200, data: KLINE })
    const w2 = mountChart({ code: '' })
    await flushPromises()
    expect(mocks.getKline).not.toHaveBeenCalled()
    w2.unmount()
  })

  it('props 变化（换股 / 计划刷新）时重新请求并重绘', async () => {
    const wrapper = mountChart()
    await flushPromises()
    expect(mockChart.setOption).toHaveBeenCalledTimes(1)

    await wrapper.setProps({ code: '600756.SH' })
    await flushPromises()
    expect(mocks.getKline).toHaveBeenLastCalledWith('600756.SH', 120)
    expect(mockChart.setOption).toHaveBeenCalledTimes(2)

    // 计划对象换引用（计划页 onActivated 重新拉取就是这个场景）
    await wrapper.setProps({ planDetail: { ...PLAN } })
    await flushPromises()
    expect(mockChart.setOption).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })

  it('接口无数据 / 异常时不崩（容器保留，不调 setOption）', async () => {
    mocks.getKline.mockResolvedValue({ code: 200, data: { dates: [] } })
    const w1 = mountChart()
    await flushPromises()
    expect(mockChart.setOption).not.toHaveBeenCalled()
    w1.unmount()

    vi.clearAllMocks()
    mocks.getKline.mockRejectedValue(new Error('bridge down'))
    const w2 = mountChart()
    await flushPromises()
    expect(w2.find('.kline-container').exists()).toBe(true)
    expect(mockChart.setOption).not.toHaveBeenCalled()
    w2.unmount()
  })

  it('卸载时释放实例与 ResizeObserver', async () => {
    const disconnect = vi.fn()
    class FakeRO {
      observe = vi.fn()
      disconnect = disconnect
    }
    vi.stubGlobal('ResizeObserver', FakeRO)

    const wrapper = mountChart()
    await flushPromises()
    expect(mockChart.dispose).not.toHaveBeenCalled()   // 首次绘制没有旧实例可释放
    wrapper.unmount()
    expect(disconnect).toHaveBeenCalled()
    expect(mockChart.dispose).toHaveBeenCalledTimes(1)
  })

  it('重绘前先释放旧实例（避免 echarts 重复 init 泄漏）', async () => {
    const wrapper = mountChart()
    await flushPromises()
    expect(mockChart.dispose).not.toHaveBeenCalled()

    await wrapper.setProps({ code: '600756.SH' })
    await flushPromises()
    expect(mockChart.dispose).toHaveBeenCalledTimes(1)  // 第二次绘制前 dispose
    wrapper.unmount()
  })

  it('容器尺寸变化时跟随 resize（同屏 AI 面板开合）', async () => {
    const holder: { cb: (() => void) | null } = { cb: null }
    class FakeRO {
      constructor(fn: () => void) { holder.cb = fn }
      observe = vi.fn()
      disconnect = vi.fn()
    }
    vi.stubGlobal('ResizeObserver', FakeRO)

    const wrapper = mountChart()
    await flushPromises()
    const before = mockChart.resize.mock.calls.length
    holder.cb?.()
    expect(mockChart.resize.mock.calls.length).toBe(before + 1)
    wrapper.unmount()
  })

  it('环境无 ResizeObserver 时不报错（happy-dom 兜底）', async () => {
    vi.stubGlobal('ResizeObserver', undefined)
    const wrapper = mountChart()
    await flushPromises()
    expect(mockChart.setOption).toHaveBeenCalled()
    wrapper.unmount()
  })
})
