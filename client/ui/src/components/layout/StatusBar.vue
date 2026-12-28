<template>
  <div class="status-bar" :class="{ expanded: store.expanded, 'has-running': store.runningCount > 0 }">
    <!-- 主栏：显示当前操作 -->
    <div class="status-bar-main" @click="store.toggleExpand">
      <div class="status-bar-indicator">
        <span v-if="store.runningCount > 0" class="indicator-dot running" />
        <span v-else-if="store.current" class="indicator-dot" :class="store.current.status" />
        <span v-else class="indicator-dot idle" />
      </div>
      <div class="status-bar-text">
        <!-- 有分组操作时：显示分组状态 -->
        <template v-if="hasGroupedOps">
          <span class="status-label running">加载中</span>
          <span class="status-message">{{ groupedStatusText }}</span>
          <span v-if="groupedTotalProgress" class="status-count">({{ groupedTotalProgress }})</span>
        </template>
        <!-- 无分组操作时：显示普通状态 -->
        <template v-else-if="store.runningCount > 0">
          <span class="status-label running">执行中</span>
          <span class="status-message">{{ runningMessages }}</span>
          <span class="status-count">({{ store.runningCount }})</span>
        </template>
        <template v-else-if="store.current">
          <span class="status-label" :class="store.current.status">{{ statusLabel(store.current.status) }}</span>
          <span class="status-message">{{ store.current.message }}</span>
          <span class="status-time">{{ formatTime(store.current.timestamp) }}</span>
        </template>
        <template v-else>
          <span class="status-label idle">空闲</span>
          <span class="status-message status-idle">暂无操作</span>
        </template>
      </div>
      <div class="status-bar-arrow">
        <span :class="store.expanded ? 'arrow-up' : 'arrow-down'">▾</span>
      </div>
    </div>

    <!-- 展开：显示分组详情或操作历史 -->
    <div v-show="store.expanded" class="status-bar-history">
      <!-- 分组详情 -->
      <div v-if="hasGroupedOps" class="grouped-details">
        <div class="history-header">
          <span>加载详情</span>
          <button class="history-clear" @click.stop="store.clearHistory">清除已完成</button>
        </div>
        <div class="group-list">
          <div
            v-for="(g, group) in store.groupedOperations"
            :key="group"
            class="group-item"
          >
            <div class="group-header">
              <span class="group-name">{{ group }}</span>
              <span class="group-progress">{{ g.completed }}/{{ g.total }}</span>
            </div>
            <div class="group-items">
              <div
                v-for="item in g.items"
                :key="item.id"
                class="group-detail-item"
                :class="item.status"
              >
                <span class="item-dot" :class="item.status" />
                <span class="item-title">{{ item.groupTitle || item.message }}</span>
                <span v-if="item.status === 'failed'" class="item-error">{{ item.message }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 普通操作历史 -->
      <div v-else>
        <div class="history-header">
          <span>操作历史</span>
          <button class="history-clear" @click.stop="store.clearHistory">清除已完成</button>
        </div>
        <div ref="historyListRef" class="history-list">
          <div
            v-for="op in reversedHistory"
            :key="op.id"
            class="history-item"
            :class="op.status"
          >
            <span class="history-dot" :class="op.status" />
            <span class="history-source">{{ sourceLabel(op.source) }}</span>
            <span class="history-message">{{ op.message }}</span>
            <span class="history-time">{{ formatTime(op.timestamp) }}</span>
          </div>
          <div v-if="store.operations.length === 0" class="history-empty">
            暂无操作记录
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch, nextTick } from 'vue'
import { useOperationStore } from '@/stores/operation'

const store = useOperationStore()
const historyListRef = ref<HTMLElement | null>(null)

// 自动滚动到最新操作
watch(() => store.operations.length, () => {
  if (store.expanded && historyListRef.value) {
    nextTick(() => {
      historyListRef.value!.scrollTop = 0
    })
  }
})

// 是否有分组操作（且有未完成的）
const hasGroupedOps = computed(() => {
  const groups = store.groupedOperations
  // 只有当分组内还有running的操作时才显示分组状态
  for (const g of Object.values(groups)) {
    if (g.running > 0) return true
  }
  return false
})

// 分组状态文本
const groupedStatusText = computed(() => {
  const groups = store.groupedOperations
  const texts: string[] = []

  for (const [_group, g] of Object.entries(groups)) {
    for (const item of g.items) {
      if (item.status === 'running') {
        // 显示具体的卡片名称（groupTitle），而不是分组名
        texts.push(item.groupTitle || item.message)
      } else if (item.status === 'failed') {
        texts.push(`${item.groupTitle || item.message}(失败)`)
      }
    }
  }

  return texts.join(' | ') || '加载完成'
})

// 分组进度（X/Y）- 只统计running的操作
const groupedTotalProgress = computed(() => {
  const groups = store.groupedOperations
  let running = 0

  for (const g of Object.values(groups)) {
    running += g.running
  }

  return running > 0 ? `${running}个加载中` : ''
})

const runningMessages = computed(() => {
  const running = store.operations.filter(op => op.status === 'running')
  return running.map(op => op.message).join(' | ')
})

const reversedHistory = computed(() => {
  return [...store.recentHistory].reverse()
})

function statusLabel(status: string) {
  switch (status) {
    case 'running': return '执行中'
    case 'completed': return '完成'
    case 'failed': return '失败'
    default: return ''
  }
}

function sourceLabel(source: string) {
  switch (source) {
    case 'ai': return 'AI'
    case 'task': return '定时'
    case 'ui': return '操作'
    default: return ''
  }
}

function formatTime(ts: number) {
  const d = new Date(ts)
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}
</script>

<style scoped>
.status-bar {
  position: fixed;
  bottom: 0;
  left: 0;
  right: 0;
  z-index: 9999;
  background: #1a1a2e;
  border-top: 1px solid #333;
  font-size: 13px;
  color: #ccc;
  user-select: none;
}

.status-bar-main {
  display: flex;
  align-items: center;
  padding: 6px 16px;
  cursor: pointer;
  gap: 8px;
  transition: background 0.2s;
}

.status-bar-main:hover {
  background: #22223a;
}

.status-bar-indicator {
  flex-shrink: 0;
}

.indicator-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #555;
}

.indicator-dot.running {
  background: #f39c12;
  animation: pulse 1.2s ease-in-out infinite;
}

.indicator-dot.completed {
  background: #27ae60;
}

.indicator-dot.failed {
  background: #e74c3c;
}

.indicator-dot.idle {
  background: #555;
}

@keyframes pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.4; }
}

.status-bar-text {
  flex: 1;
  display: flex;
  align-items: center;
  gap: 8px;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.status-label {
  font-weight: 600;
  font-size: 12px;
  padding: 1px 6px;
  border-radius: 3px;
  flex-shrink: 0;
}

.status-label.running { background: #f39c12; color: #000; }
.status-label.completed { background: #27ae60; color: #fff; }
.status-label.failed { background: #e74c3c; color: #fff; }
.status-label.idle { background: #444; color: #999; }

.status-message {
  overflow: hidden;
  text-overflow: ellipsis;
}

.status-count {
  color: #f39c12;
  font-weight: 600;
}

.status-time {
  color: #666;
  font-size: 12px;
  flex-shrink: 0;
  margin-left: auto;
}

.status-idle { color: #666; }

.status-bar-arrow {
  flex-shrink: 0;
  color: #666;
  font-size: 12px;
}

/* 历史面板 */
.status-bar-history {
  border-top: 1px solid #333;
  max-height: 200px;
  overflow-y: auto;
  background: #111127;
}

.history-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 6px 16px;
  font-size: 12px;
  color: #888;
  border-bottom: 1px solid #222;
}

.history-clear {
  background: none;
  border: 1px solid #444;
  color: #888;
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 3px;
  cursor: pointer;
}

.history-clear:hover {
  background: #333;
  color: #ccc;
}

.history-list {
  padding: 4px 0;
}

.history-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 16px;
  font-size: 12px;
}

.history-item.running { color: #f39c12; }
.history-item.completed { color: #999; }
.history-item.failed { color: #e74c3c; }

.history-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}

.history-dot.running { background: #f39c12; }
.history-dot.completed { background: #27ae60; }
.history-dot.failed { background: #e74c3c; }

.history-source {
  font-weight: 600;
  font-size: 11px;
  padding: 0 4px;
  border-radius: 2px;
  background: #222;
  color: #888;
  flex-shrink: 0;
}

.history-message {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-time {
  color: #555;
  font-size: 11px;
  flex-shrink: 0;
}

.history-empty {
  text-align: center;
  color: #555;
  padding: 16px;
}

/* 分组详情样式 */
.grouped-details {
  max-height: 300px;
  overflow-y: auto;
}

.group-list {
  padding: 4px 0;
}

.group-item {
  margin-bottom: 8px;
}

.group-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 4px 16px;
  font-size: 12px;
  font-weight: 600;
  color: #fff;
  background: #2a2a3e;
}

.group-name {
  color: #f39c12;
}

.group-progress {
  color: #888;
  font-size: 11px;
}

.group-items {
  padding: 2px 0;
}

.group-detail-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 16px 4px 24px;
  font-size: 12px;
}

.group-detail-item.running { color: #f39c12; }
.group-detail-item.completed { color: #27ae60; }
.group-detail-item.failed { color: #e74c3c; }

.item-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}

.item-dot.running { background: #f39c12; animation: pulse 1.2s ease-in-out infinite; }
.item-dot.completed { background: #27ae60; }
.item-dot.failed { background: #e74c3c; }

.item-title {
  flex: 1;
}

.item-error {
  font-size: 11px;
  color: #e74c3c;
  opacity: 0.8;
}
</style>
