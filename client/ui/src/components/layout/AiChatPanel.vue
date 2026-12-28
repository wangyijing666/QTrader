<script setup lang="ts">
/**
 * AI 聊天面板 — 暗色主题
 * - SSE 流式接收消息
 * - Markdown 渲染（markstream-vue 流式增量解析）
 * - 从合并的分析过程进入执行回溯
 * - 串行消息队列
 * - 宽度可拖动调整
 * - 历史记录弹窗（含搜索）
 */
import { ref, shallowRef, onMounted, onUnmounted, computed, watch, nextTick, reactive, useId } from 'vue'
import { useChatStore } from '@/stores/chat'
import MarkdownRender from 'markstream-vue'
import 'markstream-vue/index.css'
import type { ChatImageReceipt, SessionSummary } from '@/types'
import Modal from '@/components/common/Modal.vue'
import OrderProposalCard from '@/components/chat/OrderProposalCard.vue'
import ChatAnswerContent from '@/components/chat/ChatAnswerContent.vue'
import ChatTurnProcess from '@/components/chat/ChatTurnProcess.vue'
import { executionState } from '@/utils/executionEvidence'
import ClarifyCard from '@/components/chat/ClarifyCard.vue'
import PlanFlowConfirmCard from '@/components/plans/PlanFlowConfirmCard.vue'
import TraceDrawer from '@/components/metrics/TraceDrawer.vue'
import { getTraceReview, type TracePayload, type TraceTreePayload } from '@/api/metrics'

const store = useChatStore()
const inputRef = ref<HTMLTextAreaElement>()
const imagePickerId = `chat-image-${useId()}`
const MAX_IMAGES = 5
type DraftImage = { input: File | ChatImageReceipt; name: string; url: string }
const draftImages = shallowRef<DraftImage[]>([])
const imageError = ref('')
watch(() => store.sessionId, (next, previous) => {
  if (previous && next !== previous) removeImage()
})

function originalImageUrl(image: ChatImageReceipt) {
  return `/api/agent/sessions/${encodeURIComponent(image.session_id)}/images/${encodeURIComponent(image.source_trace_id)}/${image.image_index ?? 1}`
}

function removeImage(index?: number) {
  const removed = index === undefined ? draftImages.value : draftImages.value.slice(index, index + 1)
  for (const image of removed) {
    if (image.input instanceof File) URL.revokeObjectURL(image.url)
  }
  draftImages.value = index === undefined ? [] : draftImages.value.filter((_, i) => i !== index)
  imageError.value = ''
}

function canAdd(count: number) {
  if (store.streaming || !count) return false
  if (draftImages.value.length + count > MAX_IMAGES) {
    imageError.value = '每条消息最多 5 张图片。可以移除已选图片，或在下一条消息继续发送。'
    return false
  }
  return true
}

function selectImage(files: File[]) {
  if (!canAdd(files.length)) return
  for (const file of files) {
    if (!(file.type ? ['image/png', 'image/jpeg', 'image/webp'].includes(file.type) : /\.(png|jpe?g|webp)$/i.test(file.name))) {
      imageError.value = '请选择 PNG、JPEG 或 WebP 图片。'
      return
    }
    if (!file.size || file.size > 16 * 1024 * 1024) {
      imageError.value = '每张图片应大于 0 字节，最多 16 MiB。'
      return
    }
  }
  const added = files.map(file => {
    const input = file.name ? file : new File([file], `截图.${file.type.split('/')[1]}`, { type: file.type })
    return { input, name: input.name, url: URL.createObjectURL(input) }
  })
  draftImages.value = [...draftImages.value, ...added]
  imageError.value = ''
}

function onImagePicker(event: Event) {
  const input = event.target as HTMLInputElement
  selectImage(Array.from(input.files ?? []))
  input.value = ''
  inputRef.value?.focus()
}

function onImagePaste(event: ClipboardEvent) {
  const clipboard = event.clipboardData
  if (!clipboard) return
  const files = Array.from(clipboard.files)
  if (!files.length) {
    for (const item of Array.from(clipboard.items)) {
      if (item.kind !== 'file') continue
      const file = item.getAsFile()
      if (file) files.push(file)
    }
  }
  if (!files.length) return
  event.preventDefault()
  selectImage(files)
}

function useHistoryImage(image: ChatImageReceipt) {
  if (!canAdd(1)) return
  draftImages.value = [...draftImages.value, { input: image, name: image.filename, url: originalImageUrl(image) }]
  imageError.value = ''
  inputRef.value?.focus()
}

const panelRef = ref<HTMLDivElement>()
const emit = defineEmits<{ close: [] }>()
const traceId = ref('')
const trace = ref<TracePayload | null>(null)
const traceTree = ref<TraceTreePayload | null>(null)
const traceLoading = ref(false)
const traceError = ref(false)
const traceStack = ref<string[]>([])
const reviewId = `chat-review-${useId()}`
let traceRequest = 0
let traceTrigger: HTMLElement | null = null
let conversationScroll: number | undefined

const traceQuestion = computed(() => {
  let index = store.messages.findIndex(msg => msg.role === 'assistant' && msg.trace_id === traceId.value)
  if (index < 0 && traceId.value === store.activeTraceId) index = store.messages.length
  for (let cursor = index - 1; cursor >= 0; cursor--) {
    if (store.messages[cursor].role === 'user') return store.messages[cursor].content
  }
  return ''
})
const sessionTitle = computed(() => store.sessions.find(session => session.key === store.sessionId)?.title)
const traceContinuations = computed(() => store.messages.flatMap(msg => {
  const id = msg.trace_id
  if (msg.role !== 'assistant' || !id || id === traceId.value) return []
  return (msg.resumed_clarifications ?? []).filter(link => link.origin_trace_id === traceId.value)
    .map(link => ({ id, ...link }))
}))

function openTurnTrace(id: string, event: MouseEvent) {
  if (!traceId.value) conversationScroll = messagesRef.value?.scrollTop
  traceTrigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : null
  traceStack.value = []
  void openTrace(id)
}

async function openTrace(id: string, follow = false) {
  if (follow && traceId.value) {
    if (id === traceId.value) return
    traceStack.value.push(traceId.value)
  }
  const request = ++traceRequest
  traceId.value = id
  trace.value = null
  traceTree.value = null
  traceError.value = false
  if (id === store.activeTraceId && store.streaming) {
    traceLoading.value = false
    return
  }
  traceLoading.value = true
  try {
    const { trace: details, tree } = await getTraceReview(id)
    if (request !== traceRequest) return
    trace.value = details
    traceTree.value = tree
  } catch {
    if (request === traceRequest) traceError.value = true
  } finally {
    if (request === traceRequest) traceLoading.value = false
  }
}

function closeTrace(restore = true) {
  ++traceRequest
  traceId.value = ''
  traceStack.value = []
  const trigger = traceTrigger
  const scroll = conversationScroll
  traceTrigger = null
  conversationScroll = undefined
  if (!restore) return
  void nextTick(() => {
    if (messagesRef.value && scroll != null) messagesRef.value.scrollTop = scroll
    if (trigger?.isConnected) trigger.focus({ preventScroll: true })
  })
}

function backToTrace() {
  const previous = traceStack.value.pop()
  if (previous) void openTrace(previous)
}

watch(() => store.sessionId, () => closeTrace(false))

// 确认卡存在时正文默认折叠（可点击展开，信息不丢）
const expandedMessages = reactive(new Set<number>())
function toggleExpand(i: number) {
  if (expandedMessages.has(i)) expandedMessages.delete(i)
  else expandedMessages.add(i)
}

/** 折叠占位：取正文第一行（LLM 的引导语）作摘要，展开可见全文 */
function firstLine(content: string): string {
  const line = (content || '').split('\n').map(s => s.trim()).filter(Boolean)[0] || ''
  return line.replace(/^[*#>\s]+/, '').slice(0, 80)
}

// ── 历史弹窗 ──
const showHistoryModal = ref(false)
const searchQuery = ref('')
watch(searchQuery, () => {
  store.clearSelection()
  showClearConfirm.value = false
  deleteConfirmKey.value = null
})
const deleteConfirmKey = ref<string | null>(null)
const editingKey = ref<string | null>(null)
const editingTitle = ref('')

// ── 批量删除（管理模式状态在 store：manageMode / selectedSessionKeys，spec 34） ──
const showClearConfirm = ref(false)

function toggleBatchMode() {
  store.toggleManageMode()
  showClearConfirm.value = false
}

async function doBatchDelete() {
  const visible = new Set(filteredSessions.value.map(item => item.key))
  await store.batchRemoveSessions(store.selectedSessionKeys.filter(key => visible.has(key)))
}

function confirmClearAll() {
  showClearConfirm.value = true
}

async function doClearAll() {
  showClearConfirm.value = false
  const ok = await store.clearAll()
  if (ok) showHistoryModal.value = false
}

// ── 可拖动宽度 ──
const MIN_WIDTH = 280
const MAX_WIDTH = 800
const NARROW_BREAKPOINT = 1440
const DEFAULT_WIDTH = 500
const NARROW_DEFAULT_WIDTH = 440

/** 初始宽度：窄屏（≤1440px，含 1366 档）收窄，避免内容被裁切（P2-5 响应式） */
function initialPanelWidth(): number {
  if (typeof window !== 'undefined' && window.innerWidth <= NARROW_BREAKPOINT) return NARROW_DEFAULT_WIDTH
  return DEFAULT_WIDTH
}

const panelWidth = ref(initialPanelWidth())
const wideReading = ref(false)
let dragging = false
let startX = 0
let startWidth = 0

function onDragStart(e: PointerEvent) {
  dragging = true
  startX = e.clientX
  startWidth = panelWidth.value
  document.addEventListener('pointermove', onDragMove)
  document.addEventListener('pointerup', onDragEnd)
  document.body.style.userSelect = 'none'
  document.body.style.cursor = 'col-resize'
}

function onDragMove(e: PointerEvent) {
  if (!dragging) return
  const delta = startX - e.clientX
  const w = Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, startWidth + delta))
  panelWidth.value = w
}

function onDragEnd() {
  dragging = false
  document.removeEventListener('pointermove', onDragMove)
  document.removeEventListener('pointerup', onDragEnd)
  document.body.style.userSelect = ''
  document.body.style.cursor = ''
}

onUnmounted(() => {
  removeImage()
  document.removeEventListener('pointermove', onDragMove)
  document.removeEventListener('pointerup', onDragEnd)
  document.body.style.userSelect = ''
  document.body.style.cursor = ''
})

// ── 加载会话列表，自动打开上次对话 ──
onMounted(async () => {
  await store.restoreLastSession()
  await nextTick()
  scrollMessagesToBottom(true)  // 启动时默认显示最新内容
})

// ── 搜索过滤 ──
const filteredSessions = computed<SessionSummary[]>(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return store.sessions
  return store.sessions.filter(s => (s.title || '新对话').toLowerCase().includes(q))
})

// ── 时间分组 ──
interface SessionGroup {
  label: string
  items: SessionSummary[]
}
const sessionGroups = computed<SessionGroup[]>(() => {
  const now = new Date()
  const todayStr = now.toDateString()
  const yesterdayDate = new Date(now)
  yesterdayDate.setDate(yesterdayDate.getDate() - 1)
  const yesterdayStr = yesterdayDate.toDateString()

  const groups: Record<string, SessionSummary[]> = { today: [], yesterday: [], earlier: [] }

  const list = filteredSessions.value
  for (const s of list) {
    const d = new Date(s.updated_at)
    const ds = d.toDateString()
    if (ds === todayStr) groups.today.push(s)
    else if (ds === yesterdayStr) groups.yesterday.push(s)
    else groups.earlier.push(s)
  }

  const result: SessionGroup[] = []
  if (groups.today.length) result.push({ label: '今日', items: groups.today })
  if (groups.yesterday.length) result.push({ label: '昨天', items: groups.yesterday })
  if (groups.earlier.length) result.push({ label: '更早', items: groups.earlier })
  return result
})

// ── 相对时间 ──
function relativeTime(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime()
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return '刚刚'
  if (mins < 60) return `${mins} 分钟前`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours} 小时前`
  const days = Math.floor(hours / 24)
  return `${days} 天前`
}

// ── 消息区自动滚动（默认跟随最新内容） ──
const messagesRef = ref<HTMLDivElement>()
let stickToBottom = true  // 用户是否停留在底部附近；上翻浏览历史时不强拉

function onMessagesScroll() {
  const el = messagesRef.value
  if (!el) return
  // 距底部 < 80px 视为"跟随最新"，否则视为用户上翻浏览历史
  stickToBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80
}

function scrollMessagesToBottom(force = false) {
  const el = messagesRef.value
  if (!el) return
  if (force || stickToBottom) {
    el.scrollTop = el.scrollHeight
  }
}

function scrollToLatestAnswer() {
  const el = messagesRef.value
  const reply = el?.querySelector<HTMLElement>('article.ai-msg.bot:last-of-type')
  if (el && reply) el.scrollTop += reply.getBoundingClientRect().top - el.getBoundingClientRect().top
}

// 新消息/流式内容/切会话时跟随滚动（flush: 'post' 保证在 DOM 渲染后滚动）
watch([() => store.messages.length, () => store.streamingContent, () => store.turnProgress, () => store.processEntries.length],
  () => {
    if (!store.streaming && stickToBottom && store.messages[store.messages.length - 1]?.role === 'assistant') scrollToLatestAnswer()
    else scrollMessagesToBottom(false)
  }, { flush: 'post' })

// 后端 action_runtime 轨 chunk 呈"静默后短促涌入"形态（Agently 事件批投递，2026-10-10 实测）。
// 平滑层默认 targetLatencyMs=900 / catchUpThreshold=400 会直接追平 → 观感"一坨出"。
// 拉长追赶延迟、抬高 catchUp 门槛、限速到打字机节奏（260 字/秒 ≈ 恒定 human 观感）。
const smoothOptions = {
  targetLatencyMs: 6000,
  catchUpLatencyMs: 30000,
  catchUpThreshold: 100000, // 禁用追平：长回复也走打字机
  minCharsPerSecond: 180,
  maxCharsPerSecond: 260,
  maxCommitFps: 30,
  startDelayMs: 150,
}
watch(() => store.streaming, (v, wasStreaming) => {
  if (v) {
    scrollMessagesToBottom(true)
  } else if (wasStreaming && stickToBottom) {
    scrollToLatestAnswer()
  }
}, { flush: 'post' })
watch(() => store.sessionId, () => {
  stickToBottom = true
  nextTick(() => store.streaming ? scrollMessagesToBottom(true) : scrollToLatestAnswer())
}, { flush: 'post' })

// ── 发送消息 ──
function scrollAfterSend() {
  nextTick(() => scrollMessagesToBottom(true))
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault()
    send()
  }
}

async function send() {
  const el = inputRef.value
  if (!el) return
  const text = el.value.trim()
  const draft = draftImages.value
  if (store.streaming || (!text && !draft.length)) return
  if (!draft.length) el.value = ''
  const pending = draft.length ? store.sendMessage(text, undefined, draft.map(image => image.input)) : store.sendMessage(text)
  scrollAfterSend()
  const accepted = await pending
  if (draft.length && accepted && draftImages.value === draft) {
    if (el.value.trim() === text) el.value = ''
    removeImage()
  }
}

// ── Markdown渲染（markstream-vue 已接管） ──
// renderMarkdown 保留作为降级方案（极端情况）

// ── 会话操作 ──
function openHistory() {
  store.loadSessions()
  searchQuery.value = ''
  deleteConfirmKey.value = null
  editingKey.value = null
  store.manageMode = false  // 打开历史弹窗时重置批量模式状态（spec 34 §2.3）
  store.clearSelection()
  showClearConfirm.value = false
  showHistoryModal.value = true
}

async function handleSelectSession(key: string) {
  if (store.streaming || store.managingSessions) return
  if (await store.switchSession(key)) {
    removeImage()
    showHistoryModal.value = false
  }
}

function confirmDelete(key: string) {
  deleteConfirmKey.value = key
}

function cancelDelete() {
  deleteConfirmKey.value = null
}

async function doDelete(key: string) {
  deleteConfirmKey.value = null
  const deleted = await store.removeSession(key)
  if (deleted && !store.sessionError && store.sessions.length === 0) {
    showHistoryModal.value = false
  }
}

function startRename(key: string, currentTitle: string) {
  editingKey.value = key
  editingTitle.value = currentTitle
}

function cancelRename() {
  editingKey.value = null
  editingTitle.value = ''
}

async function submitRename(key: string) {
  const title = editingTitle.value.trim()
  if (title && !await store.renameSessionById(key, title)) return
  if (editingKey.value === key) cancelRename()
}

function onRenameKeydown(e: KeyboardEvent, key: string) {
  if (e.key === 'Enter') {
    e.preventDefault()
    submitRename(key)
  } else if (e.key === 'Escape') {
    cancelRename()
  }
}

async function handleNewSession() {
  if (store.streaming) return
  removeImage()
  store.newSession()
}

/** 处理交互式按钮点击 */
async function handleAction(command: string) {
  const pending = store.sendMessage(command)
  scrollAfterSend()
  await pending
}

/** 澄清卡点选：以候选问句作为用户消息重发，意图明确后进入正常调度 */
function onClarifySelect(command: string) {
  if (!command || store.streaming) return
  store.clarifyRequest = null
  store.sendMessage(command)
}

function onClarifyReply(answer: string, id: string) {
  const pending = store.sendMessage(answer, id)
  scrollAfterSend()
  return pending
}
</script>

<template>
  <aside id="qtrader-chat" ref="panelRef" class="ai-panel"
    :class="{ 'is-reviewing': traceId, 'is-reading-wide': wideReading }" aria-label="AI 助手"
    :style="{ '--conversation-width': panelWidth + 'px' }">
    <!-- 拖动条 -->
    <div v-show="!wideReading || traceId" class="ai-drag-handle" @pointerdown.prevent="onDragStart"></div>

    <!-- Header -->
    <div class="ai-header">
      <div class="ai-header-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
        </svg>
      </div>
      <div class="ai-header-title">
        <span>AI 助手</span>
        <small v-if="sessionTitle" :title="sessionTitle">{{ sessionTitle }}</small>
      </div>
      <button v-if="!traceId" type="button" class="reading-width" aria-label="宽屏阅读"
        :aria-pressed="wideReading" :title="wideReading ? '恢复原宽度' : '加宽对话阅读区'" @click="wideReading = !wideReading">
        宽屏
      </button>
      <button class="ai-header-history" @click="openHistory" title="历史记录" aria-label="历史记录">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <circle cx="12" cy="12" r="10" /><polyline points="12 6 12 12 16 14" />
        </svg>
      </button>
      <button class="ai-header-new" @click="handleNewSession" title="新对话" aria-label="新对话">+</button>
      <button class="ai-header-close" @click="emit('close')" title="关闭" aria-label="关闭 AI 面板">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" />
        </svg>
      </button>
    </div>

    <div class="chat-workspace">
      <div class="conversation-pane">
    <!-- 消息列表 -->
    <div class="ai-messages" ref="messagesRef" aria-label="对话消息" @scroll="onMessagesScroll">
      <div v-if="!store.messages.length && !store.streaming" class="chat-empty">
        <h2>开始新对话</h2>
        <p>可以查询行情、账户和交易计划。</p>
        <p>可以直接问「联网查一下储能板块近期走势」。</p>
      </div>
      <article v-for="(msg, i) in store.messages" :key="`${store.sessionId}-${i}`" class="ai-msg"
        :class="[msg.role === 'user' ? 'user' : 'bot', { 'is-inspected': msg.trace_id && (msg.trace_id === traceId || traceStack.includes(msg.trace_id)) }]">
        <div v-if="msg.role === 'assistant'" class="reply-heading">AI 助手</div>
        <div v-if="msg.collapseBody && !expandedMessages.has(i)" class="collapsed-preview" @click="toggleExpand(i)">
          {{ firstLine(msg.content) || '交易计划预览已生成（点击展开）' }}
        </div>
        <div v-show="!msg.collapseBody || expandedMessages.has(i)">
          <div v-if="msg.images?.length" class="message-images">
            <div v-for="(image, index) in msg.images" :key="index" class="message-image">
              <a :href="originalImageUrl(image)" target="_blank" rel="noopener" :aria-label="`查看第 ${index + 1} 张原图 ${image.filename}`">
                <img :src="originalImageUrl(image)" :alt="`图 ${index + 1}，${image.filename}`" loading="lazy" />
              </a>
              <button type="button" :disabled="store.streaming" @click="useHistoryImage(image)">引用图 {{ index + 1 }}</button>
            </div>
          </div>
          <div v-if="msg.content" class="message-content">
            <ChatAnswerContent v-if="msg.role === 'assistant'" :content="msg.content" :chart="msg.delivery?.chart"
              :outcomes="msg.delivery?.outcomes" :presentation="msg.delivery?.presentation" />
            <MarkdownRender v-else mode="chat" :content="msg.content" :final="true" />
          </div>
        </div>
        <details v-if="msg.role === 'assistant' && (msg.delivery?.process || msg.tool_infos?.length || msg.trace_id)"
          class="turn-footer analysis-process">
          <summary>{{ msg.delivery?.process?.entries?.length || msg.tool_infos?.length ? '查看本轮过程' : '分析过程' }}</summary>
          <div class="process-content">
            <ChatTurnProcess :entries="msg.delivery?.process?.entries" :tools="msg.tool_infos" />
            <p v-for="(step, index) in msg.delivery?.process?.steps" :key="index">{{ step }}</p>
            <p v-if="msg.delivery?.process?.sources?.length" class="process-sources">
              资料来自 {{ msg.delivery.process.sources.join('、') }}
            </p>
            <p v-if="msg.delivery?.coverage && msg.delivery.coverage !== 'completed'">
              {{ executionState(msg.delivery.coverage) }}
            </p>
            <button v-if="msg.trace_id" type="button" class="turn-trace-button"
              :aria-controls="traceId ? reviewId : undefined"
              :aria-expanded="msg.trace_id === traceId || traceStack.includes(msg.trace_id)"
              @click="openTurnTrace(msg.trace_id, $event)">查看轨迹</button>
          </div>
        </details>
        <!-- 交互式按钮 -->
        <div v-if="msg.interactive_actions && msg.interactive_actions.length > 0" class="interactive-actions">
          <button
            v-for="(action, idx) in msg.interactive_actions"
            :key="idx"
            :class="['action-btn', action.style]"
            @click="handleAction(action.command)"
            :disabled="store.streaming">
            {{ action.label }}
          </button>
        </div>
      </article>

      <div v-if="store.streaming" class="ai-msg bot">
        <div v-if="store.activeTraceId || !store.streamingContent || store.processEntries.length" class="turn-progress">
          <span v-if="!store.streamingContent" role="status" :class="{ 'progress-announcement': store.processEntries.length }">
            {{ store.turnProgress || (store.activeTraceId ? '已接收问题，准备分析。' : '正在连接 AI 助手…') }}
          </span>
          <details v-if="store.processEntries.length" class="live-process" open>
            <summary>本轮分析</summary>
            <ChatTurnProcess :entries="store.processEntries" />
          </details>
          <button v-if="store.activeTraceId" type="button" class="turn-trace-button"
            @click="openTurnTrace(store.activeTraceId, $event)">查看实时轨迹</button>
        </div>
        <!-- 流式内容（markstream-vue 增量状态机渲染，零闪烁） -->
        <div v-if="store.streamingContent" class="streaming-text">
          <MarkdownRender mode="chat" :content="store.streamingContent" :final="false" :typewriter="'precise'" :smooth-streaming="true"
                          :smooth-streaming-options="smoothOptions" :batch-rendering="false" />
        </div>
        <span v-if="store.streamingContent" class="cursor-blink" aria-hidden="true">|</span>
      </div>

      <!-- TriggerFlow 交易计划确认门：确认 / 修改 / 取消三态 -->
      <section v-if="store.planFlowUnknown" class="plan-recovery" role="status" aria-label="交易计划状态待核对">
        <p>交易计划状态待核对。{{ store.planFlowError }}</p>
        <button type="button" :disabled="store.planFlowBusy" @click="store.restorePlanFlow(store.sessionId)">查询结果</button>
        <button v-if="store.planFlowRetryable" type="button" :disabled="store.planFlowBusy"
                @click="store.retryPlanFlow()">原样重试</button>
      </section>
      <div v-if="store.planFlowConfirm" :hidden="store.planFlowUnknown">
        <PlanFlowConfirmCard
          :confirm="store.planFlowConfirm"
          :busy="store.planFlowBusy"
          :error="store.planFlowError"
          @confirmed="store.confirmPlanFlowCard"
          @cancelled="store.cancelPlanFlowCard"
        />
      </div>

      <!-- 交易告警卡：只提示交易通道未接入，不提供下单/撤单执行入口 -->
      <OrderProposalCard
        v-if="store.orderProposal"
        :proposal="store.orderProposal"
        @resolved="store.orderProposal = null"
      />

      <ClarifyCard
        v-for="clarify in store.clarifications"
        :key="clarify.id"
        :clarify="clarify"
        :disabled="store.streaming"
        @reply="onClarifyReply"
      />
      <ClarifyCard
        v-if="store.clarifyRequest"
        :clarify="store.clarifyRequest"
        :disabled="store.streaming"
        @select="onClarifySelect"
      />
    </div>

    <!-- 输入区 -->
    <p v-if="store.stopping || store.stopError" class="ai-stop-status" role="status">
      {{ store.stopError || '正在停止本轮回复' }}
    </p>
    <div v-if="draftImages.length && !store.streaming" class="image-draft">
      <span class="draft-count">已选 {{ draftImages.length }}/5 张</span>
      <div v-for="(image, index) in draftImages" :key="index" class="draft-item">
        <img :src="image.url" alt="待发送图片预览" />
        <span :title="image.name">{{ index + 1 }}. {{ image.name }}</span>
        <button type="button" :aria-label="`移除图片 ${index + 1}`" @click="removeImage(index)">移除</button>
      </div>
    </div>
    <p v-if="imageError" class="image-error" role="alert">{{ imageError }}</p>
    <div class="ai-input">
      <input :id="imagePickerId" type="file" multiple class="image-picker" accept="image/png,image/jpeg,image/webp"
             :disabled="store.streaming" @change="onImagePicker" />
      <label :for="imagePickerId" class="image-picker-label" title="每条最多 5 张，也可 Ctrl+V 粘贴">添加图片</label>
      <textarea ref="inputRef" aria-label="输入消息" placeholder="输入消息，或 Ctrl+V 粘贴图片" rows="1"
                @keydown="onKeydown" @paste="onImagePaste" />
      <button v-if="store.streaming" type="button" aria-label="停止本轮回复" title="停止本轮回复"
              :disabled="!store.activeTraceId || store.stopping" @click="store.cancelCurrentTurn()">
        <svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2" /></svg>
      </button>
      <button v-else type="button" aria-label="发送消息" @click="send">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <line x1="22" y1="2" x2="11" y2="13" /><polygon points="22 2 15 22 11 13 2 9 22 2" />
        </svg>
      </button>
    </div>

      </div>
      <TraceDrawer
        class="chat-review" :embedded-id="reviewId" :open="!!traceId" :trace-id="traceId" :trace="trace" :tree="traceTree"
        :loading="traceLoading" :error="traceError" follow-links
        @close="closeTrace" @related="openTrace($event, true)" @retry="openTrace(traceId)"
      >
        <template #default="{ legacy }">
          <div v-if="traceStack.length || traceQuestion || (legacy && traceContinuations.length)" class="review-context">
            <button v-if="traceStack.length" type="button" class="turn-trace-button trace-back" @click="backToTrace">返回上一条轨迹</button>
            <details v-if="traceQuestion" class="trace-question" :key="traceId">
              <summary>本轮问题 <span>{{ traceQuestion }}</span></summary>
              <p>{{ traceQuestion }}</p>
            </details>
            <div v-if="legacy && traceContinuations.length" class="trace-continuations">
              <button v-for="link in traceContinuations" :key="link.clarification_id" type="button"
                class="turn-trace-button trace-continuation" @click="openTrace(link.id, true)">
                查看子任务 {{ link.task_id }} 的继续执行
              </button>
            </div>
          </div>
        </template>
      </TraceDrawer>
    </div>

    <!-- ── 历史记录弹窗 ── -->
    <Modal :show="showHistoryModal" @update:show="showHistoryModal = $event">
      <template #header>
        <span class="history-title">
          <span>历史记录</span>
          <button
            v-if="store.sessions.length > 0"
            :class="['history-batch-toggle', { active: store.manageMode }]"
            :disabled="store.managingSessions"
            @click="toggleBatchMode"
          >
            <svg v-if="!store.manageMode" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="3" width="7" height="7" rx="1" /><rect x="14" y="3" width="7" height="7" rx="1" /><rect x="3" y="14" width="7" height="7" rx="1" /><rect x="14" y="14" width="7" height="7" rx="1" />
            </svg>
            <svg v-else viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" />
            </svg>
            {{ store.manageMode ? '退出管理' : '管理' }}
          </button>
        </span>
      </template>
      <div class="history-search">
        <svg class="history-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" />
        </svg>
        <input
          class="history-search-input"
          :disabled="store.managingSessions"
          aria-label="搜索最近 50 条会话"
          v-model="searchQuery"
          placeholder="搜索最近 50 条会话"
          autofocus
        />
      </div>

      <!-- 批量操作工具栏 -->
      <div v-if="store.manageMode && store.sessions.length > 0" class="history-batch-toolbar">
        <label class="history-batch-check-all">
          <input
            type="checkbox"
            :checked="filteredSessions.length > 0 && filteredSessions.every(item => store.selectedSessionKeys.includes(item.key))"
            :disabled="store.managingSessions || store.loadingSessions"
            @change="store.toggleSelectAllSessions(filteredSessions.map(s => s.key))"
          />
          <span>全选 ({{ store.selectedSessionKeys.length }}/{{ filteredSessions.length }})</span>
        </label>
        <div class="history-batch-actions">
          <button
            class="history-batch-btn history-batch-delete"
            :disabled="store.managingSessions || store.loadingSessions || store.selectedSessionKeys.length === 0"
            @click="doBatchDelete"
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <polyline points="3 6 5 6 21 6" /><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
            </svg>
            删除选中
          </button>
          <button
            class="history-batch-btn history-batch-clear"
            :disabled="store.streaming || store.managingSessions || store.loadingSessions"
            @click="confirmClearAll"
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <polyline points="3 6 5 6 21 6" /><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" /><line x1="10" y1="11" x2="10" y2="17" /><line x1="14" y1="11" x2="14" y2="17" />
            </svg>
            清空全部
          </button>
        </div>
      </div>

      <!-- 清空全部二次确认 -->
      <div v-if="showClearConfirm" class="history-clear-confirm">
        <span class="history-clear-confirm-text">确认清空所有历史对话？此操作不可恢复。未显示的对话也会删除。</span>
        <div class="history-clear-confirm-btns">
          <button class="history-del-cancel" @click="showClearConfirm = false">取消</button>
          <button class="history-del-confirm" :disabled="store.managingSessions || store.streaming" @click="doClearAll">确认清空</button>
        </div>
      </div>

      <div v-if="store.sessionError" class="history-error" role="alert">
        <span>{{ store.sessionError }}</span>
        <button type="button" :disabled="store.managingSessions" @click="store.loadSessions()">刷新列表</button>
      </div>
      <div v-if="!store.sessionError || store.sessions.length" class="history-list" :inert="store.managingSessions">
        <div v-if="store.loadingSessions" class="history-state">加载中...</div>
        <div v-else-if="store.sessions.length === 0" class="history-state">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" class="history-empty-icon">
            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
          </svg>
          <span>暂无历史对话</span>
        </div>
        <div v-else-if="filteredSessions.length === 0" class="history-state">未找到匹配的会话</div>
        <template v-else>
          <div v-for="group in sessionGroups" :key="group.label" class="history-group">
            <div class="history-group-label">{{ group.label }}</div>
            <div
              v-for="s in group.items"
              :key="s.key"
              :class="['history-item', { active: s.key === store.sessionId, selected: store.manageMode && store.selectedSessionKeys.includes(s.key) }]"
              @click="store.manageMode ? store.toggleSessionSelected(s.key) : handleSelectSession(s.key)"
            >
              <div v-if="store.manageMode" class="history-item-checkbox" @click.stop>
                <input
                  type="checkbox"
                  :aria-label="`选择${s.title || '新对话'}`"
                  :checked="store.selectedSessionKeys.includes(s.key)"
                  @change="store.toggleSessionSelected(s.key)"
                />
              </div>
              <div class="history-item-content">
                <div class="history-item-main">
                  <template v-if="editingKey === s.key">
                    <input
                      class="history-rename-input"
                      aria-label="新会话标题"
                      v-model="editingTitle"
                      @keydown="onRenameKeydown($event, s.key)"
                      @blur="submitRename(s.key)"
                      @click.stop
                      autofocus
                    />
                  </template>
                  <template v-else>
                    <span class="history-item-title" :title="s.title">{{ s.title || '新对话' }}</span>
                  </template>
                </div>
                <div class="history-item-meta">
                  <span class="history-item-time">{{ relativeTime(s.updated_at) }}</span>
                  <span class="history-item-count">{{ s.msg_count }} 条</span>
                  <template v-if="!store.manageMode">
                    <button
                      v-if="deleteConfirmKey !== s.key"
                      class="history-item-rename"
                      @click.stop="startRename(s.key, s.title)"
                      title="重命名"
                    >
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7" />
                        <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z" />
                      </svg>
                    </button>
                    <button
                      v-if="deleteConfirmKey !== s.key"
                      class="history-item-del"
                      :disabled="store.streaming && s.key === store.sessionId"
                      @click.stop="confirmDelete(s.key)"
                      title="删除会话"
                    >&times;</button>
                    <template v-if="deleteConfirmKey === s.key">
                      <button class="history-del-confirm" @click.stop="doDelete(s.key)">确认</button>
                      <button class="history-del-cancel" @click.stop="cancelDelete()">取消</button>
                    </template>
                  </template>
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>
    </Modal>
  </aside>
</template>

<style scoped>
.plan-recovery {
  padding: 12px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface);
}
.plan-recovery button { margin: 8px 8px 0 0; }
.ai-panel {
  --chat-available: calc(100vw - var(--sidebar-width));
  width: min(var(--conversation-width), var(--chat-available));
  height: calc(100vh - 48px); /* 减去底部状态栏高度 */
  background: var(--color-surface);
  border-left: 1px solid var(--color-border);
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  position: relative;
  z-index: var(--z-ai-panel);
}

.chat-workspace { flex: 1; display: grid; grid-template-columns: minmax(0, 1fr); min-height: 0; }
.conversation-pane { min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.ai-panel.is-reviewing { width: min(calc(var(--conversation-width) + 760px), var(--chat-available)); }
.ai-panel.is-reading-wide:not(.is-reviewing) {
  width: min(800px, var(--chat-available));
  max-width: var(--chat-available);
}
.reading-width {
  min-height: 28px;
  padding: 2px var(--space-2);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-secondary);
  background: var(--color-surface);
  font: inherit;
  font-size: var(--text-sm);
  white-space: nowrap;
  cursor: pointer;
}
.reading-width:hover, .reading-width[aria-pressed="true"] { background: var(--color-primary-bg); color: var(--color-primary); }
.reading-width:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.chat-review { border-left: 1px solid var(--color-border); }

@media (min-width: 1500px) {
  .is-reviewing .chat-workspace { grid-template-columns: minmax(280px, 1fr) minmax(0, min(69%, 760px)); }
}

@media (max-width: 1499px) {
  .is-reviewing .conversation-pane { display: none; }
  .ai-panel.is-reviewing { width: min(760px, var(--chat-available)); }
  .chat-review { border-left: 0; }
}

@media (max-width: 900px) {
  .ai-panel { --chat-available: calc(100vw - var(--sidebar-collapsed)); }
}

/* ── 拖动条 ── */
.ai-drag-handle {
  position: absolute;
  left: -3px;
  top: 0;
  width: 6px;
  height: 100%;
  cursor: col-resize;
  z-index: 10;
}
.ai-drag-handle:hover {
  background: rgba(26, 115, 232, 0.12);
}

/* ── Header ── */
.ai-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--color-border);
  flex-shrink: 0;
}
.ai-header-icon {
  width: 28px;
  height: 28px;
  background: var(--color-primary-bg);
  border-radius: var(--radius-md);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--color-primary);
  flex-shrink: 0;
}
.ai-header-icon svg {
  width: 15px;
  height: 15px;
}
.ai-header-title {
  display: grid;
  gap: 2px;
  min-width: 0;
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--color-text);
  flex: 1;
}
.ai-header-title small {
  overflow: hidden;
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  font-weight: 400;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ai-header-history {
  width: 28px;
  height: 28px;
  border: none;
  background: transparent;
  color: var(--color-text-muted);
  border-radius: var(--radius-sm);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: var(--transition-fast);
}
.ai-header-history:hover {
  background: var(--color-surface-hover);
  color: var(--color-text);
}
.ai-header-history svg {
  width: 16px;
  height: 16px;
}
.ai-header-new {
  width: 24px;
  height: 24px;
  border: none;
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  border-radius: var(--radius-sm);
  cursor: pointer;
  font-size: 16px;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: var(--transition-fast);
}
.ai-header-new:hover {
  background: var(--color-border);
  color: var(--color-text);
}
.ai-header-close {
  width: 24px;
  height: 24px;
  border: none;
  background: transparent;
  color: var(--color-text-muted);
  border-radius: var(--radius-sm);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: var(--transition-fast);
}
.ai-header-close:hover {
  background: var(--color-surface-hover);
  color: var(--color-text);
}
.ai-header-close svg {
  width: 14px;
  height: 14px;
}

/* ── 消息区 ── */
.ai-messages {
  flex: 1;
  overflow-y: auto;
  padding: var(--space-4);
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}
.ai-msg {
  max-width: 100%;
  padding: 8px 12px;
  border-radius: var(--radius-lg);
  font-size: var(--text-base);
  line-height: 1.6;
}
.ai-msg.bot {
  min-width: 0;
  align-self: stretch;
  padding: 0 0 var(--space-3);
  color: var(--color-text);
}
.ai-msg.user {
  align-self: flex-end;
  max-width: 92%;
  background: var(--color-primary-bg);
  color: var(--color-text);
  overflow-wrap: anywhere;
}
.reply-heading {
  margin-bottom: var(--space-2);
  font-weight: 650;
  color: var(--color-text);
}
.chat-empty {
  margin: auto 0;
  padding: var(--space-4) 0;
}
.chat-empty h2 { margin: 0; font-size: var(--text-lg); }
.chat-empty p {
  color: var(--color-text-secondary);
  margin: var(--space-2) 0 0;
  line-height: 1.6;
}

/* 强制覆盖用户消息中的所有元素样式 */
.ai-msg.user :deep(*) {
  font-size: 12px !important;
  line-height: 1.5 !important;
  margin: 0 !important;
  padding: 0 !important;
}

/* 只调整回答正文，不覆盖回溯控件的字号和行高。 */
.ai-msg.bot .message-content {
  font-size: var(--text-base);
  line-height: 1.65;
}
.message-content :deep(.markstream-vue), .streaming-text :deep(.markstream-vue) {
  --ms-text-body: var(--text-md);
  --ms-leading-body: 1.7;
}
.message-content :deep(.markdown-renderer > .node-slot + .node-slot),
.streaming-text :deep(.markdown-renderer > .node-slot + .node-slot) { margin-block-start: var(--space-2); }

/* ── 输入区 ── */
.ai-stop-status {
  margin: 0;
  padding: 4px 16px;
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.image-picker { position: absolute; width: 1px; height: 1px; clip-path: inset(50%); overflow: hidden; }
.image-picker-label, .image-draft button, .message-image button { cursor: pointer; color: inherit; font-size: 12px; }
.image-picker-label { padding: 6px 3px; white-space: nowrap; align-self: center; }
.image-picker:focus-visible + label { outline: 2px solid currentColor; outline-offset: 2px; }
.image-picker:disabled + label { opacity: .5; cursor: default; }
.image-draft, .message-image { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.image-draft { padding: 6px 12px; max-height: 170px; overflow-y: auto; }
.draft-count { width: 100%; font-size: 12px; }
.draft-item { display: grid; grid-template-columns: 48px minmax(0, 1fr) auto; align-items: center; gap: 5px; width: 100%; }
.draft-item img { width: 48px; height: 36px; object-fit: contain; }
.draft-item span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.message-images { display: flex; flex-wrap: wrap; gap: 8px; }
.message-image { flex-direction: column; align-items: flex-start; }
.image-draft span { overflow-wrap: anywhere; }
.image-draft img, .message-image img { display: block; max-width: 140px; max-height: 84px; object-fit: contain; border-radius: 4px; }
.image-draft button, .message-image button { border: 0; background: none; text-decoration: underline; }
.image-error { padding: 4px 12px; margin: 0; color: var(--clr-down, #bd4338); }

.ai-input {
  display: flex;
  gap: 8px;
  padding: 12px 16px;
  border-top: 1px solid var(--color-border);
  align-items: center;
}
.ai-input textarea {
  flex: 1;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  padding: 8px 12px;
  font-size: var(--text-sm);
  outline: none;
  resize: none;
  font-family: inherit;
  background: var(--color-surface-alt);
  color: var(--color-text);
}
.ai-input textarea:focus {
  border-color: var(--color-primary);
  box-shadow: 0 0 0 2px var(--color-primary-bg);
}
.ai-input textarea::placeholder {
  color: var(--color-text-placeholder);
}
.ai-input button {
  width: 36px;
  height: 36px;
  border: none;
  border-radius: var(--radius-md);
  background: var(--color-primary);
  color: #fff;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  transition: var(--transition-fast);
}
.ai-input button:hover {
  background: var(--color-primary-hover);
}
.ai-input button:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.ai-input button svg {
  width: 15px;
  height: 15px;
}

.collapsed-preview {
  cursor: pointer;
  color: var(--color-primary);
  font-size: var(--text-sm);
  padding: 2px 0;
  user-select: none;
}
.collapsed-preview:hover {
  text-decoration: underline;
}

.turn-progress {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin-bottom: var(--space-2);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.live-process { flex: 1 0 100%; min-width: 0; }
.live-process > summary { font-weight: 600; color: var(--color-text); }
.progress-announcement {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

/* ── 闪烁光标 ── */
.cursor-blink {
  animation: blink 1s step-end infinite;
  color: var(--color-text-muted);
}
.streaming-text {
  /* markstream-vue 会自行渲染，此处只控制容器 */
}

/* 消息内容容器（已完成消息） */
.message-content {
  /* 确保 markstream-vue 渲染的内容正确显示 */
}

.turn-footer {
  margin-top: var(--space-3);
  padding-top: var(--space-2);
  border-top: 1px solid var(--color-border-light);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.is-inspected .turn-footer { border-color: var(--color-primary); }

.turn-trace-button {
  display: inline-flex;
  justify-self: start;
  align-items: center;
  gap: var(--space-1);
  min-height: 32px;
  padding: 2px var(--space-2);
  border: 0;
  border-radius: var(--radius-sm);
  color: var(--color-primary);
  background: var(--color-primary-bg);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

.turn-trace-button:hover {
  background: var(--color-surface-hover);
  text-decoration: underline;
}
.turn-trace-button:focus-visible, .analysis-process > summary:focus-visible, .live-process > summary:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}

.analysis-process > summary, .live-process > summary {
  width: fit-content;
  min-block-size: 30px;
  padding-block: var(--space-1);
  cursor: pointer;
}
.analysis-process > summary:hover, .live-process > summary:hover { color: var(--color-text); }
.process-content { padding-block-end: var(--space-1); }
.process-content p { margin: 0 0 var(--space-2); overflow-wrap: anywhere; line-height: 1.55; }
.process-sources { color: var(--color-text-secondary); }
.review-context {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-2);
  padding-bottom: var(--space-2);
  border-bottom: 1px solid var(--color-border-light);
}
.trace-continuations { display: flex; flex-wrap: wrap; gap: var(--space-2); }
.trace-question { color: var(--color-text-secondary); overflow-wrap: anywhere; }
.trace-question summary { cursor: pointer; color: var(--color-text); }
.trace-question summary span {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-secondary);
}
.trace-question[open] summary span { display: none; }
.trace-question p {
  margin: var(--space-1) 0 0;
  white-space: pre-wrap;
}

@keyframes blink {
  50% { opacity: 0; }
}

/* ── 交易计划确认卡 ── */

/* ── 历史记录弹窗：搜索框 ── */
.history-search {
  position: relative;
  margin-bottom: 12px;
}
.history-search-icon {
  position: absolute;
  left: 10px;
  top: 50%;
  transform: translateY(-50%);
  width: 14px;
  height: 14px;
  color: var(--color-text-muted);
  pointer-events: none;
}
.history-search-input {
  width: 100%;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  padding: 8px 12px 8px 32px;
  font-size: 13px;
  outline: none;
  background: var(--color-surface-alt);
  color: var(--color-text);
  box-sizing: border-box;
}
.history-search-input:focus {
  border-color: var(--color-primary);
  box-shadow: 0 0 0 2px var(--color-primary-bg);
}
.history-search-input::placeholder {
  color: var(--color-text-placeholder);
}

/* ── 历史记录弹窗：列表 ── */
.history-list {
  max-height: 50vh;
  overflow-y: auto;
}
.history-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 0;
  color: var(--color-danger);
  font-size: 13px;
  overflow-wrap: anywhere;
}
.history-error button {
  flex-shrink: 0;
  background: var(--color-surface);
  color: var(--color-primary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  padding: 6px 10px;
  cursor: pointer;
}
.history-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 0;
  color: var(--color-text-muted);
  font-size: 13px;
  gap: 8px;
}
.history-empty-icon {
  width: 32px;
  height: 32px;
  opacity: 0.4;
}

/* ── 时间分组 ── */
.history-group {
  margin-bottom: 4px;
}
.history-group-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--color-text-muted);
  padding: 8px 4px 4px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
}
.history-item {
  display: flex;
  align-items: center;
  padding: 10px 8px;
  border-radius: var(--radius-md);
  border: 1px solid transparent;
  cursor: pointer;
  transition: var(--transition-fast);
  margin-bottom: 2px;
}
.history-item:hover {
  background: var(--color-surface-hover);
}
.history-item.active {
  background: var(--color-primary-bg);
  border: 1px solid var(--color-primary);
}
.history-item-content {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.history-item-main {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  color: var(--color-text);
  margin-bottom: 4px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.history-item-title {
  cursor: text;
}
.history-rename-input {
  width: 100%;
  border: 1px solid var(--color-primary);
  border-radius: var(--radius-sm);
  padding: 2px 6px;
  font-size: 13px;
  background: var(--color-surface);
  color: var(--color-text);
  outline: none;
  box-sizing: border-box;
}
.history-item-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--color-text-muted);
  flex: 1;
  min-width: 0;
}
.history-item-time { flex: 1; }
.history-item-rename {
  width: 20px;
  height: 20px;
  border: none;
  background: transparent;
  color: var(--color-text-muted);
  border-radius: var(--radius-sm);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition: var(--transition-fast);
}
.history-item:hover .history-item-rename {
  opacity: 1;
}
.history-item-rename:hover {
  color: var(--color-primary);
  background: var(--color-primary-bg);
}
.history-item-rename svg {
  width: 13px;
  height: 13px;
}
.history-item-del {
  width: 20px;
  height: 20px;
  border: none;
  background: transparent;
  color: var(--color-text-muted);
  border-radius: var(--radius-sm);
  cursor: pointer;
  font-size: 16px;
  display: flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition: var(--transition-fast);
}
.history-item:hover .history-item-del {
  opacity: 1;
}
.history-item-del:hover {
  color: var(--color-danger);
  background: rgba(229, 57, 53, 0.1);
}
.history-del-confirm,
.history-del-cancel {
  border: none;
  border-radius: var(--radius-sm);
  padding: 2px 8px;
  font-size: 11px;
  cursor: pointer;
}
.history-del-confirm {
  background: var(--color-danger);
  color: #fff;
}
.history-del-cancel {
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
}

/* ── 批量管理模式 ── */
.history-title {
  display: flex;
  gap: 12px;
  align-items: center;
  justify-content: space-between;
}
.history-batch-toggle {
  display: flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--color-border);
  background: var(--color-surface-alt);
  color: var(--color-text-secondary);
  border-radius: var(--radius-md);
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  transition: var(--transition-fast);
  white-space: nowrap;
}
.history-batch-toggle:hover {
  border-color: var(--color-primary);
  color: var(--color-primary);
}
.history-batch-toggle.active {
  background: var(--color-danger);
  border-color: var(--color-danger);
  color: #fff;
}
.history-batch-toggle svg {
  width: 14px;
  height: 14px;
}

/* ── 批量操作工具栏 ── */
.history-batch-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  padding: 8px 4px;
  margin-bottom: 8px;
  border-bottom: 1px solid var(--color-border);
}
.history-batch-check-all {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--color-text-secondary);
  cursor: pointer;
  user-select: none;
}
.history-batch-check-all input[type="checkbox"] {
  accent-color: var(--color-primary);
  width: 14px;
  height: 14px;
  cursor: pointer;
}
.history-batch-actions {
  display: flex;
  gap: 6px;
}
.history-batch-btn {
  display: flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--color-border);
  background: var(--color-surface-alt);
  color: var(--color-text-secondary);
  border-radius: var(--radius-md);
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  transition: var(--transition-fast);
  white-space: nowrap;
}
.history-batch-btn svg {
  width: 13px;
  height: 13px;
}
.history-batch-btn:hover:not(:disabled) {
  color: var(--color-danger);
  border-color: var(--color-danger);
  background: rgba(229, 57, 53, 0.08);
}
.history-batch-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.history-batch-btn.history-batch-delete {
  color: var(--color-danger);
  border-color: var(--color-danger);
}
.history-batch-btn.history-batch-clear {
  color: var(--color-danger);
}

/* ── 清空全部二次确认 ── */
.history-clear-confirm {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  margin-bottom: 8px;
  background: rgba(229, 57, 53, 0.08);
  border: 1px solid var(--color-danger);
  border-radius: var(--radius-md);
  gap: 12px;
}
.history-clear-confirm-text {
  font-size: 12px;
  color: var(--color-danger);
  flex: 1;
}
.history-clear-confirm-btns {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
}

/* ── 会话项 checkbox + 选中态 ── */
.history-item-checkbox {
  display: flex;
  align-items: center;
  margin-right: 6px;
  flex-shrink: 0;
}
.history-item-checkbox input[type="checkbox"] {
  accent-color: var(--color-primary);
  width: 14px;
  height: 14px;
  cursor: pointer;
}
.history-item.selected {
  background: var(--color-primary-bg);
  border: 1px solid var(--color-primary);
}

/* ── Markdown 渲染样式（流式+已完成消息统一） ── */
.ai-msg.bot :deep(p),
.streaming-text :deep(p) {
  margin: 0 0 6px;
}
.ai-msg.bot :deep(p:last-child),
.streaming-text :deep(p:last-child) {
  margin-bottom: 0;
}
.ai-msg.bot :deep(ul),
.ai-msg.bot :deep(ol),
.streaming-text :deep(ul),
.streaming-text :deep(ol) {
  margin: 4px 0;
  padding-left: 18px;
}
.ai-msg.bot :deep(li),
.streaming-text :deep(li) {
  margin: 2px 0;
}
.ai-msg.bot :deep(strong),
.streaming-text :deep(strong) {
  font-weight: 600;
  color: var(--color-text);
}
.ai-msg.bot :deep(code),
.streaming-text :deep(code) {
  font-family: 'Cascadia Code', 'JetBrains Mono', 'Consolas', monospace;
  font-size: 12px;
  background: var(--color-surface);
  padding: 1px 5px;
  border-radius: 3px;
  color: var(--color-text-secondary);
}
.ai-msg.bot :deep(pre),
.streaming-text :deep(pre) {
  margin: 8px 0;
  padding: 10px 12px;
  background: var(--color-surface);
  border-radius: var(--radius-md);
  overflow-x: auto;
}
.ai-msg.bot :deep(pre code),
.streaming-text :deep(pre code) {
  background: none;
  padding: 0;
  border-radius: 0;
}
.ai-msg.bot :deep(a),
.streaming-text :deep(a) {
  color: var(--color-primary);
  text-decoration: none;
}
.ai-msg.bot :deep(a:hover),
.streaming-text :deep(a:hover) {
  text-decoration: underline;
}
.ai-msg.bot :deep(blockquote),
.streaming-text :deep(blockquote) {
  margin: 6px 0;
  padding: 2px 12px;
  border-left: 3px solid var(--color-border);
  color: var(--color-text-muted);
}

/* ── 表格：列少自动换行，列多横向滚动 ── */
.ai-msg.bot :deep(table),
.streaming-text :deep(table) {
  display: block;
  max-width: 100%;
  overflow-x: auto;
  border-collapse: collapse;
  margin: 8px 0;
  font-size: 12px;
}
.ai-msg.bot :deep(th),
.streaming-text :deep(th) {
  background: var(--color-surface);
  font-weight: 600;
  color: var(--color-text);
  border: 1px solid var(--color-border);
  padding: 6px 10px;
  text-align: left;
}
.ai-msg.bot :deep(td),
.streaming-text :deep(td) {
  border: 1px solid var(--color-border-light);
  padding: 5px 10px;
  color: var(--color-text-secondary);
}
.ai-msg.bot :deep(tr:nth-child(even)),
.streaming-text :deep(tr:nth-child(even)) {
  background: var(--color-surface-alt);
}

/* ── markstream-vue 暗色主题适配（强制覆盖默认样式） ── */
.ai-msg.bot :deep(.markdown-render),
.streaming-text :deep(.markdown-render),
.message-content :deep(.markdown-render) {
  color: var(--color-text-secondary);
  font-size: 12px !important;
  line-height: 1.5 !important;
  margin: 0 !important;
  padding: 0 !important;
}

/* 强制覆盖 markstream-vue 的所有块级元素样式 */
.ai-msg.bot :deep(.markdown-render *),
.streaming-text :deep(.markdown-render *),
.message-content :deep(.markdown-render *) {
  font-size: inherit !important;
  line-height: inherit !important;
  margin: 0 !important;
  padding: 0 !important;
}

/* 强制覆盖 markstream-vue 的 p/ul/ol 等块级元素样式 */
.ai-msg.bot :deep(.markdown-render p),
.streaming-text :deep(.markdown-render p),
.message-content :deep(.markdown-render p) {
  margin: 0 0 4px !important;
  font-size: 12px !important;
  line-height: 1.5 !important;
}

.ai-msg.bot :deep(.markdown-render ul),
.ai-msg.bot :deep(.markdown-render ol),
.streaming-text :deep(.markdown-render ul),
.streaming-text :deep(.markdown-render ol),
.message-content :deep(.markdown-render ul),
.message-content :deep(.markdown-render ol) {
  margin: 4px 0 !important;
  padding-left: 18px !important;
  font-size: 12px !important;
}

.ai-msg.bot :deep(.markdown-render li),
.streaming-text :deep(.markdown-render li),
.message-content :deep(.markdown-render li) {
  margin: 2px 0 !important;
  font-size: 12px !important;
}

.ai-msg.bot :deep(.markdown-render strong),
.streaming-text :deep(.markdown-render strong),
.message-content :deep(.markdown-render strong) {
  font-weight: 600 !important;
  color: var(--color-text) !important;
  font-size: 12px !important;
}

.ai-msg.bot :deep(.markdown-render blockquote),
.streaming-text :deep(.markdown-render blockquote),
.message-content :deep(.markdown-render blockquote) {
  margin: 6px 0 !important;
  padding: 2px 12px !important;
  border-left: 3px solid var(--color-border) !important;
  color: var(--color-text-muted) !important;
  font-size: 12px !important;
}

/* 代码块样式 */
.ai-msg.bot :deep(.markdown-render pre),
.streaming-text :deep(.markdown-render pre),
.message-content :deep(.markdown-render pre) {
  background: #1e1e1e;
  border-radius: 6px;
  padding: 12px;
  overflow-x: auto;
  margin: 8px 0;
  font-size: 13px;
}

.ai-msg.bot :deep(.markdown-render pre code),
.streaming-text :deep(.markdown-render pre code),
.message-content :deep(.markdown-render pre code) {
  background: transparent;
  padding: 0;
  color: #d4d4d4;
  font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
}

/* 行内代码 */
.ai-msg.bot :deep(.markdown-render code:not(pre code)),
.streaming-text :deep(.markdown-render code:not(pre code)),
.message-content :deep(.markdown-render code:not(pre code)) {
  background: rgba(255, 255, 255, 0.1);
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 0.9em;
  color: #e06c75;
}

/* 代码块语言标签 */
.ai-msg.bot :deep(.markdown-render .code-block-header),
.streaming-text :deep(.markdown-render .code-block-header),
.message-content :deep(.markdown-render .code-block-header) {
  display: flex;
  justify-content: space-between;
  align-items: center;
  background: #2d2d2d;
  padding: 6px 12px;
  border-radius: 6px 6px 0 0;
  font-size: 12px;
  color: #888;
}

/* 复制按钮 */
.ai-msg.bot :deep(.markdown-render .copy-btn),
.streaming-text :deep(.markdown-render .copy-btn),
.message-content :deep(.markdown-render .copy-btn) {
  background: transparent;
  border: 1px solid #555;
  color: #aaa;
  padding: 2px 8px;
  border-radius: 4px;
  cursor: pointer;
  font-size: 11px;
  transition: all 0.2s;
}
.ai-msg.bot :deep(.markdown-render .copy-btn:hover),
.streaming-text :deep(.markdown-render .copy-btn:hover),
.message-content :deep(.markdown-render .copy-btn:hover) {
  background: rgba(255, 255, 255, 0.1);
  color: #fff;
}

/* ── 交互式按钮 ── */
.interactive-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--color-border-light);
}

.action-btn {
  padding: 8px 16px;
  border: none;
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
  font-weight: 500;
  cursor: pointer;
  transition: var(--transition-fast);
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.action-btn.primary {
  background: var(--color-primary);
  color: #fff;
}

.action-btn.primary:hover:not(:disabled) {
  background: var(--color-primary-hover);
  transform: translateY(-1px);
  box-shadow: 0 2px 8px rgba(26, 115, 232, 0.3);
}

.action-btn.secondary {
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  border: 1px solid var(--color-border);
}

.action-btn.secondary:hover:not(:disabled) {
  background: var(--color-border);
  color: var(--color-text);
}

.action-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.action-btn:active:not(:disabled) {
  transform: scale(0.98);
}

/* ── 响应式（P2-5）：窄屏封顶 AI 面板宽度，防止主内容区被裁切且无滚动条 ── */
@media (max-width: 1440px) {
  .ai-panel {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 48px;
    height: auto;
    max-width: min(560px, var(--chat-available));
    box-shadow: var(--shadow-lg);
  }
  .ai-panel.is-reviewing { max-width: min(1120px, calc(100vw - var(--sidebar-width))); }
}

@media (max-width: 600px) {
  .ai-panel, .ai-panel.is-reviewing, .ai-panel.is-reading-wide:not(.is-reviewing) { width: 100vw; max-width: 100vw; }
  .ai-drag-handle, .reading-width { display: none; }
}
</style>
