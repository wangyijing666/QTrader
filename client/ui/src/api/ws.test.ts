import { afterEach, expect, it, vi } from 'vitest'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
  vi.resetModules()
})

it('首次连接不重复查询，断线重连恢复订阅后仅通知一次，旧连接无效', async () => {
  vi.useFakeTimers()
  const sockets: Socket[] = []
  class Socket {
    static OPEN = 1
    readyState = 1
    onopen!: () => void
    onclose!: () => void
    send = vi.fn()
    constructor() { sockets.push(this) }
  }
  vi.stubGlobal('WebSocket', Socket)
  const { marketWS } = await import('./ws')
  const resumed = vi.fn()
  const stop = marketWS.on('reconnected', resumed)
  marketWS.subscribe('quote', ['000001.SZ'])
  sockets[0].onopen()
  expect(resumed).not.toHaveBeenCalled()
  sockets[0].onclose()
  await vi.advanceTimersByTimeAsync(1000)
  sockets[0].onopen()
  expect(resumed).not.toHaveBeenCalled()
  sockets[1].onopen()
  expect(sockets[1].send).toHaveBeenCalledOnce()
  expect(resumed).toHaveBeenCalledOnce()
  stop()
  sockets[1].onclose()
  await vi.advanceTimersByTimeAsync(1000)
  sockets[2].onopen()
  expect(resumed).toHaveBeenCalledOnce()
})
