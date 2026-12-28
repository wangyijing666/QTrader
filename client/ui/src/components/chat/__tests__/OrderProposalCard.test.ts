/** OrderProposalCard：只展示交易风险告警，不提供下单或撤单动作。 */
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import OrderProposalCard from '../OrderProposalCard.vue'

const PROPOSAL = {
  alert_type: 'order' as const,
  stock_code: '600519.SH',
  stock_name: '贵州茅台',
  side: 'buy',
  qty: 100,
  price: 0,
  status: 'alert_only',
}

describe('OrderProposalCard', () => {
  it('展示交易详情与不可执行告警', () => {
    const wrapper = mount(OrderProposalCard, { props: { proposal: PROPOSAL } })
    const text = wrapper.text()
    expect(text).toContain('贵州茅台')
    expect(text).toContain('600519.SH')
    expect(text).toContain('买入')
    expect(text).toContain('100 股')
    expect(text).toContain('市价')
    expect(text).toContain('不会提交真实订单')
    expect(text).toContain('请在券商客户端手动处理')
    expect(wrapper.find('button.op-confirm').exists()).toBe(false)
    expect(wrapper.find('button.op-cancel').exists()).toBe(false)
    wrapper.unmount()
  })

  it('点击我知道了只关闭告警，不产生交易动作', async () => {
    const wrapper = mount(OrderProposalCard, { props: { proposal: PROPOSAL } })
    await wrapper.find('button.op-ack').trigger('click')
    expect(wrapper.emitted('resolved')).toBeTruthy()
    wrapper.unmount()
  })

  it('卖出方向与限价正确展示', () => {
    const wrapper = mount(OrderProposalCard, {
      props: { proposal: { ...PROPOSAL, side: 'sell', price: 1500.5 } },
    })
    expect(wrapper.text()).toContain('卖出')
    expect(wrapper.text()).toContain('¥1500.50')
    wrapper.unmount()
  })

  it('撤单告警展示委托信息，不显示任何执行按钮', () => {
    const wrapper = mount(OrderProposalCard, {
      props: { proposal: { alert_type: 'cancel', order_id: '12345', status: 'alert_only' } },
    })
    expect(wrapper.text()).toContain('撤单')
    expect(wrapper.text()).toContain('委托 12345')
    expect(wrapper.text()).toContain('不会提交真实订单或撤单')
    expect(wrapper.find('button.op-confirm').exists()).toBe(false)
    expect(wrapper.find('button.op-cancel').exists()).toBe(false)
    wrapper.unmount()
  })

  it('readonly 时只保留告警，不显示确认按钮', () => {
    const wrapper = mount(OrderProposalCard, {
      props: { proposal: PROPOSAL, readonly: true },
    })
    expect(wrapper.text()).toContain('不会提交真实订单')
    expect(wrapper.find('button.op-ack').exists()).toBe(false)
    wrapper.unmount()
  })
})
