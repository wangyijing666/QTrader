import { getGlobal, post } from './client'

export interface AppNotification {
  id: number
  level: 'info' | 'warn' | 'error' | 'success'
  title: string
  content: string
  source: string
  is_read: boolean
  created_at: string
}

/** 通知列表（倒序） */
export function getNotifications(limit = 20, unread = false) {
  return getGlobal<{ notifications: AppNotification[] }>('/api/local/notifications',
    { limit, unread: unread ? 1 : undefined })
}

/** 未读数 */
export function getUnreadCount() {
  return getGlobal<{ count: number }>('/api/local/notifications/unread-count')
}

/** 标记单条已读 */
export function markNotificationRead(id: number) {
  return post<{ id: number }>(`/api/local/notifications/${id}/read`)
}

/** 全部已读 */
export function markAllNotificationsRead() {
  return post<{ updated: number }>('/api/local/notifications/read-all')
}
