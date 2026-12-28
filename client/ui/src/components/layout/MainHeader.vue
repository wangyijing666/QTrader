<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { searchStocks, type MarketSearchEntry } from '@/api/market'
import { normalizeStockCode } from '@/utils/stockCode'
import NotificationBell from './NotificationBell.vue'

defineProps<{ title: string }>()

const router = useRouter()
const searchCode = ref('')
const suggestions = ref<MarketSearchEntry[]>([])
const active = ref(-1)
const feedback = ref('')
let debounceTimer: ReturnType<typeof setTimeout> | undefined
let searchVersion = 0

function clearSuggestions() {
  clearTimeout(debounceTimer)
  searchVersion++
  active.value = -1
  feedback.value = ''
  suggestions.value = []
}

async function requestSuggestions(query: string) {
  const version = ++searchVersion
  feedback.value = '查询中…'
  try {
    const response = await searchStocks(query, 10, true)
    if (version !== searchVersion) return
    if (response.code !== 200) throw new Error(response.msg || response.error || '服务未返回结果')
    suggestions.value = response.data ?? []
    active.value = -1
    feedback.value = suggestions.value.length ? '' : '未找到匹配的股票或指数，请核对名称或代码。'
    return suggestions.value
  } catch (e: any) {
    if (version !== searchVersion) return
    suggestions.value = []
    feedback.value = `查询失败，请重试（${e.message}）`
  }
}

function moveSelection(step: number) {
  const count = suggestions.value.length
  if (!count) return
  active.value = active.value < 0 ? (step === 1 ? 0 : count - 1) : (active.value + step + count) % count
  void nextTick(() => document.getElementById(`stock-option-${active.value}`)?.scrollIntoView({ block: 'nearest' }))
}

function openDetail(code: string) {
  clearSuggestions()
  searchCode.value = ''
  router.push(`/stock/${code}`)
}

async function doSearch(event?: KeyboardEvent) {
  if (event?.isComposing) return
  const query = searchCode.value.trim()
  if (!query) return
  const selected = suggestions.value[active.value]
  if (selected) return openDetail(selected.code)
  const code = normalizeStockCode(query)
  if (code) {
    openDetail(code)
    return
  }
  clearTimeout(debounceTimer)
  const matches = suggestions.value.length ? suggestions.value : await requestSuggestions(query)
  if (searchCode.value.trim() !== query) return
  const exact = matches?.filter(item => item.name.toUpperCase() === query.toUpperCase())
  if (exact?.length === 1) openDetail(exact[0].code)
}

function onInput() {
  clearSuggestions()
  const query = searchCode.value.trim()
  if (query) debounceTimer = setTimeout(() => void requestSuggestions(query), 200)
}

function onFocusOut(event: FocusEvent) {
  const container = event.currentTarget as HTMLElement
  if (!(event.relatedTarget instanceof Node) || !container.contains(event.relatedTarget)) clearSuggestions()
}

watch(searchCode, onInput)
onBeforeUnmount(clearSuggestions)
</script>

<template>
  <div class="main-header">
    <h1 class="header-title">{{ title }}</h1>
    <div class="header-right">
      <NotificationBell />
      <div class="stock-search" @focusout="onFocusOut" @keydown.esc="clearSuggestions">
        <input
          v-model="searchCode"
          aria-label="搜索股票或指数"
          placeholder="搜索股票或指数"
          role="combobox"
          autocomplete="off"
          aria-autocomplete="list"
          :aria-expanded="suggestions.length > 0"
          :aria-controls="suggestions.length ? 'stock-suggestions' : undefined"
          :aria-activedescendant="active >= 0 ? `stock-option-${active}` : undefined"
          @keydown.down.prevent="moveSelection(1)"
          @keydown.up.prevent="moveSelection(-1)"
          @keyup.enter="doSearch($event)"
          @focus="onInput"
        />
        <button type="button" class="search-btn" aria-label="搜索股票或指数" @click="doSearch()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14">
            <circle cx="11" cy="11" r="8" />
            <line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
        </button>
        <!-- 下拉提示 -->
        <ul v-if="suggestions.length" id="stock-suggestions" class="search-dropdown" role="listbox" aria-label="匹配的股票和指数">
          <li v-for="(item, i) in suggestions" :key="item.code" role="presentation">
            <button :id="`stock-option-${i}`" type="button" role="option" :aria-selected="i === active"
                    tabindex="-1" @mousedown.prevent @click="openDetail(item.code)">
              <span class="sd-code">{{ item.code }}</span>
              <span class="sd-name">{{ item.name }}</span>
            </button>
          </li>
        </ul>
        <div v-else-if="feedback" class="search-dropdown search-feedback" role="status">{{ feedback }}</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.main-header {
  position: relative;
  container: header / inline-size;
  z-index: var(--z-header);
  height: var(--header-height);
  background: var(--color-surface);
  border-bottom: 1px solid var(--color-border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 clamp(10px, 2vw, 24px);
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--color-text);
  flex-shrink: 0;
}

.header-title {
  margin: 0;
  font-size: inherit;
  font-weight: inherit;
  flex-shrink: 0;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  padding-inline-start: 8px;
}

.stock-search {
  position: relative;
  display: flex;
  min-width: 0;
  align-items: center;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  overflow: visible;
  transition: border-color 0.2s;
}

.stock-search:focus-within {
  border-color: var(--color-primary);
}

.stock-search input {
  width: 220px;
  min-width: 0;
  padding: 6px 10px;
  border: none;
  outline: none;
  background: transparent;
  font-size: 12px;
  color: var(--color-text);
  font-family: inherit;
}

.stock-search input::placeholder {
  color: var(--color-text-placeholder);
}

.search-btn {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border: none;
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  transition: color 0.2s;
}

.search-btn:hover {
  color: var(--color-primary);
}

/* 下拉提示 */
.search-dropdown {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  margin: 4px 0 0 0;
  padding: 4px 0;
  list-style: none;
  background: #fff;
  border: 1px solid #e0e0e0;
  border-radius: 6px;
  box-shadow: 0 4px 12px rgba(0,0,0,0.1);
  z-index: 1000;
  max-height: 320px;
  overflow-y: auto;
}

.search-dropdown button {
  width: 100%;
  border: 0;
  background: transparent;
  text-align: left;
  font-family: inherit;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  cursor: pointer;
  font-size: 13px;
  transition: background 0.12s;
}

.search-dropdown button:is(:hover, :focus-visible, [aria-selected=true]) {
  background: var(--color-primary-bg);
}
.search-feedback { padding: 10px 12px; color: var(--color-text-secondary); font-size: var(--text-base); font-weight: 400; }

.search-dropdown .sd-code {
  font-family: "SFMono-Regular", Consolas, monospace;
  font-size: 12px;
  color: var(--color-primary-hover);
  flex-shrink: 0;
}

.search-dropdown .sd-name {
  color: #333;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
@container header (max-width: 480px) {
  .header-right { gap: 6px; }
  .stock-search input { padding-inline: 6px; }
  .search-dropdown { left: auto; width: min(280px, 100cqi); }
}
</style>
