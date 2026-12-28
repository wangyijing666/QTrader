/**
 * PlansPage KeepAlive 生命周期测试（P1-6 定时器泄漏修复）
 *
 * 背景：PlansPage 被 AppLayout 的 <KeepAlive :include> 缓存，切走时只触发
 * onDeactivated（不触发 onUnmounted）。修复前 30 秒实时价格定时器永不清理，
 * 用户进过一次「交易计划」页后每 30 秒请求一次 /portfolio。
 *
 * 断言要点：
 *   1. 激活期间每 30 秒刷新一次实时价格（定时器真的在跑）
 *   2. 切走后（deactivated）定时器被清理 → 再推进 90 秒不再发起任何请求
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, KeepAlive, ref, nextTick } from 'vue'

// ── 被 mock 的 API / store（hoisted，供 vi.mock 工厂引用） ──
const mocks = vi.hoisted(() => ({
  getPortfolioSummary: vi.fn(),
  getPlans: vi.fn(),
  updatePlanStatus: vi.fn(),
  getPlanFlowEligibility: vi.fn(),
  sendMessage: vi.fn(),
  getRecentReviews: vi.fn(),
  // `/plans?code=` 外部入口（盘后复盘页点明细行跳过来）用 route.query
  query: {} as Record<string, unknown>,
}))

vi.mock('@/api/account', () => ({ getPortfolioSummary: mocks.getPortfolioSummary }))
vi.mock('@/api/plans', () => ({
  getPlans: mocks.getPlans,
  updatePlanStatus: mocks.updatePlanStatus,
  getPlanFlowEligibility: mocks.getPlanFlowEligibility,
}))
vi.mock('@/api/reviews', () => ({ getRecentReviews: mocks.getRecentReviews }))
vi.mock('vue-router', () => ({ useRoute: () => ({ query: mocks.query }) }))
vi.mock('@/stores/chat', () => ({
  useChatStore: () => ({ streaming: false, planFlowBusy: false, sendMessage: mocks.sendMessage }),
}))
// K线图依赖 echarts，测试用占位
vi.mock('@/components/chart/PlansKlineChart.vue', () => ({
  default: { name: 'PlansKlineChart', template: '<div class="kline-stub" />', props: ['code', 'planDetail'] },
}))

import PlansPage from '../PlansPage.vue'
import { useHoldingsStore } from '@/stores/holdings'

const OtherPage = defineComponent({ name: 'OtherPage', template: '<div class="other-page" />' })

/** KeepAlive 宿主：show=false 时切走 PlansPage（触发 deactivated 而非 unmount） */
const show = ref(true)
const Host = defineComponent({
  setup() {
    return () => h(KeepAlive, { include: ['PlansPage'] }, () =>
      show.value ? h(PlansPage) : h(OtherPage),
    )
  },
})

function portfolioResponse() {
  return {
    code: 200, account_revision: 'account-a',
    data: {
      positions_ok: true,
      positions_verified: true,
      positions: [
        { stock_code: '600519.SH', stock_name: '贵州茅台', last_price: 1700, profit_ratio: 1.2, volume: 100 },
      ],
    },
  }
}

describe('PlansPage（KeepAlive 定时器清理）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    show.value = true
    // 只伪造 interval：setTimeout/setImmediate（VTU flushPromises）保持真实
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    mocks.query = {}
    mocks.getPortfolioSummary.mockResolvedValue(portfolioResponse())
    mocks.getPlans.mockResolvedValue({ code: 200, account_revision: 'account-a', data: { plans: [] } })
    mocks.getRecentReviews.mockResolvedValue({ code: 200, account_revision: 'account-a', data: { reviews: [] } })
    mocks.getPlanFlowEligibility.mockResolvedValue({
      code: 200, account_revision: 'account-a', data: { eligible: true, reasons: [], warnings: [], checked_at: '' },
    })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      json: async () => ({ code: 200, account_revision: 'account-a', data: { alerts: [] } }),
    }))
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('激活期间每 30 秒刷新一次实时价格', async () => {
    const wrapper = mount(Host)
    await flushPromises()
    // onActivated 内 loadPositions + 定时器启动
    const afterActivate = mocks.getPortfolioSummary.mock.calls.length
    expect(afterActivate).toBeGreaterThan(0)

    vi.advanceTimersByTime(30000)
    await flushPromises()
    expect(mocks.getPortfolioSummary.mock.calls.length).toBe(afterActivate + 1)

    vi.advanceTimersByTime(30000)
    await flushPromises()
    expect(mocks.getPortfolioSummary.mock.calls.length).toBe(afterActivate + 2)

    wrapper.unmount()
  })

  it('切走后定时器被清理：再推进 90 秒不再请求 /portfolio', async () => {
    const wrapper = mount(Host)
    await flushPromises()
    // 先确认定时器确实在跑（否则本用例是假阳性）
    const afterActivate = mocks.getPortfolioSummary.mock.calls.length
    vi.advanceTimersByTime(30000)
    await flushPromises()
    expect(mocks.getPortfolioSummary.mock.calls.length).toBe(afterActivate + 1)

    // 切走（KeepAlive 缓存 → 只触发 onDeactivated）
    show.value = false
    await nextTick()
    expect(wrapper.find('.other-page').exists()).toBe(true)

    const afterDeactivate = mocks.getPortfolioSummary.mock.calls.length
    vi.advanceTimersByTime(90000)
    await flushPromises()
    expect(mocks.getPortfolioSummary.mock.calls.length).toBe(afterDeactivate)

    // 切回后定时器重新启动（onActivated 会重建）
    show.value = true
    await nextTick()
    await flushPromises()
    vi.advanceTimersByTime(30000)
    await flushPromises()
    expect(mocks.getPortfolioSummary.mock.calls.length).toBe(afterDeactivate + 2)

    wrapper.unmount()
  })

  it('计划卡展示「最近复盘」：按 stock_code 匹配该股复盘结论（spec 55 前端入口）', async () => {
    mocks.getPlans.mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: {
        plans: [{
          stock_code: '600519.SH', stock_name: '贵州茅台', action: 'hold', confidence: 70,
          reason: '均线多头', risk: '回踩风险', plan_json: '{}', status: 'active',
          plan_date: '2026-09-23',
        }],
      },
    })
    mocks.getRecentReviews.mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: {
        reviews: [
          { review_date: '2026-09-23', stock_code: '600519.SH', stock_name: '贵州茅台',
            verdict: 'triggered', summary: '600519.SH 贵州茅台：触及 止盈（收 1700）',
            suggested_action: '执行计划', created_at: '2026-09-23 20:47:24' },
          { review_date: '2026-09-23', stock_code: '000001.SZ', stock_name: '平安银行',
            verdict: 'not_triggered', summary: '000001.SZ 平安银行：计划条件未触及',
            suggested_action: '维持观察', created_at: '2026-09-23 20:47:24' },
        ],
      },
    })
    const wrapper = mount(Host)
    await flushPromises()

    const line = wrapper.find('.review-line')
    expect(line.exists()).toBe(true)
    expect(wrapper.get('[role="status"]').text()).toContain('旧计划需重新确认后启用自动提醒：600519.SH')
    expect(line.text()).toContain('触及')
    expect(line.text()).toContain('执行计划')
    expect(line.text()).toContain('600519.SH')
    expect(line.text()).not.toContain('平安银行')   // 只贴当前选中股票的复盘
    wrapper.unmount()
  })

  it('账户失效时立即撤下旧持仓，失败响应不能恢复旧账户', async () => {
    const wrapper = mount(Host)
    await flushPromises()
    expect(wrapper.text()).toContain('贵州茅台')
    mocks.getPortfolioSummary.mockResolvedValue({ code: 503, data: null, msg: '正在重建连接' })
    useHoldingsStore().resetAccount(false)
    await flushPromises()
    expect(wrapper.text()).not.toContain('贵州茅台')
    expect(wrapper.text()).toContain('正在重建连接')
    wrapper.unmount()
  })

  it('标记已执行提交所见版本，冲突后显示重新加载的版本且不自动重提', async () => {
    const plan = { id: 8, stock_code: '600519.SH', stock_name: '贵州茅台', action: 'hold',
      reason: '旧版计划', risk: '', plan_json: '{}', status: 'active', plan_date: '2026-09-23', plan_version_id: 81 }
    mocks.getPlans.mockResolvedValueOnce({ code: 200, account_revision: 'account-a', data: { plans: [plan] } })
      .mockResolvedValueOnce({ code: 200, account_revision: 'account-a', data: {
        plans: [{ ...plan, reason: '新版计划', plan_version_id: 82 }],
      } })
    mocks.updatePlanStatus.mockRejectedValueOnce({ response: { status: 409, data: {
      code: 409, msg: '计划已更新，请核对最新版本', data: { reason_code: 'plan_version_conflict' },
    } } })
    const wrapper = mount(Host)
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text().includes('标记已执行'))!.trigger('click')
    await flushPromises()
    expect(mocks.updatePlanStatus).toHaveBeenCalledTimes(1)
    expect(mocks.updatePlanStatus).toHaveBeenCalledWith('600519.SH', 'executed', 81, 8)
    expect(wrapper.text()).toContain('请核对最新版本')
    expect(wrapper.text()).toContain('新版计划')
    expect(wrapper.text()).not.toContain('旧版计划')
    wrapper.unmount()
  })

  it('已过期计划可回看，但不显示执行、作废或实时价格提示', async () => {
    mocks.getPlans.mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: {
        plans: [{
          stock_code: '600519.SH', stock_name: '贵州茅台', action: 'hold', confidence: 70,
          reason: '原计划理由', risk: '', plan_json: '{}', status: 'expired',
          plan_date: '2026-09-30', expires_at: '2026-10-14 15:00:00',
        }],
      },
    })
    const wrapper = mount(Host)
    await flushPromises()

    expect(wrapper.text()).toContain('已过期')
    expect(wrapper.text()).toContain('2026-10-14 15:00')
    expect(wrapper.text()).toContain('原计划理由')
    expect(wrapper.find('.op-actions').exists()).toBe(false)
    expect(wrapper.find('.price-distance').exists()).toBe(false)
    wrapper.unmount()
  })

  it('没有对应复盘记录时不渲染复盘行（计划卡不留空行）', async () => {
    mocks.getPlans.mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: {
        plans: [{
          stock_code: '600519.SH', stock_name: '贵州茅台', action: 'hold', confidence: 70,
          reason: '理由', risk: '', plan_json: '{}', status: 'active', plan_date: '2026-09-23',
        }],
      },
    })
    mocks.getRecentReviews.mockResolvedValue({ code: 200, account_revision: 'account-a', data: { reviews: [] } })
    const wrapper = mount(Host)
    await flushPromises()

    expect(wrapper.find('.card-title').exists()).toBe(true)
    expect(wrapper.find('.review-line').exists()).toBe(false)
    wrapper.unmount()
  })

  it('/plans?code= 直接选中该股（盘后复盘页点明细行跳过来的入口，spec 55 §2.6）', async () => {
    // 该股不在持仓里也要能选中：currentPlan 取自 plans（不是 positions）
    mocks.query = { code: '002292.SZ' }
    mocks.getPlans.mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: {
        plans: [{
          stock_code: '002292.SZ', stock_name: '奥飞娱乐', action: 'reduce', confidence: 60,
          reason: '减仓', risk: '', plan_json: '{}', status: 'active', plan_date: '2026-08-26',
        }],
      },
    })
    mocks.getRecentReviews.mockResolvedValue({
      code: 200, account_revision: 'account-a',
      data: {
        reviews: [{
          review_date: '2026-09-23', stock_code: '002292.SZ', stock_name: '奥飞娱乐',
          verdict: 'triggered', summary: '002292.SZ 奥飞娱乐：触及 止盈（收 8.71，-4.60%）',
          suggested_action: '执行计划', created_at: '2026-09-24 02:25:11',
        }],
      },
    })
    const wrapper = mount(Host)
    await flushPromises()

    expect(wrapper.text()).toContain('奥飞娱乐')
    const line = wrapper.find('.review-line')
    expect(line.exists()).toBe(true)
    expect(line.text()).toContain('002292.SZ')
    wrapper.unmount()
  })
})
