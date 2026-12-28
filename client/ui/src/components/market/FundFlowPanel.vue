<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { getMarketFundFlows, type FundFlowData } from '@/api/market'
import { marketReadReason, marketSourceName, marketStateName, marketTime } from '@/utils/marketSource'

const props = defineProps<{ code?: string }>()
const data = ref<FundFlowData | null>(null)
const pending = ref(false)
const error = ref('')
const rows = computed(() => {
  const items = data.value?.items ?? []
  return props.code ? [...items].reverse() : items
})
const formatter = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
let request = 0

async function load() {
  const id = ++request
  pending.value = true
  error.value = ''
  try {
    const result = await getMarketFundFlows(props.code)
    if (id !== request) return
    if (result.code === 200 && result.data) data.value = result.data
    else error.value = '资金流读取失败'
  } catch {
    if (id === request) error.value = '资金流读取失败'
  } finally {
    if (id === request) pending.value = false
  }
}

watch(() => props.code, () => {
  data.value = null
  void load()
}, { immediate: true })

function amount(value?: number | null) {
  return value == null ? '缺失' : formatter.format(value)
}
</script>

<template>
  <section class="fund-flow" :aria-label="code ? '个股分钟资金流' : '行业资金流'">
    <div class="flow-toolbar">
      <span>{{ code ? '分档累计净流入' : (data?.classification || '东方财富行业板块') }} · 人民币元</span>
      <button type="button" :disabled="pending" @click="load">刷新资金流</button>
    </div>
    <p v-if="pending" role="status">正在读取资金流</p>
    <p v-else-if="error" role="status">{{ error }}</p>
    <p v-else-if="data" class="flow-meta" role="status">
      {{ marketSourceName(data.source) }} · {{ marketStateName(data.status) }}
      <span v-if="data.reason"> · {{ marketReadReason(data.reason) }}</span>
      <span v-if="data.covered_from && data.covered_to">
        · {{ marketTime(data.covered_from) }} 至 {{ marketTime(data.covered_to) }}
      </span>
      · 检查 {{ marketTime(data.checked_at) }}
    </p>
    <div v-if="rows.length" class="flow-scroll" role="region" aria-label="资金流明细" tabindex="0">
      <table>
        <thead><tr>
          <th scope="col">{{ code ? '源分钟' : '板块' }}</th>
          <th scope="col">主力净流入</th>
          <template v-if="code">
            <th scope="col">小单</th><th scope="col">中单</th><th scope="col">大单</th><th scope="col">超大单</th>
          </template>
          <th v-else scope="col">源更新时间</th>
        </tr></thead>
        <tbody><tr v-for="row in rows" :key="row.as_of || row.stock_code">
          <td>{{ row.as_of ? marketTime(row.as_of) : row.name }}</td>
          <td>{{ amount(row.main_cny) }}</td>
          <template v-if="code">
            <td>{{ amount(row.small_cny) }}</td><td>{{ amount(row.medium_cny) }}</td>
            <td>{{ amount(row.large_cny) }}</td><td>{{ amount(row.super_large_cny) }}</td>
          </template>
          <td v-else>{{ row.source_updated_at ? marketTime(row.source_updated_at) : '时间缺失' }}</td>
        </tr></tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.flow-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.flow-toolbar button { padding: 5px 10px; }
.flow-meta { color: var(--color-text-muted); font-size: var(--text-xs); }
.flow-scroll { max-height: 320px; overflow: auto; }
table { width: 100%; border-collapse: separate; border-spacing: 0; font-variant-numeric: tabular-nums; }
th, td { padding: 7px 9px; text-align: end; white-space: nowrap; border-bottom: 1px solid var(--color-border); }
th:first-child, td:first-child { text-align: start; }
th { position: sticky; top: 0; background: var(--color-surface); }
</style>
