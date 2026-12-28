<script setup lang="ts">
/** 延迟分位卡片：主数值 + P50/P90/P95/P99 + 分组表 */
import { computed } from 'vue'
import type { MetricKey, MetricQuantiles } from '@/api/metrics'
import {
  cappedText,
  fmtInt,
  fmtSeconds,
  lowSampleText,
  p95Text,
  sampleCount,
  truncatedText,
} from '@/utils/metricFormat'
import StatCard from './StatCard.vue'
import DataTable, { type DataColumn } from './DataTable.vue'
import ToolIdentity from './ToolIdentity.vue'

const props = defineProps<{
  metric: MetricKey
  title: string
  description: string
  data: MetricQuantiles | null
  error?: boolean
  loading?: boolean
}>()

const quantileCells = computed(() => [
  { label: 'P50', value: props.data?.p50 },
  { label: 'P90', value: props.data?.p90 },
  { label: 'P95', value: props.data?.p95 },
  { label: 'P99', value: props.data?.p99 },
])

const groups = computed(() => props.data?.groups || [])
const groupLabel = computed(() => {
  if (props.metric === 'llm') return '模型'
  if (props.metric === 'tool') return '工具'
  return '分组'
})

function groupP95(group: { p95: number | null; note: string | null }): string {
  return group.note ? '--' : fmtSeconds(group.p95)
}

const groupColumns = computed<DataColumn[]>(() => [
  { key: 'group_key', label: groupLabel.value, width: props.metric === 'tool' ? '45%' : '40%' },
  {
    key: 'samples',
    label: '样本数',
    align: 'right',
    formatter: (row) => fmtInt(sampleCount(row.samples)),
  },
  {
    key: 'p95',
    label: 'P95（秒）',
    align: 'right',
    formatter: (row) => groupP95(row as { p95: number | null; note: string | null }),
  },
  {
    key: 'capped',
    label: '超出上限',
    align: 'right',
    formatter: (row) => (row.capped ? '已超出' : '—'),
  },
])
</script>

<template>
  <StatCard
    :title="title"
    :value="p95Text(data)"
    unit="秒"
    :description="description"
    :error="error"
    :loading="loading"
    :metric-key="metric"
  >
    <div class="quantile-grid">
      <div v-for="cell in quantileCells" :key="cell.label" class="quantile-cell">
        <span class="quantile-label">{{ cell.label }}</span>
        <span class="quantile-value">{{ fmtSeconds(cell.value) }}</span>
      </div>
    </div>

    <div class="meta-row">
      样本数 {{ fmtInt(sampleCount(data?.samples)) }}
      <span class="meta-sep">·</span>
      耗时合计 {{ fmtSeconds(data?.sum) }} 秒
      <span class="meta-sep">·</span>
      统计起点 {{ data?.since || '--' }}
    </div>

    <div v-if="data?.low_sample" class="alert alert-warn">{{ lowSampleText(data) }}</div>
    <div v-if="data?.capped" class="alert alert-warn">{{ cappedText(data) }}</div>
    <div v-if="data?.truncated" class="alert alert-warn">{{ truncatedText() }}</div>
    <div v-if="data?.note" class="note">{{ data.note }}</div>

    <DataTable
      v-if="groups.length"
      :columns="groupColumns"
      :rows="groups"
      :page-size="4"
      :max-height="metric === 'tool' ? '280px' : '176px'"
      row-key="group_key"
      empty-text="暂无分组数据"
    >
      <template v-if="metric === 'tool'" #cell-group_key="{ row }">
        <ToolIdentity :name="row.group_key" />
      </template>
    </DataTable>
    <div v-else class="group-empty">暂无分组数据</div>
  </StatCard>
</template>

<style scoped>
.quantile-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-2);
}

.quantile-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 8px;
  background: var(--color-surface-hover);
  border-radius: var(--radius-sm);
}

.quantile-label {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.quantile-value {
  color: var(--color-text);
  font-family: var(--font-mono);
  font-size: var(--text-base);
}

.meta-row {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

.meta-sep {
  margin: 0 4px;
}

.alert {
  padding: 6px 8px;
  border-left: 2px solid var(--color-warning);
  border-radius: var(--radius-sm);
  font-size: var(--text-sm);
}

.alert-warn {
  background: rgba(243, 156, 18, 0.08);
  color: var(--color-warning);
}

.note {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.group-empty {
  padding: var(--space-3) 0;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}
</style>
