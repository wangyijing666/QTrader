/**
 * ChatTurnProcess 组件测试
 *
 * 覆盖：来源与时效证据展示、无证据字段时保持原有渲染、空数据边界不崩溃。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'

import ChatTurnProcess from '../ChatTurnProcess.vue'
import type { ChatProgressEntry } from '@/types'

const ENTRY: ChatProgressEntry = {
  id: 'tool-1',
  title: '市场概览',
  state: 'done',
  summary: '市场快照截至 2026-12-22。',
  tool: {
    name: 'get_market_overview',
    purpose: '核对市场快照',
    parameters: [{ label: '交易日', value: '2026-12-22' }],
    duration_ms: 1200,
    data_source: 'qmt_shared',
    freshness_status: 'reference',
    freshness_as_of: '2026-12-22',
  },
}

describe('ChatTurnProcess', () => {
  it('展开工具明细时展示数据来源与时效证据', () => {
    const wrapper = mount(ChatTurnProcess, { props: { entries: [ENTRY] } })
    const text = wrapper.text()

    expect(text).toContain('市场概览')
    expect(text).toContain('已返回')
    expect(text).toContain('数据来源')
    expect(text).toContain('QMT 共享行情')
    expect(text).toContain('时效')
    expect(text).toContain('可按日期引用（截至 2026-12-22）')
    expect(text).toContain('交易日')
  })

  it('没有证据字段的旧记录保持原有字段与状态', () => {
    const legacy: ChatProgressEntry = {
      id: 'tool-2', title: '历史行情', state: 'done',
      tool: { name: 'fin_base_stock_indicator_query', parameters: [{ label: '代码', value: '600519' }] },
    }
    const wrapper = mount(ChatTurnProcess, { props: { entries: [legacy] } })

    expect(wrapper.text()).toContain('600519')
    expect(wrapper.text()).not.toContain('数据来源')
    expect(wrapper.text()).not.toContain('时效')
  })

  it('空 entries 与空 tools 不渲染内容也不报错', () => {
    const empty = mount(ChatTurnProcess, { props: { entries: [], tools: null } })
    expect(empty.find('.activity-log').exists()).toBe(false)

    const archived = mount(ChatTurnProcess, {
      props: { tools: [{ name: 'get_market_overview', label: '市场概览', args: {}, done: true, ok: true }] },
    })
    expect(archived.text()).toContain('市场概览')
    expect(archived.text()).not.toContain('数据来源')
  })
})
