/**
 * StaleBadge 组件测试（spec 95 §2.5：兜底数据在展示处带「历史」徽标）
 *
 * 三件套：
 *   渲染  —— stale=true 时出现，文案含「历史数据」与规范化后的日期
 *   空态  —— stale=false / undefined / 无 props：不渲染、不崩
 *   交互  —— 悬浮说明（title）为来源语义，明示「非实时行情」
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import StaleBadge from '@/components/common/StaleBadge.vue'

function mountBadge(props: Record<string, unknown> = {}) {
  return mount(StaleBadge, { props })
}

describe('StaleBadge「历史」徽标', () => {
  it('stale=true 时渲染徽标，默认文案为「历史数据」', () => {
    const wrapper = mountBadge({ stale: true })
    const badge = wrapper.find('.stale-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('历史数据')
    // 无 as_of 时不显示空括号
    expect(badge.text()).not.toContain('截至')
  })

  it('as_of 为紧凑 8 位日期时格式化为 YYYY-MM-DD', () => {
    const wrapper = mountBadge({ stale: true, asOf: '20260926' })
    expect(wrapper.find('.stale-badge').text()).toBe('历史数据（截至 2026-09-26）')
  })

  it('as_of 已是 YYYY-MM-DD 时原样展示', () => {
    const wrapper = mountBadge({ stale: true, asOf: '2026-10-16' })
    expect(wrapper.find('.stale-badge').text()).toContain('2026-10-16')
  })

  it('快照保存日使用归档口径', () => {
    const wrapper = mountBadge({ stale: true, asOf: '2026-12-05', dateBasis: 'snapshot_saved' })
    const badge = wrapper.get('.stale-badge')
    expect(badge.text()).toBe('历史快照（保存于 2026-12-05）')
    expect(badge.attributes('aria-label')).toContain('保存于 2026-12-05')
  })

  it('label 可覆盖（账户类页面用「历史」）', () => {
    const wrapper = mountBadge({ stale: true, label: '历史' })
    expect(wrapper.find('.stale-badge').text()).toBe('历史')
  })

  it('title 明示「非实时行情」（区分职责：提示条说没连上，徽标说这块数据旧）', () => {
    const wrapper = mountBadge({ stale: true, asOf: '20260926' })
    const badge = wrapper.find('.stale-badge')
    expect(badge.attributes('title')).toContain('非实时行情')
    expect(badge.attributes('title')).toContain('2026-09-26')
    expect(badge.attributes('role')).toBe('note')
  })

  it('stale=false 时不渲染', () => {
    expect(mountBadge({ stale: false }).find('.stale-badge').exists()).toBe(false)
  })

  it('stale 缺省时不渲染', () => {
    expect(mountBadge().find('.stale-badge').exists()).toBe(false)
  })

  it('stale=undefined + asOf 有值时不渲染（stale 是唯一开关）', () => {
    expect(mountBadge({ stale: undefined, asOf: '20260926' }).find('.stale-badge').exists()).toBe(false)
  })

  it('asOf 为空串 / null 时不崩', () => {
    const empty = mountBadge({ stale: true, asOf: '' })
    expect(empty.find('.stale-badge').text()).toBe('历史数据')
    const nul = mountBadge({ stale: true, asOf: null })
    expect(nul.find('.stale-badge').text()).toBe('历史数据')
  })
})
