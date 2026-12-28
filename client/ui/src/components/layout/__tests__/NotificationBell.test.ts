import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  getNotifications: vi.fn(), getUnreadCount: vi.fn(),
  markNotificationRead: vi.fn(), markAllNotificationsRead: vi.fn(),
}))
vi.mock('@/api/notifications', () => ({
  getNotifications: mocks.getNotifications, getUnreadCount: mocks.getUnreadCount,
  markNotificationRead: mocks.markNotificationRead,
  markAllNotificationsRead: mocks.markAllNotificationsRead,
}))

import NotificationBell from '../NotificationBell.vue'

describe('NotificationBell', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getUnreadCount.mockResolvedValue({ code: 200, data: { count: 3 } })
    mocks.getNotifications.mockResolvedValue({
      code: 200,
      data: { notifications: [
        { id: 1, level: 'success', title: '模拟盘成交', content: '买入 600519',
          source: 'sim', is_read: false, created_at: '2026-10-05 10:00' },
      ] },
    })
    mocks.markNotificationRead.mockResolvedValue({ code: 200, data: { id: 1 } })
    mocks.markAllNotificationsRead.mockResolvedValue({ code: 200, data: { updated: 1 } })
  })

  it('显示未读数徽标', async () => {
    const w = mount(NotificationBell)
    await flushPromises()
    expect(w.find('.badge').text()).toBe('3')
    expect(w.find('.bell-btn').attributes('aria-label')).toBe('通知')
    expect(w.find('.bell-btn').attributes('aria-expanded')).toBe('false')
    w.unmount()
  })

  it('点击展开加载通知列表', async () => {
    const w = mount(NotificationBell)
    await flushPromises()
    await w.find('.bell-btn').trigger('click')
    await flushPromises()
    expect(w.find('.notif-panel').exists()).toBe(true)
    expect(w.text()).toContain('模拟盘成交')
    w.unmount()
  })

  it('点击条目标记已读', async () => {
    const w = mount(NotificationBell)
    await flushPromises()
    await w.find('.bell-btn').trigger('click')
    await flushPromises()
    await w.find('.notif-item').trigger('click')
    await flushPromises()
    expect(mocks.markNotificationRead).toHaveBeenCalledWith(1)
    w.unmount()
  })

  it('全部已读按钮触发 read-all', async () => {
    const w = mount(NotificationBell)
    await flushPromises()
    await w.find('.bell-btn').trigger('click')
    await flushPromises()
    await w.find('.notif-head .link').trigger('click')
    await flushPromises()
    expect(mocks.markAllNotificationsRead).toHaveBeenCalled()
    w.unmount()
  })

  it('单条或全部已读失败时保留未读样式，并允许再次尝试', async () => {
    mocks.markNotificationRead.mockRejectedValueOnce(new Error('网络中断'))
    mocks.markAllNotificationsRead.mockResolvedValueOnce({ code: 500, msg: '无法保存已读状态' })
    const w = mount(NotificationBell)
    await w.get('.bell-btn').trigger('click')
    await flushPromises()
    await w.get('.notif-item').trigger('click')
    await flushPromises()
    expect(w.get('.notif-item').classes()).toContain('unread')
    expect(w.get('[role=alert]').text()).toContain('网络中断')
    await w.get('.notif-head .link').trigger('click')
    await flushPromises()
    expect(w.get('.notif-item').classes()).toContain('unread')
    expect(w.get('[role=alert]').text()).toContain('无法保存已读状态')
    await w.get('.notif-item').trigger('click')
    await flushPromises()
    expect(w.get('.notif-item').classes()).not.toContain('unread')
    expect(w.find('[role=alert]').exists()).toBe(false)
    w.unmount()
  })

  it('查询失败区别于空列表，重试成功可用 Esc 收起', async () => {
    mocks.getNotifications.mockRejectedValueOnce(new Error('服务不可用'))
      .mockResolvedValueOnce({ code: 200, data: { notifications: [] } })
    const w = mount(NotificationBell)
    await w.get('.bell-btn').trigger('click')
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('服务不可用')
    expect(w.text()).not.toContain('暂无通知')
    await w.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('暂无通知')
    await w.get('.notif-panel').trigger('keydown.esc')
    expect(w.find('.notif-panel').exists()).toBe(false)
    w.unmount()
  })
})
