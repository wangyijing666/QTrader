<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { getCollectionStatus, getTaskInventory } from '@/api/tasks'
import { collectionScopeLabel, fmtFullTime, statusMeta } from '@/components/data-center/taskFormat'
import { dataDate, datasets, pendingCollectionDate, rowCount } from '@/components/data-center/catalog'
import KlineCoveragePanel from '@/components/data-center/KlineCoveragePanel.vue'
import MinuteQualityPanel from '@/components/data-center/MinuteQualityPanel.vue'
import DatasetDetailPanel from '@/components/data-center/DatasetDetailPanel.vue'
import DataCenterHeader from '@/components/data-center/DataCenterHeader.vue'
import CollectionProgressPanel from '@/components/data-center/CollectionProgressPanel.vue'
import ReportCalendarPanel from '@/components/data-center/ReportCalendarPanel.vue'
import SectorRotationCalendarPanel from '@/components/data-center/SectorRotationCalendarPanel.vue'
import TaskStatusBadge from '@/components/data-center/TaskStatusBadge.vue'
import type { CollectionStatus, DataInventory } from '@/types'

const route = useRoute()
const categoryNav = ref<HTMLElement>()
const reportTabs = [{ key: 'brief', label: '盘前晨报' }, { key: 'review', label: '盘后复盘' }] as const
// 已有链接继续直达日 K；总览和其他数据可分享独立地址。
const active = computed(() => {
  const selected = route.query.dataset
  if (selected === 'overview' || selected === 'minute_quality' || selected === 'brief' || selected === 'review' || selected === 'sector_rotation') return selected
  return datasets.find(item => item.key === selected)?.key ?? 'tdx_import'
})
const reportKind = computed(() => active.value === 'brief' || active.value === 'review' ? active.value : null)
const dataset = computed(() => datasets.find(item => item.key === active.value))
const inventory = ref<DataInventory | null>(null)
const loading = ref(false)
const failed = ref(false)
const revision = ref(0)
let request = 0
const statuses = ref<CollectionStatus[]>([])
const statusFailed = ref(false)
let statusRequest = 0
let statusPoll: ReturnType<typeof setTimeout> | undefined

const rows = computed(() => new Map((inventory.value?.tasks ?? []).map(row => [row.task_key, row])))
const overviewRows = computed(() => {
  const states = new Map(statuses.value.map(status => [status.key, status]))
  return datasets.map(item => {
    const row = rows.value.get(item.key)
    const state = statusFailed.value ? undefined : states.get(item.key)
    const last = state?.last_attempt
    const scope = state?.running ? state.scope : last?.result?.scope
    return {
      item, row,
      status: state ? statusMeta(state, last) : null,
      progress: state?.running ? state.collection_progress : null,
      scope: state?.running || scope ? collectionScopeLabel(item.key, scope, state?.scope_options) : '',
      pending: pendingCollectionDate(row),
    }
  })
})

async function refresh(includeHistory = true): Promise<void> {
  const current = ++request
  loading.value = true
  failed.value = false
  if (includeHistory) revision.value += 1
  try {
    const response = await getTaskInventory()
    if (current !== request) return
    if (response.code !== 200 || !response.data) throw new Error('未返回数据库存')
    inventory.value = response.data
  } catch {
    if (current === request) {
      inventory.value = null
      failed.value = true
    }
  } finally {
    if (current === request) loading.value = false
  }
}

async function refreshStatuses(): Promise<void> {
  clearTimeout(statusPoll)
  const current = ++statusRequest
  try {
    const response = await getCollectionStatus()
    if (current !== statusRequest) return
    if (response.code !== 200 || !response.data) throw new Error('未返回采集状态')
    const previous = new Map(statuses.value.map(status => [status.key, status]))
    statuses.value = response.data.tasks
    if (statuses.value.some(status => {
      const old = previous.get(status.key)
      return old && ((old.running && !status.running) || old.last_attempt?.id !== status.last_attempt?.id)
    })) void refresh(false)
    statusFailed.value = false
  } catch {
    if (current === statusRequest) statusFailed.value = true
  } finally {
    if (current === statusRequest) {
      statusPoll = setTimeout(() => void refreshStatuses(), statuses.value.some(status => status.running) ? 2500 : 15000)
    }
  }
}

function refreshOverview(): void {
  void refresh(false)
  void refreshStatuses()
}

watch(active, next => {
  ++request
  ++statusRequest
  clearTimeout(statusPoll)
  statuses.value = []
  statusFailed.value = false
  loading.value = false
  if (next === 'overview') refreshOverview()
  else if (dataset.value && next !== 'tdx_import') void refresh()
}, { immediate: true })
watch([active, categoryNav], () => {
  const nav = categoryNav.value
  if (nav && nav.scrollWidth > nav.clientWidth) {
    nav.querySelector('[aria-current="page"]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }
}, { flush: 'post' })
onBeforeUnmount(() => {
  ++request
  ++statusRequest
  clearTimeout(statusPoll)
})
</script>

<template>
  <section class="data-center-hub" aria-label="数据中心">
    <nav ref="categoryNav" class="dataset-nav" aria-label="数据分类">
      <RouterLink :to="{ query: { dataset: 'overview' } }" :aria-current="active === 'overview' ? 'page' : undefined">
        总览
      </RouterLink>
      <RouterLink v-for="item in datasets" :key="item.key"
                  :to="{ query: item.key === 'tdx_import' ? {} : { dataset: item.key } }"
                  :aria-current="active === item.key ? 'page' : undefined">
        {{ item.label }}
      </RouterLink>
      <RouterLink :to="{ query: { dataset: 'minute_quality' } }"
                  :aria-current="active === 'minute_quality' ? 'page' : undefined">分时质量</RouterLink>
      <RouterLink v-for="item in reportTabs" :key="item.key" :to="{ query: { dataset: item.key } }"
                  :aria-current="active === item.key ? 'page' : undefined">{{ item.label }}</RouterLink>
      <RouterLink :to="{ query: { dataset: 'sector_rotation' } }"
                  :aria-current="active === 'sector_rotation' ? 'page' : undefined">板块轮动</RouterLink>
    </nav>

    <KlineCoveragePanel v-if="active === 'tdx_import'" />
    <MinuteQualityPanel v-else-if="active === 'minute_quality'" />
    <ReportCalendarPanel v-else-if="reportKind" :key="reportKind" :kind="reportKind" />
    <SectorRotationCalendarPanel v-else-if="active === 'sector_rotation'" />
    <template v-else>
      <DataCenterHeader v-if="active === 'overview'" title="数据总览" description="点击数据名称查看采集范围和执行记录。">
        <template #feedback>
          <p v-if="failed" class="dataset-feedback error" role="alert">无法读取数据库存。可点击刷新重试。</p>
          <p v-else-if="loading" class="dataset-feedback" role="status">正在读取数据库存…</p>
          <p v-if="statusFailed" class="dataset-feedback error" role="alert">无法读取采集状态。可点击刷新重试。</p>
        </template>
        <RouterLink class="dataset-action" :to="{ query: { dataset: 'review' } }">盘后复盘月历</RouterLink>
        <button type="button" class="dataset-action hub-refresh" :disabled="loading" @click="refreshOverview">刷新</button>
      </DataCenterHeader>

      <section v-if="active === 'overview'" class="inventory-board" aria-label="采集数据总览" :aria-busy="loading" tabindex="0">
        <table class="inventory-table" v-if="inventory || statuses.length">
          <thead class="inventory-head">
            <tr><th scope="col">数据</th><th scope="col">数据日期</th><th scope="col">库存条数</th>
              <th scope="col">采集状态</th><th scope="col">最近整轮成功</th></tr>
          </thead>
          <tbody>
            <tr v-for="{ item, row, status, scope, pending, progress } in overviewRows" :key="item.key" class="inventory-row">
              <th scope="row">
                <RouterLink :to="{ query: item.key === 'tdx_import' ? {} : { dataset: item.key } }">
                  {{ item.label }}
                </RouterLink>
              </th>
              <td class="inventory-date"><small>{{ item.dateLabel }}</small>{{ dataDate(row) }}</td>
              <td class="inventory-count"><small class="mobile-label">库存条数</small>{{ rowCount(row) }}</td>
              <td class="inventory-state">
                <TaskStatusBadge v-if="status" :meta="status" />
                <span v-else class="inventory-muted">{{ statusFailed ? '读取失败' : '—' }}</span>
                <small v-if="scope">{{ scope }}</small>
                <CollectionProgressPanel v-if="progress" compact :label="`${item.label}采集进度`" :progress="progress" />
                <small v-if="pending" class="inventory-pending">待补 {{ pending }}</small>
              </td>
              <td class="inventory-time"><small class="mobile-label">最近整轮成功</small>{{ fmtFullTime(row?.last_success_at) }}</td>
            </tr>
          </tbody>
        </table>
      </section>
      <DatasetDetailPanel v-else-if="dataset" :key="dataset.key" :dataset="dataset"
                          :row="rows.get(dataset.key)" :inventory-loading="loading" :inventory-failed="failed"
                          :revision="revision" @refresh="refresh()" @collection-finished="refresh(false)" />
      <p v-if="inventory" class="inventory-as-of">北京时间 · 查询于 {{ fmtFullTime(inventory.checked_at) }} · ≈ 为估算库存</p>
    </template>
  </section>
</template>

<style scoped>
.data-center-hub {
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  max-width: 1320px;
  margin-inline: auto;
}
.dataset-nav {
  display: flex;
  flex: none;
  overflow-x: auto;
  gap: var(--space-2);
  padding-bottom: var(--space-2);
  margin-bottom: var(--space-4);
  border-bottom: 1px solid var(--color-border);
}
.dataset-nav a {
  flex: none;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  color: var(--color-text-secondary);
  font-weight: 550;
  text-decoration: none;
  white-space: nowrap;
}
.dataset-nav a:focus-visible { outline: 2px solid var(--color-primary-hover); outline-offset: -2px; }
.dataset-nav a:hover { background: var(--color-surface-hover); }
.dataset-nav a[aria-current='page'] {
  background: var(--color-primary-bg);
  color: var(--color-primary-hover);
  text-decoration: underline;
  text-underline-offset: 4px;
}
.inventory-board:not(:empty) {
  min-height: 0;
  overflow: auto;
  overscroll-behavior: contain;
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
}
.inventory-table { width: 100%; border-spacing: 0; }
.inventory-table th, .inventory-table td {
  padding: var(--space-3) var(--space-4);
  text-align: start;
}
.inventory-head {
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--color-surface-alt);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.inventory-head th { font-weight: 550; }
.inventory-row { position: relative; }
.inventory-row > * {
  height: 55px;
  padding-block: var(--space-2);
  border-block-start: 1px solid var(--color-border-light);
}
.inventory-row:hover, .inventory-row:focus-within { background: var(--color-surface-hover); }
.inventory-row a { color: var(--color-primary-hover); font-weight: 650; text-underline-offset: 3px; }
.inventory-row a::after { position: absolute; inset: 0; content: ''; }
.inventory-row a:focus-visible::after { outline: 2px solid var(--color-primary-hover); outline-offset: -2px; }
.inventory-row small { display: block; color: var(--color-text-secondary); font-size: var(--text-xs); }
.inventory-row .mobile-label { display: none; }
.inventory-date, .inventory-count, .inventory-time { font-variant-numeric: tabular-nums; }
.inventory-state small { margin-top: var(--space-1); }
.inventory-state .inventory-pending { color: var(--color-warning); }
.inventory-muted { color: var(--color-text-secondary); }
.inventory-as-of { flex: none; margin-top: var(--space-3); color: var(--color-text-secondary); font-size: var(--text-xs); text-align: right; }
@container (max-width: 640px) {
  .inventory-head { display: none; }
  .inventory-table, .inventory-table tbody { display: block; }
  .inventory-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: var(--space-2);
    padding: var(--space-3) var(--space-4);
  }
  .inventory-row + .inventory-row { border-block-start: 1px solid var(--color-border-light); }
  .inventory-row > * { height: auto; padding: 0; border: 0; }
  .inventory-state { grid-area: 1 / 2; justify-self: end; }
  .inventory-time { grid-column: 1 / -1; color: var(--color-text-secondary); font-size: var(--text-sm); }
  .inventory-row .mobile-label { display: block; }
  .inventory-row .inventory-time .mobile-label { display: inline; margin-inline-end: var(--space-2); }
}
@container (max-width: 400px) {
  .dataset-nav { gap: var(--space-1); margin-bottom: var(--space-2); }
  .dataset-nav a { padding: var(--space-1) var(--space-2); }
  .inventory-row { padding-inline: var(--space-3); }
}
@media (max-height: 620px) {
  .dataset-nav { margin-bottom: var(--space-2); }
  .dataset-nav a { padding-block: var(--space-1); }
}
</style>
