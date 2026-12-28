import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const push = vi.fn()
vi.mock('vue-router', () => ({
  useRouter: () => ({ push }),
}))

vi.mock('@/components/common/Modal.vue', () => ({
  default: {
    name: 'Modal',
    template: '<div v-if="show" class="modal-stub"><slot /></div>',
    props: ['show', 'title'],
  },
}))

import PlanAlertModal from '../PlanAlertModal.vue'
import { useAlertStore } from '@/stores/alert'

describe('PlanAlertModal', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ json: async () => ({}) }))
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('does not render when no current alert', () => {
    const wrapper = mount(PlanAlertModal)
    expect(wrapper.find('.modal-stub').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders alert content when current alert exists', () => {
    const store = useAlertStore()
    store.push({
      alert_id: 'a1',
      stock_code: '600519.SH',
      trigger_type: 'stop_loss',
      label: '止损',
      trigger_text: '若股价跌破 1800 元',
      price: 1800,
      last_price: 1795,
    })
    const wrapper = mount(PlanAlertModal)
    expect(wrapper.find('.modal-stub').exists()).toBe(true)
    expect(wrapper.text()).toContain('止损')
    expect(wrapper.text()).toContain('600519')
    wrapper.unmount()
  })

  it('触发价缺失显示待核实，不用零元，也不把过往价格称为现价', async () => {
    const store = useAlertStore()
    store.push({
      alert_id: 'n1', stock_code: '600519.SH', trigger_type: 'stop_loss',
      label: '止损', trigger_text: '触发条件', price: null, last_price: 1795,
    })
    const wrapper = mount(PlanAlertModal)
    expect(wrapper.get('.alert-prices').text()).toContain('目标价 —')
    expect(wrapper.get('.alert-prices').text()).toContain('触发时价格 1795')
    store.historyError = '告警读取失败'
    await wrapper.vm.$nextTick()
    expect(wrapper.get('[role="alert"]').text()).toContain('告警读取失败')
    wrapper.unmount()
  })

  it('只合并同一股票、同一批次的计划提醒，确认后每个编号各写一次', async () => {
    const store = useAlertStore()
    const trigger = {
      alert_id: 'a', stock_code: '000001.SZ', trigger_type: 'stop_loss' as const, label: '止损',
      fired_at: '2026-12-18T10:12:12', trigger_text: '跌破观察价', price: 10, last_price: 9,
    }
    store.push(trigger)
    store.push({ ...trigger, alert_id: 'b', stock_code: '600519.SH', trigger_text: '其他标的' })
    store.push({ ...trigger, alert_id: 'c', trigger_type: 'add_plan', label: '加仓', trigger_text: '第二项条件' })
    store.push({ ...trigger, alert_id: 'd', fired_at: '2026-12-18T10:12:22', trigger_text: '下一次检查' })
    store.push({ ...trigger, alert_id: 't', trigger_type: 'tactics', trigger_text: '独立战术' })
    vi.mocked(fetch).mockResolvedValue({ ok: true, json: async () => ({ code: 200 }) } as Response)
    const w = mount(PlanAlertModal)
    expect(w.findAll('.alert-cond').map(row => row.text())).toEqual(['跌破观察价', '第二项条件'])
    expect(w.text()).toContain('2 项')
    await w.get('.alert-btn.primary').trigger('click')
    await flushPromises()
    expect(vi.mocked(fetch).mock.calls.map(call => call[0])).toEqual([
      '/api/local/plans/alerts/a', '/api/local/plans/alerts/c',
    ])
    expect(store.queue.map(a => a.alert_id)).toEqual(['b', 'd', 't'])
    expect(w.get('.alert-cond').text()).toBe('其他标的')
    w.unmount()
  })

  it('dismiss alert on known button click', async () => {
    const store = useAlertStore()
    store.push({
      alert_id: 'a2',
      stock_code: '603678.SH',
      trigger_type: 'take_profit',
      label: '止盈',
      trigger_text: '反弹至 50',
      price: 50,
      last_price: 51,
    })
    const wrapper = mount(PlanAlertModal)
    const btn = wrapper.find('.alert-btn.primary')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    expect(store.current()).toBeNull()
    wrapper.unmount()
  })

  // ── 六轮审查 P1-7：详情跳转统一走 normalizeStockCode，深市代码不被误补 .SH ──
  it('深市代码 000001 详情跳转使用 .SZ 后缀（修复前误补 .SH 导致空白页）', async () => {
    push.mockClear()
    const store = useAlertStore()
    store.push({
      alert_id: 'a3',
      stock_code: '000001',
      trigger_type: 'stop_loss',
      label: '止损',
      trigger_text: '跌破 10 元',
      price: 10,
      last_price: 9.9,
    })
    const wrapper = mount(PlanAlertModal)
    await wrapper.find('.alert-btn.secondary').trigger('click')
    expect(push).toHaveBeenCalledWith({ path: '/stock/000001.SZ' })
    wrapper.unmount()
  })

  it('已带后缀的告警代码原样大写跳转', async () => {
    push.mockClear()
    const store = useAlertStore()
    store.push({
      alert_id: 'a4',
      stock_code: '920001.bj',
      trigger_type: 'add_plan',
      label: '加仓',
      trigger_text: '回踩 12 元',
      price: 12,
      last_price: 12.1,
    })
    const wrapper = mount(PlanAlertModal)
    await wrapper.find('.alert-btn.secondary').trigger('click')
    expect(push).toHaveBeenCalledWith({ path: '/stock/920001.BJ' })
    wrapper.unmount()
  })

  it('无法识别的代码不跳转（不打开空白详情页）', async () => {
    push.mockClear()
    const store = useAlertStore()
    store.push({
      alert_id: 'a5',
      stock_code: '未知代码',
      trigger_type: 'stop_loss',
      label: '止损',
      trigger_text: '跌破 10 元',
      price: 10,
      last_price: 9.9,
    })
    const wrapper = mount(PlanAlertModal)
    await wrapper.find('.alert-btn.secondary').trigger('click')
    expect(push).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
