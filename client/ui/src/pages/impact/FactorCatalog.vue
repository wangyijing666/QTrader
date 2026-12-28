<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { RouterLink } from 'vue-router'
import type { SelectionFactor } from '@/api/impactFactors'
import { aShareCode } from '@/api/closeFactors'

const props = defineProps<{ catalog: SelectionFactor[]; loading?: boolean; error?: string }>()
const emit = defineEmits<{ retry: [] }>()
const search = ref('')
const category = ref('')
const researchOnly = ref(false)
const diagnosing = ref('')
const symbol = ref('')
const symbolInput = ref<HTMLInputElement[]>([])
async function selectDiagnosis(key: string) {
  diagnosing.value = diagnosing.value === key ? '' : key
  await nextTick()
  if (diagnosing.value) symbolInput.value[0]?.focus()
}
const categories = computed(() => [...new Set(props.catalog.map((factor) => factor.category))])
const matches = computed(() => {
  const query = search.value.normalize('NFKC').toLowerCase().replace(/\s/g, '')
  return props.catalog.filter((factor) => (!category.value || factor.category === category.value)
    && (!researchOnly.value || factor.research)
    && (factor.name + factor.key + factor.formula).normalize('NFKC').toLowerCase().replace(/\s/g, '').includes(query))
})
</script>

<template>
  <section class="catalog" aria-labelledby="factor-catalog-heading" :aria-busy="loading">
    <header>
      <div>
        <h2 id="factor-catalog-heading">因子库</h2>
        <p v-if="catalog.length" class="context">
          {{ catalog.length }} 项可选 · {{ catalog.filter((factor) => factor.research).length }} 项支持历史检验 ·
          <RouterLink :to="{ path: '/', hash: '#watchlist-factors' }">自选股变化</RouterLink> ·
          <RouterLink :to="{ path: '/', hash: '#holding-risk' }">持仓风险</RouterLink> ·
          <RouterLink :to="{ path: '/sector-rotation', query: { group: 'industry' } }">行业成分确认</RouterLink>
        </p>
      </div>
      <div v-if="catalog.length" class="filters">
        <label>搜索因子<input v-model="search" type="search" placeholder="名称、指标键或公式"></label>
        <label>分类<select v-model="category">
          <option value="">全部分类</option>
          <option v-for="name in categories" :key="name" :value="name">{{ name }}</option>
        </select></label>
        <label v-if="catalog.some((factor) => !factor.research)" class="checkbox"><input v-model="researchOnly" type="checkbox">仅看可检验</label>
      </div>
    </header>
    <p v-if="loading" class="notice" role="status">正在读取因子目录…</p>
    <p v-else-if="error" class="notice error" role="alert">{{ error }} <button type="button" @click="emit('retry')">重新读取</button></p>
    <template v-else>
      <p v-if="!matches.length" class="notice" role="status">未找到匹配因子。</p>
      <div v-else class="catalog-table" tabindex="0" role="region" aria-labelledby="factor-catalog-heading">
        <table>
          <thead><tr>
            <th scope="col">因子</th><th scope="col">口径</th><th scope="col">日线窗口</th><th scope="col">使用</th>
          </tr></thead>
          <tbody>
            <tr v-for="factor in matches" :key="factor.key">
              <th scope="row">
                {{ factor.name }}
                <small>
                  {{ factor.category }}<span v-if="factor.reference_preset"> · 参考十因子</span><span v-if="factor.selection_default"> · 默认选股</span>
                </small>
              </th>
              <td>{{ factor.formula }}</td>
              <td class="window">{{ factor.lookback }} 日</td>
              <td>
                <div class="actions">
                  <RouterLink :to="{ path: '/impact-factors', query: { view: 'selection', factor: factor.key } }"
                    :aria-label="'用' + factor.name + '选股'">选股</RouterLink>
                  <RouterLink v-if="factor.research" :to="{ path: '/impact-factors', query: { view: 'research', factor: factor.key } }"
                    :aria-label="'检验' + factor.name">历史检验</RouterLink>
                  <RouterLink v-if="factor.research" :to="{ path: '/impact-factors', query: { view: 'research', study: 'regimes', factor: factor.key } }"
                    :aria-label="factor.name + '行情适用性'">行情适用性</RouterLink>
                  <button type="button" class="diagnose-link" :aria-expanded="diagnosing === factor.key"
                    :aria-label="factor.name + '个股诊断'" @click="selectDiagnosis(factor.key)">个股诊断</button>
                </div>
                <div v-if="diagnosing === factor.key" class="diagnose-stock">
                  <label>证券代码<input ref="symbolInput" v-model.trim="symbol" placeholder="如 600519" maxlength="9"></label>
                  <RouterLink v-if="aShareCode(symbol)" :to="{ path: '/stock/' + aShareCode(symbol),
                    query: { factor: factor.key }, hash: '#stock-factors' }">打开诊断</RouterLink>
                  <small v-else-if="symbol">请输入沪深京 A 股代码</small>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>

<style scoped>
.catalog { min-inline-size: 0; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface); }
header { display: flex; justify-content: space-between; align-items: end; flex-wrap: wrap; gap: 10px 16px; padding: 16px; }
h2, p { margin: 0; }
h2 { font-size: 20px; font-weight: 650; }
.context, small, .notice { color: var(--color-text-secondary); font-size: var(--text-sm); }
.context { margin-block-start: 4px; }
.filters { display: flex; flex-wrap: wrap; align-items: end; gap: 10px 14px; }
.filters label { display: grid; gap: 4px; color: var(--color-text-secondary); font-size: var(--text-sm); }
.filters .checkbox { display: flex; align-items: center; min-block-size: 34px; gap: 5px; cursor: pointer; }
input:not([type="checkbox"]), select, button { min-block-size: 34px; max-inline-size: 100%; padding: 4px 8px; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); color: var(--color-text); font: inherit; }
input[type="checkbox"] { accent-color: var(--color-primary); }
button { cursor: pointer; }
input:focus-visible, select:focus-visible, a:focus-visible, button:focus-visible, .catalog-table:focus-visible { outline: 2px solid var(--color-primary-hover); outline-offset: 2px; }
.notice { padding: 12px 16px; }
.error { color: var(--color-danger); }
.catalog-table { overflow: auto; max-block-size: min(66vh, 700px); }
table { inline-size: 100%; border-collapse: separate; border-spacing: 0; text-align: start; }
thead { position: sticky; inset-block-start: 0; z-index: 2; background: var(--color-surface-alt); }
th, td { padding: 10px 14px; border-block-end: 1px solid var(--color-border-light); text-align: start; }
tbody th { position: sticky; inset-inline-start: 0; z-index: 1; background: var(--color-surface); font-weight: 600; white-space: nowrap; }
small { display: block; margin-block-start: 2px; font-weight: 400; }
.window { font-variant-numeric: tabular-nums; white-space: nowrap; }
.actions { display: flex; flex-wrap: wrap; gap: 4px 12px; }
.actions a { color: var(--color-primary-hover); text-underline-offset: .18em; white-space: nowrap; }
.actions { align-items: center; }
.diagnose-link { border: 0; padding: 0; background: transparent; color: var(--color-primary-hover); text-decoration: underline; text-underline-offset: .18em; white-space: nowrap; }
.diagnose-stock { display: grid; gap: 4px; margin-block: 6px; font-size: var(--text-sm); }
.diagnose-stock input { display: block; inline-size: 10em; }
.diagnose-stock a, .context a { color: var(--color-primary-hover); }
tbody tr:hover > * { background-color: var(--color-surface-hover); }
</style>
