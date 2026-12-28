/**
 * DataGapAlertModal 测试（46-SPEC 数据补充提醒弹窗）
 *
 * 覆盖：无缺口不渲染 / 缺口渲染清单与应采集日 / 「去补充」跳对应数据分类 /
 * 「稍后处理」关闭且写会话抑制 / 空数据边界不崩溃。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import type { DataGapReport } from '@/types'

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

const getDataGapsMock = vi.fn()
vi.mock('@/api/tasks', () => ({
  getDataGaps: (...args: any[]) => getDataGapsMock(...args),
}))

import DataGapAlertModal from '../DataGapAlertModal.vue'
import { useGapAlertStore, GAP_DISMISS_KEY } from '@/stores/gapAlert'

function report(over: Partial<DataGapReport> = {}): DataGapReport {
  return {
    checked_at: '2026-09-23 17:25:00',
    expected_date: '2026-09-23',
    has_gap: true,
    gap_count: 2,
    gaps: [
      {
        task_key: 'kline',
        task_name: '全市场日K采集',
        kind: 'kline',
        last_date: '2026-09-21',
        expected_date: '2026-09-23',
        missing_days: ['2026-09-22', '2026-09-23'],
        missing_count: 2,
        message: '日K数据缺 2 个交易日（2026-09-22 ~ 2026-09-23），最后入库 2026-09-21',
        suggest: '到「数据中心」导入本机通达信日线',
      },
      {
        task_key: 'news',
        task_name: '全市场新闻采集',
        kind: 'task',
        last_date: '2026-09-21',
        expected_date: '2026-09-23',
        missing_days: ['2026-09-22', '2026-09-23'],
        missing_count: 2,
        message: '全市场新闻采集缺 2 个交易日（2026-09-22 ~ 2026-09-23），最后入库 2026-09-21',
        suggest: '到「数据中心 → 新闻」补采',
      },
    ],
    message: '检测到 2 项数据待补充（软件关闭期间漏采）',
    ...over,
  }
}

describe('DataGapAlertModal', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    getDataGapsMock.mockReset()
    push.mockClear()
    sessionStorage.clear()
  })

  afterEach(() => {
    sessionStorage.clear()
  })

  it('无缺口时不渲染弹窗', async () => {
    getDataGapsMock.mockResolvedValue({
      code: 200,
      data: report({ has_gap: false, gaps: [], gap_count: 0 }),
    })
    const store = useGapAlertStore()
    await store.init()
    const wrapper = mount(DataGapAlertModal)
    expect(wrapper.find('.modal-stub').exists()).toBe(false)
    wrapper.unmount()
  })

  it('有缺口时渲染清单与应采集日', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    const wrapper = mount(DataGapAlertModal)

    expect(wrapper.find('.modal-stub').exists()).toBe(true)
    // 标题通过 Modal 的 title prop 传入（stub 只渲染默认插槽）
    expect(wrapper.findComponent({ name: 'Modal' }).props('title')).toBe('数据补充提醒')
    expect(wrapper.text()).toContain('2026-09-23')
    expect(wrapper.text()).toContain('全市场日K采集')
    expect(wrapper.text()).toContain('全市场新闻采集')
    expect(wrapper.text()).toContain('缺 2 个交易日')
    expect(wrapper.findAll('.gap-item')).toHaveLength(2)
    wrapper.unmount()
  })

  it('未初始化（report 为空）时不渲染且不崩溃', () => {
    const wrapper = mount(DataGapAlertModal)
    expect(wrapper.find('.modal-stub').exists()).toBe(false)
    expect(wrapper.text()).toBe('')
    wrapper.unmount()
  })

  it('「去数据中心补日线」跳转数据中心并关闭弹窗', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    const wrapper = mount(DataGapAlertModal)

    await wrapper.find('.gap-btn.primary').trigger('click')
    expect(push).toHaveBeenCalledWith('/data-center')
    expect(store.visible).toBe(false)
    expect(sessionStorage.getItem(GAP_DISMISS_KEY)).toBe('2026-09-23')
    wrapper.unmount()
  })

  it('新闻缺口直达新闻分类', async () => {
    const data = report()
    data.gaps = data.gaps.filter(gap => gap.kind !== 'kline')
    getDataGapsMock.mockResolvedValue({ code: 200, data })
    await useGapAlertStore().init()
    const wrapper = mount(DataGapAlertModal)
    await wrapper.find('.gap-btn.primary').trigger('click')
    expect(push).toHaveBeenCalledWith('/data-center?dataset=news')
    wrapper.unmount()
  })

  it.each([['financial', '财务'], ['macro', '宏观'], ['report', '研报'], ['calendar', '财经日历'], ['catalyst', '催化剂']])('%s 缺口直达数据中心分类', async (key, label) => {
    const data = report()
    data.gaps = [{ ...data.gaps[1], task_key: key, task_name: `${label}采集` }]
    getDataGapsMock.mockResolvedValue({ code: 200, data })
    await useGapAlertStore().init()
    const wrapper = mount(DataGapAlertModal)
    const action = wrapper.get('.gap-btn.primary')
    expect(action.text()).toBe(`去数据中心补${label}`)
    await action.trigger('click')
    expect(push).toHaveBeenCalledWith(`/data-center?dataset=${key}`)
    wrapper.unmount()
  })

  it('「稍后处理」关闭弹窗（本会话不再弹）', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    const wrapper = mount(DataGapAlertModal)

    const later = wrapper.findAll('button').find(button => button.text() === '稍后处理')
    await later!.trigger('click')
    expect(push).not.toHaveBeenCalled()
    expect(store.visible).toBe(false)
    wrapper.unmount()
  })

  it('缺口条目缺少 suggest 字段时不崩溃', async () => {
    const broken = report()
    delete (broken.gaps[0] as any).suggest
    getDataGapsMock.mockResolvedValue({ code: 200, data: broken })
    const store = useGapAlertStore()
    await store.init()
    const wrapper = mount(DataGapAlertModal)
    expect(wrapper.findAll('.gap-item')).toHaveLength(2)
    wrapper.unmount()
  })
})
