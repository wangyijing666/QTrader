/**
 * alert store 测试（29-SPEC 交易计划触发提醒）
 * 队列/去重/dismiss/init 幂等；WS 句柄用 mock，不依赖真实连接。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises } from '@vue/test-utils'
import type { PlanAlertMsg } from '@/types'

// mock WS（init 只做订阅注册，不断真实连接）
vi.mock('@/api/ws', () => ({
  marketWS: { on: vi.fn(() => () => {}) },
}))

import { useAlertStore } from './alert'
import { useHoldingsStore } from './holdings'
import { marketWS } from '@/api/ws'

function alert(id: string, over: Partial<PlanAlertMsg> = {}): PlanAlertMsg {
  return {
    alert_id: id,
    stock_code: '603678.SH',
    trigger_type: 'stop_loss',
    label: '止损',
    trigger_text: '若股价跌破 46.00 元 → 清仓止损',
    price: 46.0,
    last_price: 45.98,
    ...over,
  }
}

function unread(ids: string[], hasMore = false, day = '2026-08-24'): Response {
  return { ok: true, json: async () => ({ code: 200, account_revision: 'account-a', data: { alert_date: day, has_more: hasMore,
    alerts: ids.map(id => ({ ...alert(id), trigger_price: 46, status: 'fired', fired_at: day + 'T10:11:48' })) } }) } as Response
}

describe('alertStore', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] })
    vi.setSystemTime(new Date('2026-08-24T10:12:00+08:00'))
    setActivePinia(createPinia())
    vi.clearAllMocks()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(unread([])))
  })

  afterEach(() => {
    useAlertStore().$dispose()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('push 入队且同 alert_id 去重', () => {
    const store = useAlertStore()
    store.push(alert('a1'))
    store.push(alert('a1'))
    store.push(alert('a2', { trigger_type: 'take_profit', label: '止盈' }))
    expect(store.queue.length).toBe(2)
    expect(store.current()?.alert_id).toBe('a1')
    expect(store.current()?.label).toBe('止损')
  })

  it('dismiss 后立即清除且本会话不再弹', () => {
    const store = useAlertStore()
    store.push(alert('a1'))
    store.dismiss('a1')
    expect(store.current()).toBeNull()
    store.push(alert('a1'))
    expect(store.queue.length).toBe(0)
  })

  it('init 只注册一次 WS 订阅和重连补读', () => {
    const store = useAlertStore()
    store.init()
    store.init()
    expect(marketWS.on).toHaveBeenCalledTimes(3)
    expect(marketWS.on).toHaveBeenCalledWith('reconnected', expect.any(Function))
    expect(marketWS.on).toHaveBeenCalledWith('plan_alert', expect.any(Function))
    expect(marketWS.on).toHaveBeenCalledWith('tactics_alert', expect.any(Function))
  })

  it('tactics_alert 映射入队（盘中偏强）', () => {
    const store = useAlertStore()
    store.init()
    const handler = (marketWS.on as any).mock.calls
      .find((c: any[]) => c[0] === 'tactics_alert')[1]
    handler({ type: 'alert', data: { alert_id: 'x1', stock_code: '600000.SH',
      stock_name: '浦发银行', bias: 'strong', basis: '多因子一致看多', last_price: 10.5 } })
    expect(store.queue.length).toBe(1)
    expect(store.current()?.label).toBe('盘中偏强')
    expect(store.current()?.last_price).toBe(10.5)
  })

  it('WS 通知合并后只补读当前账户未读，不展示迟到推送内容并按编号去重', async () => {
    const store = useAlertStore()
    store.init()
    await flushPromises()
    const handler = vi.mocked(marketWS.on).mock.calls.find(c => c[0] === 'plan_alert')![1]
    vi.mocked(fetch).mockResolvedValueOnce(unread(['ws1', 'ws1']))
    handler({ type: 'alert', data: alert('other-account') })
    handler({ type: 'heartbeat', data: {} })
    handler({ type: 'alert', data: alert('ws1') })
    expect(store.current()).toBeNull()
    await vi.advanceTimersByTimeAsync(100)
    expect(store.queue.map(a => a.alert_id)).toEqual(['ws1'])
    expect(store.current()?.fired_at).toBe('2026-08-24T10:11:48')
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(vi.mocked(fetch).mock.calls[1][0]).toBe('/api/local/plans/alerts?status=fired&limit=50')
  })

  it('连续 51 条未读查完本批再取下一批，最后一条已读后不再重复请求', async () => {
    const store = useAlertStore()
    const ids = Array.from({ length: 50 }, (_, i) => 'a' + i)
    vi.mocked(fetch).mockResolvedValueOnce(unread(ids, true))
    await store.fetchHistory()
    for (const id of ids.slice(0, 49)) await store.dismiss(id)
    expect(fetch).toHaveBeenCalledTimes(50)
    vi.mocked(fetch).mockResolvedValueOnce(unread([])).mockResolvedValueOnce(unread(['a50']))
    await store.dismiss('a49')
    expect(store.current()?.alert_id).toBe('a50')
    await store.dismiss('a50')
    expect(store.current()).toBeNull()
    expect(fetch).toHaveBeenCalledTimes(53)
  })

  it('跨北京时间零点立即清空昨日队列和失败回执，忽略迟到响应并读取新日', async () => {
    vi.setSystemTime(new Date('2026-08-24T15:59:59.900Z'))
    const store = useAlertStore()
    vi.mocked(fetch).mockResolvedValueOnce(unread(['a', 'b']))
    store.init()
    await flushPromises()
    vi.mocked(fetch).mockRejectedValueOnce(new Error('断开'))
    await store.dismiss('a')
    expect(store.ackError).toBeTruthy()
    let finish!: () => void
    vi.mocked(fetch).mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve(unread(['stale']))
    })).mockResolvedValueOnce(unread([], false, '2026-08-25'))
    const delayed = store.fetchHistory()
    await vi.advanceTimersByTimeAsync(250)
    finish()
    await delayed
    expect(store.current()).toBeNull()
    expect(store.dismissed.size).toBe(0)
    expect(store.ackError).toBe('')
    expect(store.historyError).toBe('')
    expect(fetch).toHaveBeenCalledTimes(4)
    store.$dispose()
    await vi.advanceTimersByTimeAsync(86400001)
    expect(fetch).toHaveBeenCalledTimes(4)
  })

  it('重连对齐服务端未读集合并保留独立战术提示，关闭已过期告警不反复重试', async () => {
    const store = useAlertStore()
    vi.mocked(fetch).mockResolvedValueOnce(unread(['gone', 'a2']))
    store.init()
    await flushPromises()
    store.push(alert('t', { trigger_type: 'tactics' }))
    vi.mocked(fetch).mockResolvedValueOnce(unread(['a2']))
    vi.mocked(marketWS.on).mock.calls.find(c => c[0] === 'reconnected')![1]({})
    await vi.advanceTimersByTimeAsync(100)
    expect(store.queue.map(a => a.alert_id)).toEqual(['a2', 't'])
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 404, json: async () => ({
      code: 404, data: { reason_code: 'alert_out_of_scope' },
    }) } as Response).mockResolvedValueOnce(unread(['b1']))
    await store.dismiss('a2')
    expect(store.ackError).toBe('')
    expect(store.queue.map(a => a.alert_id)).toEqual(['t', 'b1'])
  })

  it('不接受过期或无时间的未读响应并提示失败', async () => {
    const store = useAlertStore()
    vi.mocked(fetch).mockResolvedValueOnce(unread(['wrong-day'], false, '2026-08-23'))
    await store.fetchHistory()
    expect(store.current()).toBeNull()
    expect(store.historyError).toContain('告警')
    vi.mocked(fetch).mockResolvedValueOnce({ json: async () => ({ code: 200, account_revision: 'account-a', data: {
      alert_date: '2026-08-24', has_more: false, alerts: [{ ...alert('bad'), status: 'fired' }],
    } }) } as Response)
    await store.fetchHistory()
    expect(store.current()).toBeNull()
    expect(store.historyError).toContain('告警')
  })

  it('init 补弹当日未 ack 告警（页面后开不错过）', async () => {
    const store = useAlertStore()
    ;(fetch as any).mockResolvedValueOnce({
      json: async () => ({ code: 200, account_revision: 'account-a', data: { alert_date: '2026-08-24', has_more: false, alerts: [
        { alert_id: 'h1', stock_code: '600756.SH', trigger_type: 'stop_loss',
          trigger_text: '收盘跌破14.00元', trigger_price: 14.0, last_price: 13.92,
          plan_action: '全部止损离场', fired_at: '2026-08-24 10:11:48', status: 'fired' },
        { alert_id: 'h2', stock_code: '603178.SH', trigger_type: 'take_profit',
          trigger_text: '反弹至17.20', trigger_price: 17.2, last_price: 17.3,
          plan_action: '减仓', status: 'acked' },  // 已读不补弹
      ] } }),
    })
    await store.fetchHistory()
    expect(store.queue.length).toBe(1)
    expect(store.queue[0].alert_id).toBe('h1')
    expect(store.queue[0].label).toBe('止损')
    expect(store.queue[0].last_price).toBe(13.92)
  })

  it('WS 推送与补弹同 alert_id 去重', async () => {
    const store = useAlertStore()
    store.push(alert('dup1'))
    ;(fetch as any).mockResolvedValueOnce({
      json: async () => ({ code: 200, account_revision: 'account-a', data: { alert_date: '2026-08-24', has_more: false, alerts: [
        { alert_id: 'dup1', stock_code: '603678.SH', trigger_type: 'stop_loss',
          trigger_text: '跌破46.00', trigger_price: 46.0, last_price: 46.0,
          fired_at: '2026-08-24T10:20:00', status: 'fired' },
      ] } }),
    })
    await store.fetchHistory()
    expect(store.queue.length).toBe(1)
  })

  it('切换账户清空旧队列、已读标记和迟到补弹', async () => {
    const store = useAlertStore()
    const holdings = useHoldingsStore()
    let finish!: () => void
    vi.mocked(fetch).mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ json: async () => ({ code: 200, account_revision: 'account-a', data: { alert_date: '2026-08-24', has_more: false, alerts: [alert('old')] } }) } as Response)
    }))
    const delayed = store.fetchHistory()
    store.push(alert('closed'))
    store.push(alert('shown'))
    store.dismiss('closed')
    holdings.resetAccount()
    store.push(alert('new'))
    finish()
    await delayed
    expect(store.queue.map(a => a.alert_id)).toEqual(['new'])
    expect(store.dismissed.size).toBe(0)
  })

  it('新账户范围出现时不把它的提醒添加到旧账户资产', async () => {
    const store = useAlertStore()
    const holdings = useHoldingsStore()
    vi.mocked(fetch).mockResolvedValueOnce(unread(['before']))
    await store.fetchHistory()
    const result = await unread(['after']).json()
    vi.mocked(fetch).mockResolvedValueOnce({ json: async () => ({
      ...result, account_revision: 'account-b',
    }) } as Response)
    await store.fetchHistory()
    expect(store.queue).toEqual([])
    expect(holdings.accountVersion).toBeGreaterThan(0)
    vi.mocked(fetch).mockResolvedValueOnce({ json: async () => ({
      ...result, account_revision: 'account-b',
    }) } as Response)
    await store.fetchHistory()
    expect(store.queue.map(a => a.alert_id)).toEqual(['after'])
  })

  it('已读写入失败可重试，不能当成持久化成功', async () => {
    const store = useAlertStore()
    store.push(alert('a1'))
    vi.mocked(fetch).mockRejectedValueOnce(new Error('断开'))
    await store.dismiss('a1')
    expect(store.current()).toBeNull()
    expect(store.ackError).toContain('已读')
    await store.retryAcknowledgements()
    expect(store.ackError).toBe('')
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('已读响应挂起时设置请求超时，失败可以重试', async () => {
    const store = useAlertStore()
    store.push(alert('pending'))
    const signal = new AbortController()
    const timer = vi.spyOn(AbortSignal, 'timeout').mockReturnValueOnce(signal.signal)
    vi.mocked(fetch).mockImplementationOnce((_url, init) => new Promise((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new Error('确认超时')), { once: true })
    }))
    try {
      const waiting = store.dismiss('pending')
      expect(timer).toHaveBeenCalledWith(10000)
      signal.abort()
      await waiting
      expect(store.ackError).toContain('未保存')
      await store.retryAcknowledgements()
      expect(store.ackError).toBe('')
    } finally {
      timer.mockRestore()
    }
  })

  it('盘中战术提醒没有计划记录，不误发已读请求', () => {
    const store = useAlertStore()
    store.push(alert('t1', { trigger_type: 'tactics' }))
    store.dismiss('t1')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('历史读取失败可重试，缺失价格保留缺失状态', async () => {
    const store = useAlertStore()
    vi.mocked(fetch).mockResolvedValueOnce({ json: async () => ({ code: 503, msg: '读取失败' }) } as Response)
    await store.fetchHistory()
    expect(store.historyError).toContain('告警')
    vi.mocked(fetch).mockResolvedValueOnce({ json: async () => ({ code: 200, account_revision: 'account-a', data: {
      alert_date: '2026-08-24', has_more: false,
      alerts: [{ ...alert('historical'), status: 'fired', fired_at: '2026-08-24T10:11:00', trigger_price: null, last_price: null }],
    } }) } as Response)
    await store.fetchHistory()
    expect(store.historyError).toBe('')
    expect(store.current()?.price).toBeNull()
    expect(store.current()?.last_price).toBeNull()
  })

  it('dismiss 调用后端 ack（刷新不再补弹）', async () => {
    const store = useAlertStore()
    store.push(alert('a1'))
    store.dismiss('a1')
    expect(fetch).toHaveBeenCalledWith('/api/local/plans/alerts/a1',
      expect.objectContaining({ method: 'POST', signal: expect.any(AbortSignal) }))
    expect(store.queue.length).toBe(0)
  })
})
