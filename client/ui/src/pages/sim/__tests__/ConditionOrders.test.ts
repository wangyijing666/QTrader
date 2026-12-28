/** 77-SPEC ConditionOrders 组件测试：渲染/空数据/挂载/撤销 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import ConditionOrders from '../ConditionOrders.vue'
import { getSimConditionOrders, addSimConditionOrder, cancelSimConditionOrder } from '@/api/sim'

vi.mock('@/api/sim', () => ({
  getSimConditionOrders: vi.fn(),
  addSimConditionOrder: vi.fn(),
  cancelSimConditionOrder: vi.fn(),
}))
const mockList = vi.mocked(getSimConditionOrders)
const mockAdd = vi.mocked(addSimConditionOrder)
const mockCancel = vi.mocked(cancelSimConditionOrder)

const ORDERS = [
  { id: 1, stock_code: '600519.SH', mount_id: 3, side: 'sell', cond_type: 'stop_loss',
    trigger_price: 12.5, qty_pct: 1, status: 'pending', triggered_at: null,
    triggered_price: null, source: 'manual', created_at: '2026-10-08T10:00:00' },
  { id: 2, stock_code: '600519.SH', mount_id: 3, side: 'buy', cond_type: 'breakout',
    trigger_price: 15.0, qty_pct: 0.5, status: 'triggered', triggered_at: '2026-10-08T14:30:00',
    triggered_price: 15.02, source: 'ai_plan', created_at: '2026-10-08T09:00:00' },
]

function mountC() {
  return mount(ConditionOrders, { props: { stockCode: '600519.SH', mountId: 3 } })
}

describe('ConditionOrders 条件单子表（77-SPEC）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockList.mockResolvedValue({ code: 200, data: { orders: ORDERS } } as never)
  })

  it('渲染条件单列表：方向/类型/状态中文化', async () => {
    const w = mountC()
    await flushPromises()
    const text = w.text()
    expect(text).toContain('止损')
    expect(text).toContain('突破买')
    expect(text).toContain('待触发')
    expect(text).toContain('已触发')
  })

  it('分页保留超过一页的所有有效单，并可撤销较早的一笔', async () => {
    const active = Array.from({ length: 25 }, (_, i) => ({ ...ORDERS[0], id: 25 - i }))
    mockList.mockResolvedValueOnce({ code: 200, data: { orders: [...active, { ...ORDERS[1], id: 26 }] } } as never)
    mockCancel.mockResolvedValueOnce({ code: 200, data: { id: 1 } } as never)
    const w = mountC()
    await flushPromises()
    expect(w.findAll('tbody tr')).toHaveLength(20)
    expect(w.text()).toContain('待触发 25 笔')
    await w.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    expect(w.findAll('tbody tr')).toHaveLength(6)
    await w.get('[aria-label="撤销条件单 1"]').trigger('click')
    await flushPromises()
    expect(mockCancel).toHaveBeenCalledWith(1)
    w.unmount()
  })

  it('空数据：不崩溃且显示「暂无条件单」', async () => {
    mockList.mockResolvedValue({ code: 200, data: { orders: [] } } as never)
    const w = mountC()
    await flushPromises()
    expect(w.text()).toContain('暂无条件单')
  })

  it('加载失败时无订单行，显示真实错误和重试入口，不能误报空单', async () => {
    mockList.mockRejectedValueOnce(new Error('服务连接中断'))
    const w = mountC()
    await flushPromises()
    expect(w.findAll('tbody tr')).toHaveLength(0)
    expect(w.get('[role=alert]').text()).toContain('服务连接中断')
    expect(w.text()).not.toContain('暂无条件单')
    await w.get('.cond-head button').trigger('click')
    await flushPromises()
    expect(w.find('[role=alert]').exists()).toBe(false)
    expect(w.findAll('tbody tr')).toHaveLength(2)
  })

  it('换挂载时清除旧输入，并丢弃相同标的旧挂载的延迟响应', async () => {
    let resolve!: (r: any) => void
    mockList.mockReturnValueOnce(new Promise(r => { resolve = r }))
    mockList.mockResolvedValueOnce({ code: 200, data: { orders: [] } })
    const w = mountC()
    await w.get('.cond-input').setValue('跌破 12.5 止损')
    await w.setProps({ mountId: 4 })
    await flushPromises()
    resolve({ code: 200, data: { orders: ORDERS } })
    await flushPromises()
    expect(mockList).toHaveBeenLastCalledWith('', 4)
    expect((w.get('.cond-input').element as HTMLInputElement).value).toBe('')
    expect(w.find('tbody').exists()).toBe(false)
    expect(w.text()).toContain('暂无条件单')
  })

  it('重复挂载显示服务端冲突，保留文本，仓位说明区分预算和可卖数量', async () => {
    mockAdd.mockRejectedValueOnce({ response: { data: { code: 409, error: '相同条件已有待触发单' } } })
    const w = mountC()
    await flushPromises()
    await w.get('.cond-input').setValue('跌破 12.5 止损')
    await w.get('.cond-btn.primary').trigger('click')
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('相同条件已有待触发单')
    expect((w.get('.cond-input').element as HTMLInputElement).value).toBe('跌破 12.5 止损')
    expect(w.text()).toContain('单笔预算')
    expect(w.text()).toContain('可卖')
    expect(w.text()).not.toContain('全仓')
  })

  it('可选收盘到期按布尔值提交，已过期行不可操作', async () => {
    mockList.mockResolvedValueOnce({ code: 200, data: { orders: [{ ...ORDERS[0], status: 'expired', expire_eod: 1 }] } } as never)
    mockAdd.mockResolvedValueOnce({ code: 200, data: { id: 7 } } as never)
    const w = mountC()
    await flushPromises()
    expect(w.get('tbody').text()).toContain('已过期')
    expect(w.find('.cond-btn.ghost').exists()).toBe(false)
    await w.get('input[type=checkbox]').setValue(true)
    await w.get('.cond-input').setValue('跌破 12.5 止损')
    await w.get('.cond-btn.primary').trigger('click')
    await flushPromises()
    expect(mockAdd).toHaveBeenCalledWith(expect.objectContaining({ expire_eod: true }))
  })

  it('撤销等待结果时防止重复，冲突后展示原因为准并核对列表', async () => {
    let resolve!: (r: any) => void
    mockCancel.mockReturnValueOnce(new Promise(r => { resolve = r }))
    const w = mountC()
    await flushPromises()
    const button = w.get('.cond-btn.ghost')
    await button.trigger('click')
    await button.trigger('click')
    expect(mockCancel).toHaveBeenCalledTimes(1)
    mockList.mockResolvedValueOnce({ code: 200, data: { orders: [] } })
    resolve({ code: 409, error: '条件单已过期' })
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('条件单已过期')
    expect(w.find('.cond-btn.ghost').exists()).toBe(false)
  })

  it('刷新失败保留上次结果但禁止撤销未核实的订单', async () => {
    const w = mountC()
    await flushPromises()
    mockList.mockResolvedValueOnce({ code: 503, error: '日历无法核验', data: { orders: [] } })
    await w.get('.cond-head button').trigger('click')
    await flushPromises()
    expect(w.findAll('tbody tr')).toHaveLength(2)
    expect(w.get('[role=alert]').text()).toContain('日历无法核验')
    expect(w.get('.cond-btn.ghost').attributes('disabled')).toBeDefined()
  })

  it('文本挂单：输入「跌破 12.5 止损」→ addSimConditionOrder 收到 text', async () => {
    mockAdd.mockResolvedValue({ code: 200, data: { id: 9 } } as never)
    const w = mountC()
    await flushPromises()
    await w.find('.cond-input').setValue('跌破 12.5 止损')
    await w.find('.cond-btn.primary').trigger('click')
    await flushPromises()
    expect(mockAdd).toHaveBeenCalledWith(expect.objectContaining({
      stock_code: '600519.SH', text: '跌破 12.5 止损', mount_id: 3,
    }))
    expect(mockList).toHaveBeenCalledTimes(2) // 挂载后自动刷新
  })

  it('同一份挂单重试复用请求编号，成功后再次挂单使用新编号', async () => {
    mockAdd.mockRejectedValueOnce(new Error('连接中断')).mockResolvedValue({ code: 200, data: { id: 9 } } as never)
    const w = mountC()
    await flushPromises()
    for (let i = 0; i < 3; i++) {
      await w.find('.cond-input').setValue('跌破 12.5 止损')
      await w.find('.cond-btn.primary').trigger('click')
      await flushPromises()
    }
    const ids = mockAdd.mock.calls.map(([payload]) => payload.request_id)
    expect(ids[0]).toMatch(/^[a-f0-9]{32}$/)
    expect(ids[1]).toBe(ids[0])
    expect(ids[2]).not.toBe(ids[0])
  })

  it('撤销：pending 行点撤销 → cancelSimConditionOrder + 刷新', async () => {
    mockCancel.mockResolvedValue({ code: 200, data: { cancelled: true } } as never)
    const w = mountC()
    await flushPromises()
    await w.findAll('.cond-btn.ghost')[0].trigger('click')
    await flushPromises()
    expect(mockCancel).toHaveBeenCalledWith(1)
  })
})
