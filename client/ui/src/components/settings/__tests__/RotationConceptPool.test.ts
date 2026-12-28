import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getConceptPool, getConceptDirectory, saveConceptPool } from '@/api/settings'
import RotationConceptPool from '../RotationConceptPool.vue'

vi.mock('@/api/settings', () => ({ getConceptPool: vi.fn(), getConceptDirectory: vi.fn(), saveConceptPool: vi.fn() }))
const first = { code: 'BK1128', name: 'CPO概念' }
const second = { code: 'BK1166', name: '低空经济' }
const state = { current: [first], scheduled: [first], effective_date: '2026-12-03', revision: 0 }
beforeEach(() => vi.resetAllMocks())

describe('公共重点概念池', () => {
  it('按目录代码选择并保存，显示次日生效时间', async () => {
    vi.mocked(getConceptPool).mockResolvedValue({ code: 200, data: state })
    vi.mocked(getConceptDirectory).mockResolvedValue({ code: 200, data: [first, second] })
    vi.mocked(saveConceptPool).mockResolvedValue({ code: 200, data: { ...state, scheduled: [first, second], revision: 1 } })
    const wrapper = mount(RotationConceptPool)
    await flushPromises()
    expect(wrapper.text()).toContain('当前生效 1 个概念')
    await wrapper.findAll('button').find(item => item.text().includes('从东方财富'))!.trigger('click')
    await flushPromises()
    await wrapper.get('#concept-candidate').setValue(second.code)
    await wrapper.findAll('button').find(item => item.text() === '添加')!.trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(saveConceptPool).toHaveBeenCalledWith([first.code, second.code], '2026-12-03', 0)
    expect(wrapper.get('[role=status]').text()).toContain('2026-12-03')
  })
  it('空响应和空名单有明确状态', async () => {
    vi.mocked(getConceptPool).mockRejectedValueOnce(new Error('日历未核验'))
      .mockResolvedValueOnce({ code: 200, data: state })
    const wrapper = mount(RotationConceptPool)
    await flushPromises()
    expect(wrapper.get('[role=alert]').text()).toContain('日历未核验')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.get('button[aria-label^="移除"]').trigger('click')
    expect(wrapper.get('[type=submit]').attributes('disabled')).toBeDefined()
  })
})
