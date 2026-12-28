import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getNewsWatchCoverage } from '@/api/dataCenter'
import NewsBackfillForm from '../NewsBackfillForm.vue'

vi.mock('@/api/dataCenter', () => ({ getNewsWatchCoverage: vi.fn() }))
const selection = { day: '2026-12-10', today: '2026-12-11' }
const props = { selection, disabled: false, revision: 0 }
const gap = { trade_date: selection.day, cutoff: selection.day + 'T09:48:00+08:00', watch_count: 7,
  pending_windows: 1, unverified_windows: 0, tail_missing: true, can_backfill: true, reason: '' }

beforeEach(() => vi.resetAllMocks())

describe('新闻补采选择', () => {
  it('月历日期预填两端，支持单股日期区间，拒绝倒置区间', async () => {
    const view = mount(NewsBackfillForm, { props })
    const start = view.get<HTMLInputElement>('[name=start_date]')
    expect(start.element.value).toBe(selection.day)
    await view.setProps({ selection: { ...selection, day: '2026-12-09' } })
    expect(start.element.value).toBe('2026-12-09')
    await view.get('[name=target]').setValue('stock')
    await view.get('[name=stock_code]').setValue('600519')
    await view.get('[name=end_date]').setValue('2026-12-08')
    await view.get('form').trigger('submit')
    expect(view.emitted('start')).toBeUndefined()
    await view.get('[name=end_date]').setValue('2026-12-10')
    await view.get('form').trigger('submit')
    expect(view.emitted('start')).toEqual([[{ news_kind: 'articles', stock_code: '600519',
      start_date: '2026-12-09', end_date: '2026-12-10' }]])
  })

  it('缺口预览与所选日期一致才允许补采，未核实的历史范围显示原因', async () => {
    vi.mocked(getNewsWatchCoverage).mockResolvedValueOnce({ code: 200, data: gap })
      .mockResolvedValueOnce({ code: 200, data: { ...gap, trade_date: '2026-12-09', pending_windows: 0,
        unverified_windows: 211, can_backfill: false, reason: '历史持仓未核实' } })
    const view = mount(NewsBackfillForm, { props })
    await view.get('[name=news_kind]').setValue('watch')
    await flushPromises()
    expect(view.text()).toContain('09:48')
    expect(view.text()).toContain('16:00')
    await view.get('form').trigger('submit')
    expect(view.emitted('start')).toEqual([[{ news_kind: 'watch', trade_date: selection.day }]])
    await view.get('[name=trade_date]').setValue('2026-12-09')
    await flushPromises()
    expect(view.text()).toContain('历史持仓未核实')
    expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
  })

  it('日期为空和读取失败时不提交，支持重新查询', async () => {
    vi.mocked(getNewsWatchCoverage).mockRejectedValueOnce(new Error('来源错误'))
      .mockResolvedValueOnce({ code: 200, data: gap })
    const view = mount(NewsBackfillForm, { props: { ...props, selection: { ...selection, day: '' } } })
    await view.get('[name=news_kind]').setValue('watch')
    expect(getNewsWatchCoverage).not.toHaveBeenCalled()
    expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
    await view.get('[name=trade_date]').setValue(selection.day)
    await flushPromises()
    expect(view.get('[role=alert]').text()).toContain('缺口')
    await view.get('button[type=button]').trigger('click')
    await flushPromises()
    expect(view.get('button[type=submit]').attributes('disabled')).toBeUndefined()
  })

  it('旧日期的迟到响应不会重新放开新日期的补采按钮', async () => {
    let finish!: (value: Awaited<ReturnType<typeof getNewsWatchCoverage>>) => void
    vi.mocked(getNewsWatchCoverage).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce({ code: 200, data: { ...gap, trade_date: '2026-12-09', pending_windows: 0,
        unverified_windows: 211, can_backfill: false, reason: '历史范围未核实' } })
    const view = mount(NewsBackfillForm, { props })
    await view.get('[name=news_kind]').setValue('watch')
    await view.get('[name=trade_date]').setValue('2026-12-09')
    await flushPromises()
    finish({ code: 200, data: gap })
    await flushPromises()
    expect(view.text()).toContain('历史范围未核实')
    expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
  })
})
