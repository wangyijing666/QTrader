/**
 * 行情实时 WebSocket 封装（spec 21）
 *
 * 连接 ws://<host>/ws/market（开发 5173 经 Vite 代理 /ws → 5858，生产同源 5858）。
 * - 指数退避自动重连，重连后恢复订阅
 * - on(topic, handler)：订阅主题并监听，返回取消监听函数
 * - subscribe/unsubscribe：按调用方更新订阅，合并同主题代码，重连后恢复
 * 服务端心跳 {type:ping} → 自动回 {action:pong}。
 */
import type { Quote } from '@/types'

type MsgHandler = (msg: any) => void

const WS_PATH = '/ws/market'
const MAX_RETRY_DELAY = 30000
const DEFAULT_SUBSCRIPTION = Symbol('默认订阅')

class MarketWS {
  private ws: WebSocket | null = null
  private handlers = new Map<string, Set<MsgHandler>>()
  private subs = new Map<string, Map<symbol, string[]>>()
  private quoteCodes = new Set<string>()
  private quoteSnapshots = new Map<string, Quote>()
  private retry = 0
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null

  connect() {
    if (this.ws || typeof WebSocket === 'undefined') return
    if (this.reconnectTimer) {  // 清理旧重连定时器，防累积
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    const ws = new WebSocket(`ws://${location.host}${WS_PATH}`)
    this.ws = ws
    ws.onopen = () => {
      if (this.ws !== ws) return
      const resumed = this.retry > 0
      this.retry = 0
      // 重连后恢复订阅
      for (const [topic, owners] of this.subs) {
        this.send({ action: 'subscribe', topic, codes: this.mergeCodes(owners) })
      }
      if (resumed) this.handlers.get('reconnected')?.forEach(fn => fn({ type: 'reconnected' }))
    }
    ws.onmessage = (e: MessageEvent) => {
      if (this.ws !== ws) return
      let msg: any
      try { msg = JSON.parse(e.data) } catch { return }
      if (msg.type === 'ping') { this.send({ action: 'pong' }); return }
      if (msg.topic === 'quote' && this.quoteCodes.has(msg.code)) {
        if (typeof msg.data?.last_price === 'number') this.quoteSnapshots.set(msg.code, msg.data)
        else if (msg.data?.status === 'missing' || msg.data?.status === 'source_unavailable') this.quoteSnapshots.delete(msg.code)
      }
      const set = this.handlers.get(msg.topic)
      if (set) set.forEach((fn) => { try { fn(msg) } catch {} })
    }
    ws.onclose = () => {
      if (this.ws !== ws) return  // 已被新连接替换
      this.ws = null
      this.quoteSnapshots.clear()
      const delay = Math.min(MAX_RETRY_DELAY, 1000 * 2 ** this.retry)
      this.retry++
      this.reconnectTimer = setTimeout(() => this.connect(), delay)
    }
    ws.onerror = () => ws.close()
  }

  /** 订阅主题并监听消息，返回取消监听函数 */
  on(topic: string, handler: MsgHandler): () => void {
    if (!this.handlers.has(topic)) this.handlers.set(topic, new Set())
    this.handlers.get(topic)!.add(handler)
    this.connect()
    return () => { this.handlers.get(topic)?.delete(handler) }
  }

  subscribe(topic: string, codes: string[], owner: symbol = DEFAULT_SUBSCRIPTION): void {
    this.updateSubscription(topic, codes, owner)
  }

  unsubscribe(topic: string, owner: symbol = DEFAULT_SUBSCRIPTION): void {
    this.updateSubscription(topic, [], owner)
  }

  /** 读取当前连接已收到的报价，新加入的页面可直接显示。 */
  getQuoteSnapshot(code: string): Quote | undefined {
    return this.quoteSnapshots.get(code)
  }

  private mergeCodes(owners: Map<symbol, string[]>): string[] {
    return [...new Set([...owners.values()].flat())].sort()
  }

  private updateSubscription(topic: string, codes: string[], owner: symbol): void {
    const owners = this.subs.get(topic) ?? new Map<symbol, string[]>()
    const before = this.mergeCodes(owners)
    if (codes.length) owners.set(owner, [...codes])
    else owners.delete(owner)
    if (owners.size) this.subs.set(topic, owners)
    else this.subs.delete(topic)
    const after = this.mergeCodes(owners)
    if (before.length === after.length && before.every((code, index) => code === after[index])) return
    if (topic === 'quote') {
      this.quoteCodes = new Set(after)
      for (const code of this.quoteSnapshots.keys()) {
        if (!this.quoteCodes.has(code)) this.quoteSnapshots.delete(code)
      }
    }
    this.send(after.length ? { action: 'subscribe', topic, codes: after } : { action: 'unsubscribe', topic })
  }

  private send(obj: object) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(obj))
    }
  }
}

export const marketWS = new MarketWS()
