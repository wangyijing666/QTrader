/**
 * 交易计划触发告警 store（29-SPEC）
 *
 * - 收到计划提醒或重连通知后，按当前账户和北京时间补读未读队列
 * - init 时拉取当日已 fired 告警补弹（页面刷新/后开页面不错过，SPE 30 补弹闭环）
 * - dismiss 后本会话不再弹，并调用 ack API 标记已读（刷新后不重复补弹）
 */
import { computed, onScopeDispose, ref, watch } from 'vue'
import { useHoldingsStore } from './holdings'
import { defineStore } from 'pinia'
import { marketWS } from '@/api/ws'
import type { PlanAlertMsg } from '@/types'

/** 与计划监控使用相同的北京时间自然日，浏览器系统时区不参与判定。 */
function alertDay(): string {
  return new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10)
}

const LABEL_MAP: Record<string, string> = {
  take_profit: '止盈',
  stop_loss: '止损',
  add_plan: '加仓',
}

function alertPrice(value: unknown): number | null {
  if (typeof value !== 'number' && typeof value !== 'string') return null
  const price = Number(value)
  return Number.isFinite(price) && price > 0 ? price : null
}

export const useAlertStore = defineStore('alert', () => {
  const queue = ref<PlanAlertMsg[]>([])
  const dismissed = ref<Set<string>>(new Set())
  const holdings = useHoldingsStore()
  const historyError = ref('')
  const failedAcks = ref(new Set<string>())
  const ackError = computed(() => failedAcks.value.size
    ? `${failedAcks.value.size} 条提醒已在本页关闭，已读状态未保存，刷新后可能再次显示。` : '')
  const retrying = ref(false)
  const unsubscribe: Array<() => void> = []
  let historyRequest = 0
  let inited = false
  let scope = 0
  let today = alertDay()
  let hasMore = false
  let midnight: ReturnType<typeof setTimeout> | undefined
  let notification: ReturnType<typeof setTimeout> | undefined

  function clearScope() {
    ++scope
    ++historyRequest
    clearTimeout(notification)
    notification = undefined
    today = alertDay()
    hasMore = false
    queue.value = []
    dismissed.value.clear()
    failedAcks.value.clear()
    historyError.value = ''
    retrying.value = false
  }

  function scheduleMidnight() {
    clearTimeout(midnight)
    const next = Date.parse(today + 'T00:00:00+08:00') + 86400000
    midnight = setTimeout(() => {
      clearScope()
      scheduleMidnight()
      void fetchHistory()
    }, Math.max(1, next - Date.now()))
  }

  /** 只利用通知触发补读，不从推送或旧标签直接采纳计划内容。 */
  function notify() {
    if (notification !== undefined || !inited) return
    notification = setTimeout(() => {
      notification = undefined
      void fetchHistory()
    }, 60)
  }

  function onVisible() {
    if (document.visibilityState === 'hidden') return
    if (today !== alertDay()) {
      clearScope()
      scheduleMidnight()
    }
    notify()
  }

  watch(() => holdings.accountVersion, () => {
    clearScope()
    if (inited) {
      scheduleMidnight()
      void fetchHistory()
    }
  }, { flush: 'sync' })

  onScopeDispose(() => {
    inited = false
    ++scope
    ++historyRequest
    clearTimeout(midnight)
    clearTimeout(notification)
    document.removeEventListener('visibilitychange', onVisible)
    for (const off of unsubscribe) off()
  })

  /** 订阅 WS 告警 + 补弹当日已触发（幂等，AppLayout 启动时调用一次） */
  function init() {
    if (inited) return
    inited = true
    unsubscribe.push(marketWS.on('plan_alert', (msg: any) => {
      if (msg?.type === 'alert' && msg.data?.alert_id) notify()
    }))
    unsubscribe.push(marketWS.on('reconnected', notify))
    document.addEventListener('visibilitychange', onVisible)
    scheduleMidnight()
    // 分时战术信号（spec 63）：多因子顺势，复用同一队列/弹窗
    unsubscribe.push(marketWS.on('tactics_alert', (msg: any) => {
      const d = msg?.data
      if (msg?.type !== 'alert' || !d?.alert_id) return
      push({
        alert_id: d.alert_id,
        stock_code: d.stock_code,
        stock_name: d.stock_name || '',
        trigger_type: 'tactics',
        label: d.bias === 'strong' ? '盘中偏强' : '盘中偏弱',
        trigger_text: d.basis || '',
        price: alertPrice(d.last_price),
        last_price: alertPrice(d.last_price),
        plan_action: d.bias === 'strong'
          ? '偏强：可持有，不必急着减 / 高抛（参考，非指令）'
          : '偏弱：注意回落，别在下跌里加仓（参考，非指令）',
        fired_at: '',
      })
    }))
    void fetchHistory()
  }

  /** 补弹：进入页面/刷新后拉取当日已触发且未 ack 的告警 */
  async function fetchHistory(): Promise<void> {
    if (today !== alertDay()) {
      clearScope()
      if (inited) scheduleMidnight()
    }
    const request = ++historyRequest
    historyError.value = ''
    try {
      const r = await fetch('/api/local/plans/alerts?status=fired&limit=50', { signal: AbortSignal.timeout(10000) })
      const j: any = await r.json()
      if (request !== historyRequest) return
      if (r.ok === false || j?.code !== 200 || !Array.isArray(j?.data?.alerts)
          || j.data.alert_date !== today || alertDay() !== today || typeof j.data.has_more !== 'boolean') {
        throw new Error(j?.msg || '告警列表不可用')
      }
      const alerts = j.data.alerts.filter((a: any) => a?.status !== 'acked')
      if (alerts.some((a: any) => !a?.alert_id || !a.stock_code || a.status !== 'fired'
          || !Object.prototype.hasOwnProperty.call(LABEL_MAP, a.trigger_type) || typeof a.fired_at !== 'string'
          || a.fired_at.slice(0, 10) !== today || !/^[T ]\d{2}:\d{2}:\d{2}$/.test(a.fired_at.slice(10)))) {
        throw new Error('告警记录不完整')
      }
      if (!holdings.verifyAccountRevision(j.account_revision)) return
      hasMore = j.data.has_more
      const ids = new Set(alerts.map((a: PlanAlertMsg) => a.alert_id))
      queue.value = queue.value.filter(a => a.trigger_type === 'tactics' || ids.has(a.alert_id))
      for (const a of alerts) {
        push({
          alert_id: a.alert_id,
          stock_code: a.stock_code,
          stock_name: a.stock_name || '',
          trigger_type: a.trigger_type,
          label: LABEL_MAP[a.trigger_type] || a.trigger_type,
          trigger_text: a.trigger_text || '',
          price: alertPrice(a.trigger_price),
          last_price: alertPrice(a.last_price),
          plan_action: a.plan_action || '',
          fired_at: a.fired_at || '',
        })
      }
    } catch {
      if (request === historyRequest) historyError.value = '今日告警读取失败，可能遗漏之前的提醒。'
    }
  }

  /** 入队（同 alert_id 去重；已关闭的不再弹） */
  function push(msg: PlanAlertMsg) {
    if (dismissed.value.has(msg.alert_id)) return
    if (queue.value.some(a => a.alert_id === msg.alert_id)) return
    queue.value.push({ ...msg, price: alertPrice(msg.price), last_price: alertPrice(msg.last_price) })
  }

  async function acknowledge(id: string): Promise<boolean> {
    const originalScope = scope
    try {
      const r = await fetch(`/api/local/plans/alerts/${encodeURIComponent(id)}`, {
        method: 'POST', signal: AbortSignal.timeout(10000),
      })
      const j = await r.json()
      if (originalScope !== scope) return false
      const expired = j?.code === 404 && j?.data?.reason_code === 'alert_out_of_scope'
      if (!expired && (r.ok === false || j?.code !== 200)) throw new Error('未确认已读')
      failedAcks.value.delete(id)
      return expired
    } catch {
      if (originalScope === scope) failedAcks.value.add(id)
      return false
    }
  }

  /** 同批确认顺序写入，避免连续确认多个条件时一次并发几十条。 */
  async function markRead(ids: string[]): Promise<void> {
    if (!ids.length) return
    const originalScope = scope
    let expired = false
    for (const id of ids) {
      if (scope !== originalScope) return
      if (await acknowledge(id)) expired = true
    }
    if (scope === originalScope && (expired || (hasMore && !queue.value.some(a => a.trigger_type !== 'tactics')))) {
      await fetchHistory()
    }
  }

  async function retryAcknowledgements(): Promise<void> {
    if (retrying.value) return
    const originalScope = scope
    retrying.value = true
    try {
      await markRead([...failedAcks.value])
    } finally {
      if (originalScope === scope) retrying.value = false
    }
  }

  /** 本页立即关闭。只有持久化的计划告警需要向后端确认已读。 */
  async function dismiss(ids: string | string[]): Promise<void> {
    const selected = new Set(Array.isArray(ids) ? ids : [ids])
    const targets = queue.value.filter(a => selected.has(a.alert_id))
    if (!targets.length) return
    for (const item of targets) dismissed.value.add(item.alert_id)
    queue.value = queue.value.filter(a => !selected.has(a.alert_id))
    await markRead(targets.filter(a => a.trigger_type !== 'tactics').map(a => a.alert_id))
  }

  /** 当前待展示告警（队首） */
  function current(): PlanAlertMsg | null {
    return queue.value[0] || null
  }

  return { queue, dismissed, init, push, dismiss, current, fetchHistory,
    historyError, ackError, retrying, retryAcknowledgements }
})
