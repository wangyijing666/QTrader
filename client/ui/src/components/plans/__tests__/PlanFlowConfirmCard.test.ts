import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import PlanFlowConfirmCard from '../PlanFlowConfirmCard.vue'
import type { PlanFlowConfirm } from '@/types'

const CONFIRM: PlanFlowConfirm = {
  session_id: 'session-1',
  execution_id: 'exec-1', interrupt_id: 'int-1', stock_code: '600519.SH',
  preview: {
    action: 'reduce', confidence: 72, reason: '冲高回落', risk: '跌破均线',
    plan: {
      target_weight: '10%',
      take_profit: [{ condition: '1550', action: '减仓' }],
      stop_loss: [{ condition: '1450', action: '清仓' }],
      add_plan: [{ type: '回调', condition: '1420', action: '加仓' }],
    },
  },
}

describe('PlanFlowConfirmCard', () => {
  it('展示 TriggerFlow 预览与三态按钮', () => {
    const w = mount(PlanFlowConfirmCard, {
      props: { confirm: { ...CONFIRM, expires_at: '2026-11-13T21:20:00.000000' }, busy: false },
    })
    expect(w.text()).toContain('600519.SH 交易计划确认')
    expect(w.text()).toContain('2026-11-13 21:20:00（北京时间）')
    expect(w.text()).toContain('减仓')
    expect(w.text()).toContain('1550 → 减仓')
    expect(w.text()).toContain('确认写入')
    expect(w.text()).toContain('修改')
    expect(w.text()).toContain('取消')
  })

  it('修改后确认提交 preview_edited', async () => {
    const w = mount(PlanFlowConfirmCard, {
      props: { confirm: CONFIRM, busy: false },
    })
    await w.findAll('button').find(b => b.text() === '修改')!.trigger('click')
    const confidence = w.find('input[type="number"]')
    await confidence.setValue('81')
    const reason = w.findAll('textarea')[0]
    await reason.setValue('修正后的理由')
    await w.findAll('button').find(b => b.text() === '保存并确认')!.trigger('click')

    const emitted = w.emitted('confirmed')![0][0] as any
    expect(emitted.confidence).toBe(81)
    expect(emitted.reason).toBe('修正后的理由')
    expect(emitted.plan.take_profit).toEqual([{ kind: 'manual_check', condition: '1550', action: '减仓' }])
    await w.setProps({ busy: true })
    await w.setProps({ busy: false, error: '自动提醒价格不符合最小报价单位' })
    expect((w.findAll('textarea')[0].element as HTMLTextAreaElement).value).toBe('修正后的理由')
    expect(w.text()).toContain('保存并确认')
  })

  it('取消直接上抛且 busy 时按钮禁用', async () => {
    const w = mount(PlanFlowConfirmCard, {
      props: { confirm: CONFIRM, busy: true },
    })
    expect(w.findAll('button').every(b => b.attributes('disabled') !== undefined)).toBe(true)
    await w.unmount()

    const w2 = mount(PlanFlowConfirmCard, {
      props: { confirm: CONFIRM, busy: false },
    })
    await w2.findAll('button').find(b => b.text() === '取消')!.trigger('click')
    expect(w2.emitted('cancelled')).toBeTruthy()
  })

  it('空计划不崩溃', () => {
    const w = mount(PlanFlowConfirmCard, {
      props: {
        confirm: { session_id: 'session-1', execution_id: 'e', interrupt_id: 'i',
          preview: { action: 'hold', confidence: 0, reason: '', risk: '' } },
        busy: false,
      },
    })
    expect(w.text()).toContain('持有')
    expect(w.text()).toContain('确认写入')
    expect(w.find('details').exists()).toBe(false)
  })

  it('展示采集状态和可打开的原文，并且编辑时保留证据', async () => {
    const url = 'https://static.cninfo.com.cn/finalpage/2026-11-12/100.PDF'
    const w = mount(PlanFlowConfirmCard, {
      props: { busy: false, confirm: { ...CONFIRM, evidence: {
        kline_date: '2026-11-12', collected_on: '2026-11-13',
        statuses: { 联网公告: 'available', 研报: 'unavailable', 本地新闻: 'available', 策略信号: 'not_approved' },
        strategy_evaluations: [{ strategy_key: 'macd-cross', family: '趋势', review_ref: 'review-1',
          approved_revision: 'a'.repeat(64), status: 'revision_mismatch' }],
        disclosures: [{ title: '公告原文', date: '2026-11-12', url }],
        media_news: [{ title: '媒体原文', date: '2026-11-12', source: '媒体来源', url: 'https://example.com/story' },
          { title: '未附原文的线索', date: '2026-11-11', source: '' }],
      } } },
    })
    expect(w.get('summary').text()).toContain('2026-11-12')
    expect(w.get('details').text()).toContain('研报：不可用')
    expect(w.get('details').text()).toContain('本地新闻：有数据')
    expect(w.get('details').text()).toContain('正文未核实，仅供人工查阅')
    expect(w.get('details').text()).toContain('未附原文的线索（无可打开的原文入口）')
    expect(w.findAll('details a').map(a => a.attributes('href'))).toEqual([url, 'https://example.com/story'])
    expect(w.get('details').text()).toContain('策略信号：无匹配审核版本')
    expect(w.get('details').text()).toContain('macd-cross（趋势）：版本未获审核')
    expect(w.get('details a').attributes('href')).toBe(url)
    await w.findAll('button').find(b => b.text() === '修改')!.trigger('click')
    expect(w.get('details a').text()).toBe('公告原文')
  })
})
