<script setup lang="ts">
defineOptions({ name: 'MemoryPage' })
/**
 * Agent 记忆知识库页（spec 43 §3.6）
 *
 * 三条约束：
 * 1. **只读 + 删除**：不允许直接编辑知识内容（原 spec 不变量）；
 * 2. **空数据不崩**：`items: []` 与 `data: null` 都渲染空态；
 * 3. **删除必须二次确认**（与 PlansPage / SimPage 的既有做法一致）。
 */
import { computed, onMounted, ref } from 'vue'
import {
  archiveMemory,
  deleteKnowledge,
  getKnowledge,
  searchKnowledge,
} from '@/api/memory'
import type { KnowledgeItem, KnowledgeKind, KnowledgeList } from '@/api/memory'

const KIND_LABELS: Record<KnowledgeKind, string> = {
  insight: '观点',
  rule: '规则',
  lesson: '教训',
  summary: '结论',
}

const PAGE_SIZE = 20

const kind = ref('')
const keyword = ref('')
const page = ref(1)
const data = ref<KnowledgeList | null>(null)
const loading = ref(false)
const error = ref('')
const notice = ref('')
const archiving = ref(false)

const items = computed<KnowledgeItem[]>(() => data.value?.items ?? [])
const totalPages = computed(() => {
  const total = data.value?.total ?? 0
  return Math.max(1, Math.ceil(total / PAGE_SIZE))
})
const isSearchMode = computed(() => keyword.value.trim().length > 0)

async function load() {
  loading.value = true
  error.value = ''
  try {
    if (isSearchMode.value) {
      const hits = await searchKnowledge(keyword.value.trim(), 50)
      data.value = { total: hits.length, page: 1, page_size: hits.length, items: hits }
    } else {
      data.value = await getKnowledge({
        kind: kind.value,
        page: page.value,
        page_size: PAGE_SIZE,
      })
    }
  } catch {
    error.value = '加载失败'
    data.value = null
  } finally {
    loading.value = false
  }
}

function onFilterChange() {
  page.value = 1
  void load()
}

function goPage(delta: number) {
  const next = page.value + delta
  if (next < 1 || next > totalPages.value) return
  page.value = next
  void load()
}

async function remove(item: KnowledgeItem) {
  const label = KIND_LABELS[item.kind] ?? '知识'
  if (!window.confirm(`确定删除这条${label}？删除后不可恢复。`)) return
  try {
    await deleteKnowledge(item.id)
    notice.value = '已删除'
    await load()
  } catch {
    error.value = '删除失败'
  }
}

async function runArchive() {
  archiving.value = true
  notice.value = ''
  try {
    const r = await archiveMemory(5)
    const purged = r.purged ? `，清理过期 ${r.purged} 条` : ''
    notice.value = `归档完成：新增 ${r.archived} 条，向量化 ${r.embedded} 条${purged}`
    await load()
  } catch {
    error.value = '归档失败'
  } finally {
    archiving.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="memory-page">
    <div class="memory-toolbar">
      <select v-model="kind" class="memory-kind" @change="onFilterChange">
        <option value="">全部类型</option>
        <option value="insight">观点</option>
        <option value="rule">规则</option>
        <option value="lesson">教训</option>
        <option value="summary">结论</option>
      </select>

      <input
        v-model="keyword"
        class="memory-search"
        placeholder="搜索历史结论…"
        @keyup.enter="onFilterChange"
      />
      <button class="memory-search-btn" @click="onFilterChange">搜索</button>
      <button class="memory-refresh" @click="load">刷新</button>
      <button class="memory-archive" :disabled="archiving" @click="runArchive">
        {{ archiving ? '归档中…' : '归档最近会话' }}
      </button>
      <span v-if="loading" class="memory-loading">加载中…</span>
      <span v-if="notice" class="memory-notice">{{ notice }}</span>
    </div>

    <div v-if="error" class="memory-error">{{ error }}</div>

    <div v-if="!loading && items.length === 0" class="memory-empty">
      暂无记忆。对话结束后会自动归档沉淀，也可点「归档最近会话」补跑，或让 AI 在你说「记住这个」时保存。
    </div>

    <ul v-else class="memory-list">
      <li v-for="item in items" :key="item.id" class="memory-item" :data-id="item.id">
        <div class="memory-item-head">
          <span class="memory-kind-badge" :data-kind="item.kind">
            {{ KIND_LABELS[item.kind] ?? item.kind }}
          </span>
          <span v-if="item.stock_code" class="memory-stock">{{ item.stock_code }}</span>
          <span class="memory-source">{{ item.source }}</span>
          <span class="memory-time">{{ item.created_at || '--' }}</span>
          <button class="memory-delete" @click="remove(item)">删除</button>
        </div>
        <p class="memory-content">{{ item.content }}</p>
        <p v-if="item.tags" class="memory-tags">{{ item.tags }}</p>
      </li>
    </ul>

    <div v-if="!isSearchMode && totalPages > 1" class="memory-pager">
      <button :disabled="page <= 1" @click="goPage(-1)">上一页</button>
      <span>{{ page }} / {{ totalPages }}</span>
      <button :disabled="page >= totalPages" @click="goPage(1)">下一页</button>
    </div>
  </div>
</template>

<style scoped>
.memory-page {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  color: var(--color-text);
}

.memory-toolbar {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.memory-kind,
.memory-search,
.memory-search-btn,
.memory-refresh,
.memory-archive,
.memory-pager button {
  padding: 6px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: inherit;
  font-size: var(--text-sm);
  font-family: inherit;
}

.memory-search {
  min-width: 220px;
}

.memory-search-btn,
.memory-refresh,
.memory-archive,
.memory-pager button {
  cursor: pointer;
  transition: var(--transition-fast);
}

.memory-search-btn:hover,
.memory-refresh:hover,
.memory-archive:hover,
.memory-pager button:hover {
  background: var(--color-surface-hover);
}

.memory-archive:disabled,
.memory-pager button:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.memory-loading,
.memory-notice {
  font-size: var(--text-sm);
  color: var(--color-text-muted);
}

.memory-error {
  font-size: var(--text-sm);
  color: var(--color-danger);
}

.memory-empty {
  padding: var(--space-6);
  text-align: center;
  color: var(--color-text-muted);
  background: var(--color-surface);
  border: 1px dashed var(--color-border-light);
  border-radius: var(--radius-lg);
}

.memory-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  list-style: none;
  padding: 0;
  margin: 0;
}

.memory-item {
  padding: var(--space-3);
  background: var(--color-surface);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
}

.memory-item-head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}

.memory-kind-badge {
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  font-size: var(--text-xs);
}

.memory-kind-badge[data-kind='rule'] {
  color: var(--color-warning);
}

.memory-kind-badge[data-kind='lesson'] {
  color: var(--color-danger);
}

.memory-stock {
  font-family: var(--font-mono);
}

.memory-delete {
  margin-left: auto;
  border: none;
  background: none;
  color: var(--color-danger);
  font-size: var(--text-xs);
  cursor: pointer;
  font-family: inherit;
}

.memory-content {
  margin: var(--space-2) 0 0;
  font-size: var(--text-md);
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.memory-tags {
  margin: var(--space-1) 0 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}

.memory-pager {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  color: var(--color-text-muted);
}
</style>
