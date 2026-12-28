<script setup lang="ts">
import { ref, onMounted, onUnmounted, nextTick } from 'vue'
import { fetchLogs } from '@/api/logs'

const MAX_LINES = 2000
const POLL_MS = 5000
const lines = ref<string[]>([])
const total = ref(0)
const after = ref(0)
const paused = ref(false)
const autoScroll = ref(true)
const levelFilter = ref('')
const keywordFilter = ref('')
const viewport = ref<HTMLDivElement | null>(null)

let timer: ReturnType<typeof setInterval> | null = null
let debounceTimer: ReturnType<typeof setTimeout> | null = null

const LEVELS = ['', 'ALL', 'DEBUG', 'INFO', 'WARNING', 'ERROR'] as const

async function loadLogs() {
  try {
    const result = await fetchLogs({
      after: after.value || undefined,
      level: levelFilter.value === 'ALL' ? '' : levelFilter.value,
      keyword: keywordFilter.value || undefined,
      limit: 500,
    })
    if (result.next === 0 && after.value > 0) {
      // 文件轮转，清屏重载
      lines.value = []
      after.value = 0
      await loadLogs()
      return
    }
    if (result.lines.length > 0) {
      lines.value.push(...result.lines)
      if (lines.value.length > MAX_LINES) {
        lines.value = lines.value.slice(-MAX_LINES)
      }
      after.value = result.next
    }
    total.value = result.total
    if (autoScroll.value) {
      await nextTick()
      scrollToBottom()
    }
  } catch {
    // 接口异常不阻断轮询
  }
}

async function refreshFull() {
  lines.value = []
  after.value = 0
  await loadLogs()
}

function scrollToBottom() {
  if (viewport.value) {
    viewport.value.scrollTop = viewport.value.scrollHeight
  }
}

function togglePause() {
  paused.value = !paused.value
  if (!paused.value) {
    startPolling()
  } else {
    stopPolling()
  }
}

function clearScreen() {
  lines.value = []
  // 不重置 after，只清可见区
}

function startPolling() {
  stopPolling()
  timer = setInterval(() => {
    if (!paused.value && document.visibilityState !== 'hidden') loadLogs()
  }, POLL_MS)
}

function stopPolling() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

function onKeywordInput() {
  if (debounceTimer) clearTimeout(debounceTimer)
  debounceTimer = setTimeout(() => {
    refreshFull()
  }, 300)
}

function highlightLine(line: string): string {
  if (line.includes('[数据流]')) return 'log-flow'
  if (line.includes('[接口]')) return 'log-api'
  if (line.includes('[任务]')) return 'log-task'
  if (line.includes('[调度]')) return 'log-task'
  if (/\bERROR\b/.test(line)) return 'log-error'
  if (/\bWARNING\b/.test(line)) return 'log-warning'
  if (/\bDEBUG\b/.test(line)) return 'log-debug'
  return ''
}

onMounted(() => {
  loadLogs()
  startPolling()
})

onUnmounted(() => {
  stopPolling()
  if (debounceTimer) clearTimeout(debounceTimer)
})
</script>

<template>
  <div class="logs-page">
    <div class="logs-toolbar">
      <select v-model="levelFilter" class="logs-select" aria-label="日志级别" @change="refreshFull">
        <option v-for="lv in LEVELS" :key="lv" :value="lv">
          {{ lv || '全部级别' }}
        </option>
      </select>
      <input
        v-model="keywordFilter"
        class="logs-input"
        aria-label="搜索日志关键字"
        placeholder="搜索关键字..."
        @input="onKeywordInput"
      />
      <button type="button" class="logs-btn" :class="{ active: paused }" @click="togglePause">
        {{ paused ? '恢复' : '暂停' }}
      </button>
      <button type="button" class="logs-btn" @click="clearScreen">清屏</button>
      <label class="logs-autoscroll">
        <input type="checkbox" v-model="autoScroll" />
        自动滚动
      </label>
      <button type="button" class="logs-btn" @click="refreshFull">刷新</button>
    </div>
    <div ref="viewport" class="logs-viewport">
      <div
        v-for="(line, i) in lines"
        :key="i"
        class="logs-line"
        :class="highlightLine(line)"
      >{{ line }}</div>
      <div v-if="lines.length === 0" class="logs-empty">暂无日志</div>
    </div>
    <div class="logs-footer">已加载 {{ lines.length }} 行 / 文件共 {{ total }} 行</div>
  </div>
</template>

<style scoped>
.logs-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: #111827;
  color: #d1d5db;
}

.logs-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  border-bottom: 1px solid #374151;
  flex-shrink: 0;
  flex-wrap: wrap;
}

.logs-select,
.logs-input {
  padding: 6px 10px;
  border: 1px solid #4b5563;

.logs-input::placeholder {
  color: #9ca3af;
}
  border-radius: var(--radius-md);
  background: #1f2937;
  color: inherit;
  font-size: var(--text-sm);
  font-family: monospace;
}

.logs-input {
  width: 200px;
}

.logs-btn {
  padding: 6px 12px;
  border: 1px solid #4b5563;
  border-radius: var(--radius-md);
  background: #1f2937;
  color: inherit;
  font-size: var(--text-sm);
  cursor: pointer;
  transition: var(--transition-fast);
}

.logs-btn:hover {
  background: rgba(255,255,255,0.08);
}

.logs-btn.active {
  background: var(--color-primary-bg);
  color: #93c5fd;
}

.logs-autoscroll {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: var(--text-sm);
  color: #9ca3af;
  cursor: pointer;
}

.logs-viewport {
  flex: 1;
  overflow-y: auto;
  padding: 8px 14px;
  font-family: 'Cascadia Code', 'Fira Code', 'Consolas', monospace;
  font-size: 12px;
  line-height: 1.6;
}

.logs-line {
  content-visibility: auto;
  contain-intrinsic-size: 20px;
  white-space: pre-wrap;
  word-break: break-all;
}

.logs-empty {
  color: #9ca3af;
  text-align: center;
  padding: 40px;
}

.logs-footer {
  padding: 6px 14px;
  border-top: 1px solid rgba(255,255,255,0.06);
  font-size: 11px;
  color: #9ca3af;
  flex-shrink: 0;
}

/* ── 行内着色 ── */
.log-flow  { color: #d4a843; }    /* 金色 */
.log-api   { color: #56b6c2; }    /* 青色 */
.log-task  { color: #98c379; }    /* 绿色 */
.log-error { color: #e06c75; }    /* 红色 */
.log-warning { color: #e5c07b; }  /* 橙色 */
.log-debug { color: #9ca3af; }       /* 灰色 */
</style>
