<script setup lang="ts">
/**
 * 新闻列表组件
 * - 从 marketStore 读取新闻数据
 * - 页码切换分页
 * - sentiment 标签 + 摘要显示
 * - 全文搜索（FULLTEXT ngram，spec 07 §6.1）
 */
import { ref, computed, watch } from 'vue'
import type { NewsItem } from '@/types'
import { useMarketStore } from '@/stores/market'
import { getFastNews, searchNews, type FastNewsItem, type FeedCoverage } from '@/api/market'
import { marketReadReason, marketSourceName, marketTime } from '@/utils/marketSource'
import FeedCoverageList from './FeedCoverageList.vue'
import Spinner from './Spinner.vue'
// 分页统一走 common/Pagination（P2-5：与 ReportList 的逐行重复已消除）
import Pagination from './Pagination.vue'

const store = useMarketStore()
const PAGE_SIZE = 10

const fastItems = ref<FastNewsItem[]>([])
const fastCoverage = ref<FeedCoverage[]>([])
const fastLoading = ref(false)
const fastFailed = ref(false)
let fastRequest = 0

async function loadFastNews(code: string) {
  const request = ++fastRequest
  fastLoading.value = !!code
  fastFailed.value = false
  if (!code) return
  try {
    const response = await getFastNews(code)
    if (request !== fastRequest) return
    fastFailed.value = response.code !== 200
    if (!fastFailed.value) {
      fastItems.value = response.data?.items ?? []
      fastCoverage.value = response.data?.coverage ?? []
    }
  } catch {
    if (request === fastRequest) fastFailed.value = true
  } finally {
    if (request === fastRequest) fastLoading.value = false
  }
}

watch(() => store.code, (code) => {
  fastItems.value = []
  fastCoverage.value = []
  void loadFastNews(code)
}, { immediate: true })

// ── 全文搜索 ──
const q = ref('')
const results = ref<NewsItem[]>([])
const searchError = ref('')
let searchRequest = 0
const searching = ref(false)
const searched = ref(false)
const displayItems = computed(() => (searched.value ? results.value : store.newsItems))
const visibleFastItems = computed(() => {
  const articleIds = new Set(displayItems.value.flatMap(item => {
    const match = /^https?:\/\/(?:[\w-]+\.)*eastmoney\.com\/a\/(\d+)\.html(?:[?#].*)?$/i.exec(item.url || '')
    return match ? [match[1]] : []
  }))
  return fastItems.value.filter(item => item.source === 'cls' || !articleIds.has(item.news_id))
})

watch(() => store.code, clearSearch)

async function onSearch(): Promise<void> {
  const kw = q.value.trim()
  if (!kw) { clearSearch(); return }
  const code = store.code
  const request = ++searchRequest
  searching.value = searched.value = true
  searchError.value = ''
  results.value = []
  try {
    const r = await searchNews(kw, code)
    if (request !== searchRequest || store.code !== code) return
    if (r.code !== 200 || !Array.isArray(r.data?.items)) throw new Error(r.msg || '新闻索引不可用')
    results.value = r.data.items
  } catch (e: any) {
    if (request === searchRequest && store.code === code) {
      searchError.value = e.response?.data?.msg || e.message || '请稍后重试'
    }
  } finally {
    if (request === searchRequest) searching.value = false
  }
}

function clearSearch(): void {
  ++searchRequest
  q.value = searchError.value = ''
  results.value = []
  searched.value = searching.value = false
}

function articleLink(url: string | undefined): string | undefined {
  return url && /^https?:\/\//i.test(url) ? url : undefined
}

function goPage(page: number) {
  store.switchNewsPage(page)
}

function sentimentLabel(s: string | null, analyzed: boolean): string {
  if (!analyzed) return '分析中...'  // 未精析：LLM 尚未分析，不显示中性
  if (s === 'bullish') return '利好'
  if (s === 'bearish') return '利空'
  return '中性'
}

function sentimentClass(s: string | null, analyzed: boolean): string {
  if (!analyzed) return 'tag-pending'
  if (s === 'bullish') return 'tag-bullish'
  if (s === 'bearish') return 'tag-bearish'
  return 'tag-neutral'
}
</script>

<template>
  <div class="news-list">
    <section v-if="store.code" class="fast-news" aria-label="关联快讯">
      <div class="fast-news-header">
        <strong>关联快讯</strong>
        <button type="button" class="news-refresh-btn" :disabled="fastLoading" @click="loadFastNews(store.code)">刷新快讯</button>
      </div>
      <FeedCoverageList :rows="fastCoverage" />
      <p v-if="fastLoading" class="fast-news-state">读取快讯中…</p>
      <p v-else-if="fastFailed" class="fast-news-state">快讯读取失败，请刷新重试</p>
      <p v-else-if="!fastItems.length" class="fast-news-state">暂无关联快讯</p>
      <p v-else-if="!visibleFastItems.length" class="fast-news-state">已在下方个股新闻显示</p>
      <div v-for="item in visibleFastItems" :key="item.url" class="fast-news-row">
        <a v-if="articleLink(item.url)" :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.title || item.summary }}</a>
        <span v-else>{{ item.title || item.summary }}</span>
        <span class="fast-news-state">
          {{ marketSourceName(item.source ?? 'eastmoney') }}
          · 发布 <time :datetime="item.published_at">{{ marketTime(item.published_at) }}</time>
          <span v-if="item.received_at"> · 收录 {{ marketTime(item.received_at) }}</span>
          <span v-if="item.fallback_reason"> · {{ marketSourceName(item.fallback_from) }}{{ marketReadReason(item.fallback_reason) }}</span>
        </span>
      </div>
    </section>
    <div class="news-toolbar">
      <span class="news-toolbar-info">{{ searched ? results.length : (store.newsTotal || 0) }} 条</span>
      <input v-model="q" aria-label="搜索个股新闻" class="news-search-input" placeholder="搜索新闻…" @keyup.enter="onSearch" />
      <button class="news-search-btn" :disabled="searching" @click="onSearch">
        {{ searching ? '搜索中' : '搜索' }}
      </button>
      <button v-if="searched" class="news-search-btn" @click="clearSearch">清除</button>
      <button class="news-refresh-btn" :class="{ refreshing: store.newsRefreshing }" @click="store.fetchNews(store.code, 1, true)" :disabled="store.newsRefreshing" title="手动采集新闻">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:12px;height:12px">
          <polyline points="23 4 23 10 17 10" />
          <polyline points="1 20 1 14 7 14" />
          <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />
        </svg>
        {{ store.newsRefreshing ? '刷新中...' : '刷新' }}
      </button>
    </div>

    <p v-if="!searched && store.newsRefresh?.status === 'failed'" class="news-empty">新闻刷新失败，现有结果未确认最新</p>
    <p v-else-if="!searched && store.newsRefresh?.status === 'partial'" class="news-empty">新闻只查完一部分，已显示成功获取的结果</p>
    <p v-else-if="!searched && store.newsRefresh?.status === 'busy'" class="news-empty">新闻采集繁忙，请稍后重试</p>
    <p v-else-if="!searched && store.newsRefresh?.status === 'collecting'" class="news-empty">正在从东方财富查询新闻…</p>
    <p v-else-if="!searched && store.newsRefresh?.status === 'completed'" class="fast-news-state">
      最近检查 {{ store.newsRefresh.checked_at?.replace('T', ' ').slice(0, 19) }}
      <span v-if="store.newsRefresh.count === 0"> · 无新增</span>
    </p>
    <div v-if="searchError" class="search-error" role="alert">搜索失败，{{ searchError }}</div>
    <Spinner v-else-if="searching" text="正在搜索新闻…" />
    <Spinner v-else-if="(store.newsLoading || store.newsRefreshing) && store.newsItems.length === 0 && !searched" text="加载新闻..." />

    <div v-else-if="!searched && store.newsTotal === 0 && (!store.newsRefresh || store.newsRefresh.status === 'completed')" class="news-empty">
      暂无相关新闻
    </div>

    <div v-else class="news-items">
      <div v-if="searched && results.length === 0" class="news-empty">无匹配新闻</div>
      <component
        :is="articleLink(item.url) ? 'a' : 'div'"
        v-for="item in displayItems"
        :key="item.id"
        class="news-item"
        :href="articleLink(item.url)" target="_blank" rel="noopener noreferrer"
      >
        <div class="news-title-row">
          <span class="news-tag" :class="sentimentClass(item.sentiment, !!item.analyzed_at)">
            {{ sentimentLabel(item.sentiment, !!item.analyzed_at) }}
          </span>
          <span class="news-title">{{ item.title }}</span>
          <span class="news-time">{{ item.publish_time?.slice(5, 16) || item.publish_time?.slice(0, 10) || item.fetched_at?.slice(5, 16) || '' }}</span>
        </div>
        <div class="news-meta">
          <span class="news-source">{{ item.source }}</span>
          <span v-if="item.summary" class="news-summary">{{ item.summary }}</span>
        </div>
      </component>

      <!-- 分页（搜索结果模式隐藏） -->
      <Pagination
        v-if="!searched"
        :page="store.newsPage"
        :total="store.newsTotal"
        :page-size="PAGE_SIZE"
        @change="goPage"
      />
    </div>
  </div>
</template>

<style scoped>
.news-list {
  font-size: 13px;
}
.fast-news {
  border-bottom: 1px solid var(--color-border-light);
  padding: 0 0 8px;
  margin-bottom: 8px;
}
.fast-news-header, .fast-news-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.fast-news-header { justify-content: space-between; flex-wrap: wrap; }
.fast-news-row {
  margin-top: 6px;
  flex-wrap: wrap;
  row-gap: 2px;
  padding-bottom: 5px;
  border-bottom: 1px solid var(--color-border-light);
  overflow-wrap: anywhere;
}
.fast-news-row a { color: var(--color-text); flex: 1 1 20em; text-decoration: none; line-height: 1.55; }
.fast-news-row a:hover, .fast-news-row a:focus-visible { color: var(--color-primary-hover); text-decoration: underline; }
.search-error { color: var(--color-danger); padding: 8px 0; }
.fast-news-row .fast-news-state { flex-shrink: 1; max-width: 100%; line-height: 1.6; }
.fast-news-row time { white-space: nowrap; }
.fast-news-row time, .fast-news-state {
  color: var(--color-text-muted);
  font-size: 11px;
  flex-shrink: 0;
}
.news-empty {
  text-align: center;
  padding: 40px 20px;
  color: var(--color-text-muted);
  font-size: 13px;
}
.news-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 0 0 6px;
  border-bottom: 1px solid var(--color-border-light);
  margin-bottom: 4px;
}
.news-toolbar-info {
  font-size: 11px;
  color: var(--color-text-muted);
  margin-right: auto;
}
.news-refresh-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: var(--color-text-secondary);
  background: none;
  border: none;
  cursor: pointer;
  padding: 2px 6px;
  border-radius: 3px;
  transition: all 0.2s;
}
.news-refresh-btn:hover { color: var(--color-primary); background: var(--color-surface-hover); }
.news-refresh-btn:disabled { cursor: not-allowed; opacity: 0.6; }
.news-refresh-btn.refreshing svg { animation: spin 1s linear infinite; }
.news-search-input {
  font-size: 11px;
  padding: 2px 6px;
  border: 1px solid var(--color-border-light);
  border-radius: 3px;
  width: 120px;
  background: none;
  color: inherit;
}
.news-search-btn {
  font-size: 11px;
  color: var(--color-text-secondary);
  background: none;
  border: 1px solid var(--color-border-light);
  cursor: pointer;
  padding: 2px 8px;
  border-radius: 3px;
}
.news-search-btn:hover { color: var(--color-primary); }
.news-search-btn:disabled { opacity: 0.6; cursor: not-allowed; }
@keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
.news-items {
  display: flex;
  flex-direction: column;
}
.news-item {
  padding: 10px 0;
  border-bottom: 1px solid var(--color-border-light);
  color: inherit;
  text-decoration: none;
  transition: background var(--transition-fast);
}
a.news-item:hover, a.news-item:focus-visible {
  background: var(--color-surface-hover);
}
.news-item:last-child {
  border-bottom: none;
}
.news-title-row {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 4px;
}
.news-tag {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 3px;
  flex-shrink: 0;
  font-weight: 600;
  line-height: 1.6;
}
.tag-bullish { background: var(--color-up-bg); color: var(--color-up); }
.tag-bearish { background: var(--color-down-bg); color: var(--color-down); }
.tag-neutral { background: var(--color-surface-hover); color: var(--color-text-muted); }
.tag-pending { background: transparent; color: var(--color-text-placeholder); border: 1px dashed var(--color-border); }
.news-title {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  line-height: 1.5;
  color: var(--color-text);
}
.news-time {
  font-size: 11px;
  color: var(--color-text-muted);
  flex-shrink: 0;
}
.news-meta {
  font-size: 11px;
  color: var(--color-text-secondary);
  display: flex;
  gap: 8px;
  padding-left: 38px;
}
.news-source {
  flex-shrink: 0;
}
.news-summary {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-muted);
}
</style>
