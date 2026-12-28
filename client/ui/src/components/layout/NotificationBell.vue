<script setup lang="ts">
/**
 * 通知铃铛（站内通知中心）
 * - 20s 轮询未读数；点击展开最近通知列表；点击条目标记已读。
 */
import { ref, onMounted, onUnmounted } from 'vue'
import {
  getNotifications, getUnreadCount, markNotificationRead, markAllNotificationsRead,
} from '@/api/notifications'
import type { AppNotification } from '@/api/notifications'

const unread = ref(0)
const items = ref<AppNotification[]>([])
const open = ref(false)
const bell = ref<HTMLElement | null>(null)
const trigger = ref<HTMLButtonElement | null>(null)
const loading = ref(false)
const saving = ref(false)
const listError = ref('')
const readError = ref('')
const countError = ref(false)
let countVersion = 0
let timer: ReturnType<typeof setInterval> | null = null

async function refreshCount() {
  if (document.visibilityState === 'hidden') return
  const version = ++countVersion
  try {
    const r = await getUnreadCount()
    if (version !== countVersion) return
    countError.value = r.code !== 200
    if (!countError.value) unread.value = r.data.count
  } catch {
    if (version === countVersion) countError.value = true
  }
}

async function loadList() {
  if (loading.value || saving.value) return
  loading.value = true
  listError.value = ''
  readError.value = ''
  try {
    const r = await getNotifications(30)
    if (r.code !== 200) throw new Error(r.msg || r.error || '请求失败')
    items.value = r.data.notifications
  } catch (e: any) {
    listError.value = `通知加载失败，${e.response?.data?.msg || e.message}`
  } finally {
    loading.value = false
  }
}

function toggle() {
  open.value = !open.value
  if (open.value) void loadList()
}

function closeWhenOutside(event: Event) {
  if (open.value && !bell.value?.contains(event.target as Node)) open.value = false
}

async function onRead(n?: AppNotification) {
  if (saving.value || n?.is_read) return
  saving.value = true
  readError.value = ''
  try {
    const r = await (n ? markNotificationRead(n.id) : markAllNotificationsRead())
    if (r.code !== 200) throw new Error(r.msg || r.error || '未能保存已读状态')
    if (n) n.is_read = true
    else items.value.forEach(i => { i.is_read = true })
    await refreshCount()
  } catch (e: any) {
    readError.value = `标记已读失败，${e.response?.data?.msg || e.message}。请重试。`
  } finally {
    saving.value = false
  }
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'visible') void refreshCount()
}

onMounted(() => {
  void refreshCount()
  timer = setInterval(refreshCount, 20000)
  document.addEventListener('visibilitychange', onVisibilityChange)
  document.addEventListener('pointerdown', closeWhenOutside)
  document.addEventListener('focusin', closeWhenOutside)
})

onUnmounted(() => {
  if (timer) clearInterval(timer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  document.removeEventListener('pointerdown', closeWhenOutside)
  document.removeEventListener('focusin', closeWhenOutside)
})
</script>

<template>
  <div ref="bell" class="notif-bell" @keydown.esc="open = false; trigger?.focus()">
    <button ref="trigger" type="button" class="bell-btn" :title="countError ? '未读数量暂不可用' : '通知'" aria-label="通知" :aria-expanded="open" aria-controls="notification-panel" @click="toggle">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
           stroke-linecap="round" stroke-linejoin="round" style="width:18px;height:18px">
        <path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" />
        <path d="M13.73 21a2 2 0 0 1-3.46 0" />
      </svg>
      <span v-if="countError" class="badge count-unknown">?</span>
      <span v-else-if="unread" class="badge">{{ unread > 99 ? '99+' : unread }}</span>
    </button>
    <div v-if="open" id="notification-panel" class="notif-panel">
      <div class="notif-head">
        <span>通知</span>
        <button class="link" :disabled="saving || loading || !!listError" @click="onRead()">全部已读</button>
      </div>
      <div v-if="countError" class="notif-error" role="status">未读数量暂不可用 <button class="link" @click="refreshCount">重试</button></div>
      <div v-if="readError" class="notif-error" role="alert">{{ readError }}</div>
      <div v-if="loading" class="notif-empty" role="status">正在加载通知…</div>
      <div v-else-if="listError" class="notif-error" role="alert">
        {{ listError }} <button class="link" @click="loadList">重试</button>
      </div>
      <div v-else-if="!items.length" class="notif-empty">暂无通知</div>
      <template v-else>
        <button v-for="n in items" :key="n.id" type="button" class="notif-item"
                :aria-disabled="!!n.is_read || saving"
                :class="[{ unread: !n.is_read }, 'lv-' + n.level]" @click="onRead(n)">
          <span class="notif-title">{{ n.title }}</span>
          <span v-if="n.content" class="notif-content">{{ n.content }}</span>
          <span class="notif-time">{{ n.created_at }}</span>
        </button>
      </template>
    </div>
  </div>
</template>

<style scoped>
.notif-bell { position: relative; }
.bell-btn {
  position: relative; background: none; border: none; cursor: pointer;
  color: var(--color-text-secondary, #666); padding: 4px; display: inline-flex;
}
.bell-btn:hover { color: var(--color-primary, #4a63c9); }
.badge {
  position: absolute; top: 0; right: 0; min-width: 15px; height: 15px;
  padding: 0 3px; border-radius: 8px; background: #d33; color: #fff;
  font-size: 10px; line-height: 15px; text-align: center;
}
.notif-panel {
  position: absolute; right: 0; top: 30px; width: 300px; max-height: 400px;
  overflow-y: auto; background: #fff; border: 1px solid #e8e8e8; border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0,0,0,0.12); z-index: 50;
}
.notif-head {
  display: flex; justify-content: space-between; align-items: center;
  padding: 8px 12px; border-bottom: 1px solid #f0f0f0; font-size: 13px; font-weight: 600;
}
.link { border: none; background: none; cursor: pointer; color: var(--color-primary-hover); font-size: 12px; }
.notif-empty { padding: 24px; text-align: center; color: var(--color-text-secondary); font-size: 13px; }
.count-unknown { background: var(--color-warning); }
.notif-error { padding: 10px 12px; color: var(--color-danger); font-size: 13px; font-weight: 400; }
.notif-item {
  display: block; width: 100%; background: transparent; border: 0;
  padding: 10px 12px; border-bottom: 1px solid var(--color-border-light);
  cursor: pointer; font: inherit; font-weight: 400; font-size: 13px; text-align: left;
  overflow-wrap: anywhere;
}
.notif-item span { display: block; }
.notif-item[aria-disabled=true] { cursor: default; }
.notif-item:hover { background: #fafafa; }
.notif-item.unread { background: #f5f8ff; }
.notif-item.lv-error .notif-title { color: #d33; }
.notif-item.lv-warn .notif-title { color: #e08b00; }
.notif-item.lv-success .notif-title { color: #2a8f2a; }
.notif-title { font-weight: 500; color: #333; }
.notif-content { color: #666; margin-top: 2px; }
.notif-time { color: var(--color-text-secondary); font-size: 12px; margin-top: 3px; }
@container header (max-width: 600px) {
  .notif-bell { position: static; }
  .notif-panel { top: 100%; right: 8px; max-width: 100cqi; max-height: min(400px, 70vh); }
}
</style>
