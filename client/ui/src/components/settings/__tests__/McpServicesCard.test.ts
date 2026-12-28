import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { getMcpStatus, retryMcpServer } from '@/api/settings'
import type { McpServerStatus } from '@/api/settings'
import McpServicesCard from '../McpServicesCard.vue'

vi.mock('@/api/settings', () => ({ getMcpStatus: vi.fn(), retryMcpServer: vi.fn() }))

describe('McpServicesCard', () => {
  it('没有状态数据时显示空状态', async () => {
    vi.mocked(getMcpStatus).mockResolvedValue({ code: 200, data: null })
    const card = mount(McpServicesCard)
    try {
      await flushPromises()
      expect(card.text()).toContain('暂无 MCP 服务')
      expect(card.find('[data-test="mcp-retry"]').exists()).toBe(false)
    } finally {
      card.unmount()
    }
  })

  it('只重试所选服务，并更新连接结果', async () => {
    vi.useFakeTimers()
    const stockdata: McpServerStatus = {
      name: 'stockdata', label: '股票数据', status: 'failed', tool_count: 0, message: '工具发现超时',
    }
    const tavily: McpServerStatus = {
      name: 'tavily', label: '联网搜索', status: 'ready', tool_count: 1, message: '',
    }
    const connecting: McpServerStatus = { ...stockdata, status: 'connecting', message: '' }
    const ready: McpServerStatus = { ...connecting, status: 'ready', tool_count: 4 }
    vi.mocked(getMcpStatus)
      .mockResolvedValueOnce({ code: 200, data: { enabled: true, servers: [stockdata, tavily] } })
      .mockResolvedValueOnce({ code: 200, data: { enabled: true, servers: [connecting, tavily] } })
      .mockResolvedValueOnce({ code: 200, data: { enabled: true, servers: [ready, tavily] } })
    vi.mocked(retryMcpServer).mockResolvedValue({ code: 202, data: connecting })
    const card = mount(McpServicesCard)
    try {
      await flushPromises()
      expect(card.text()).toContain('工具发现超时')
      const [button, other] = card.findAll('[data-test="mcp-retry"]')
      await button!.trigger('click')
      await flushPromises()
      expect(retryMcpServer).toHaveBeenCalledWith('stockdata')
      expect(button!.attributes('aria-disabled')).toBe('true')
      expect(other!.attributes('aria-disabled')).toBeUndefined()
      await button!.trigger('click')
      expect(retryMcpServer).toHaveBeenCalledTimes(1)
      await vi.advanceTimersByTimeAsync(2000)
      expect(card.text()).toContain('4 个可用工具')
      expect(button!.attributes('aria-disabled')).toBeUndefined()
    } finally {
      card.unmount()
      vi.useRealTimers()
    }
  })
})
