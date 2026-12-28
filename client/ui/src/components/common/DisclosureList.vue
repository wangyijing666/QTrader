<script setup lang="ts">
import { ref, watch } from 'vue'
import { getDisclosures, type DisclosureItem, type FeedCoverage } from '@/api/market'
import { marketReadReason, marketSourceName, marketTime } from '@/utils/marketSource'
import FeedCoverageList from './FeedCoverageList.vue'

const props = defineProps<{ code: string }>()
const items = ref<DisclosureItem[]>([])
const coverage = ref<FeedCoverage[]>([])
const loading = ref(false)
const error = ref('')
let latest = 0

async function load() {
  const id = ++latest
  const code = props.code
  loading.value = !!code
  error.value = ''
  if (!code) return
  try {
    const response = await getDisclosures(code)
    if (id !== latest) return
    if (response.code !== 200 || !response.data) {
      error.value = '公告读取失败'
      return
    }
    items.value = response.data.items ?? []
    coverage.value = response.data.coverage ?? []
  } catch {
    if (id === latest) error.value = '公告读取失败'
  } finally {
    if (id === latest) loading.value = false
  }
}

watch(() => props.code, () => {
  items.value = []
  coverage.value = []
  void load()
}, { immediate: true })
</script>

<template>
  <section class="disclosure-list" aria-label="证券公告">
    <button type="button" class="read-button" :disabled="loading" @click="load">刷新公告</button>
    <FeedCoverageList :rows="coverage" />
    <p v-if="loading" role="status">正在读取公告</p>
    <p v-else-if="error" role="status">{{ error }}</p>
    <p v-else-if="!items.length" role="status">暂无已收录公告</p>
    <ul v-if="items.length" class="disclosure-items">
      <li v-for="item in items" :key="item.id">
        <a :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.title }}</a>
        <span class="disclosure-meta">
          披露 <time :datetime="item.published_at ?? item.date">{{ item.published_at ? marketTime(item.published_at) : item.date }}</time>
          · 收录 {{ marketTime(item.received_at) }}
          · {{ item.sources.map(marketSourceName).join('、') }}
          <span v-if="item.fallback_reason"> · {{ marketSourceName(item.fallback_from) }}{{ marketReadReason(item.fallback_reason) }}</span>
        </span>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.disclosure-list { padding: 10px 0; }
.read-button { padding: 5px 10px; }
.disclosure-items { display: grid; gap: 8px; padding-inline-start: 20px; }
.disclosure-meta { display: block; color: var(--color-text-muted); font-size: var(--text-xs); }
</style>
