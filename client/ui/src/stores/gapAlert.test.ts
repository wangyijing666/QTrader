/**
 * gapAlert store 测试（46-SPEC 数据补充告警）
 *
 * 覆盖：init 幂等 / 有缺口弹窗 / 无缺口不弹 / 空数据与异常边界 /
 * dismiss 会话级抑制（sessionStorage）/ 重新 check 可恢复。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import type { DataGapReport } from '@/types'

const getDataGapsMock = vi.fn()
vi.mock('@/api/tasks', () => ({
  getDataGaps: (...args: any[]) => getDataGapsMock(...args),
}))

import { useGapAlertStore, GAP_DISMISS_KEY } from './gapAlert'

function report(over: Partial<DataGapReport> = {}): DataGapReport {
  return {
    checked_at: '2026-09-23 17:25:00',
    expected_date: '2026-09-23',
    has_gap: true,
    gap_count: 1,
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
    ],
    message: '检测到 1 项数据待补充（软件关闭期间漏采）',
    ...over,
  }
}

describe('gapAlertStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    getDataGapsMock.mockReset()
    sessionStorage.clear()
  })

  afterEach(() => {
    sessionStorage.clear()
  })

  it('init 拉取报告后暴露缺口与可见性', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()

    expect(getDataGapsMock).toHaveBeenCalledTimes(1)
    expect(store.hasGap).toBe(true)
    expect(store.visible).toBe(true)
    expect(store.report?.gaps[0].task_key).toBe('kline')
  })

  it('init 幂等（重复调用只拉一次）', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    await store.init()
    expect(getDataGapsMock).toHaveBeenCalledTimes(1)
  })

  it('无缺口时不弹窗', async () => {
    getDataGapsMock.mockResolvedValue({
      code: 200,
      data: report({ has_gap: false, gap_count: 0, gaps: [], message: '数据完整' }),
    })
    const store = useGapAlertStore()
    await store.init()
    expect(store.hasGap).toBe(false)
    expect(store.visible).toBe(false)
  })

  it('接口异常时静默（不弹窗、不抛错）', async () => {
    getDataGapsMock.mockRejectedValue(new Error('network'))
    const store = useGapAlertStore()
    await expect(store.init()).resolves.toBeUndefined()
    expect(store.report).toBeNull()
    expect(store.visible).toBe(false)
    expect(store.loading).toBe(false)
  })

  it('返回 data 为空（null/undefined）时不崩溃', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: undefined })
    const store = useGapAlertStore()
    await store.init()
    expect(store.report).toBeNull()
    expect(store.hasGap).toBe(false)
    expect(store.visible).toBe(false)
  })

  it('has_gap 为真但 gaps 为空时不弹窗（避免空清单弹窗）', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report({ has_gap: true, gaps: [] }) })
    const store = useGapAlertStore()
    await store.init()
    expect(store.hasGap).toBe(false)
  })

  it('dismiss 后本会话不再弹，并写入 sessionStorage', async () => {
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    store.dismiss()

    expect(store.visible).toBe(false)
    expect(sessionStorage.getItem(GAP_DISMISS_KEY)).toBe('2026-09-23')
  })

  it('本会话已忽略同应采集日则不再弹（刷新页面场景）', async () => {
    sessionStorage.setItem(GAP_DISMISS_KEY, '2026-09-23')
    getDataGapsMock.mockResolvedValue({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    expect(store.hasGap).toBe(true)
    expect(store.visible).toBe(false)
  })

  it('应采集日推进后重新告知（次日/重启后）', async () => {
    sessionStorage.setItem(GAP_DISMISS_KEY, '2026-09-23')
    getDataGapsMock.mockResolvedValue({
      code: 200,
      data: report({ expected_date: '2026-09-24', gaps: [report().gaps[0]] }),
    })
    const store = useGapAlertStore()
    await store.init()
    expect(store.visible).toBe(true)
  })

  it('check 可重新拉取（补采后刷新）', async () => {
    getDataGapsMock.mockResolvedValueOnce({ code: 200, data: report() })
    const store = useGapAlertStore()
    await store.init()
    expect(store.hasGap).toBe(true)

    getDataGapsMock.mockResolvedValueOnce({
      code: 200,
      data: report({ has_gap: false, gaps: [], gap_count: 0 }),
    })
    await store.check()
    expect(store.hasGap).toBe(false)
    expect(getDataGapsMock).toHaveBeenCalledTimes(2)
  })
})
