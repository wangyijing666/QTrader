<script setup lang="ts">
import { computed } from 'vue'
import type { CollectionProgress } from '@/types'
import { fmtInt } from './taskFormat'

const props = defineProps<{ label: string; progress?: CollectionProgress | null; compact?: boolean }>()
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 })
const count = computed(() => {
  const progress = props.progress
  if (!progress?.total) return undefined
  const { done, total, unit } = progress
  return {
    done, total,
    label: `已核对 ${fmtInt(done)} / ${fmtInt(total)} ${unit}`,
    pending: `${fmtInt(total - done)} ${unit}`,
    percent: percent.format(Math.floor(done / total * 10_000) / 10_000),
  }
})
</script>

<template>
  <div class="collection-progress" :class="{ compact }">
    <div v-if="!compact" class="progress-step">
      <h2>采集进度</h2>
      <p class="progress-phase" role="status">{{ progress?.phase ?? '正在读取采集范围' }}</p>
      <p v-if="progress?.current" class="progress-current">{{ progress.current }}</p>
    </div>
    <div class="progress-value">
      <div v-if="count" class="progress-summary">
        <span>{{ count.label }}</span><strong>{{ count.percent }}</strong>
      </div>
      <p v-else-if="progress?.total === 0" class="progress-phase">本轮无待核对项</p>
      <progress v-if="progress?.total !== 0"
                :aria-label="label" :aria-valuetext="count ? `${count.label}，${count.percent}` : undefined"
                :value="count?.done" :max="count?.total" />
    </div>
    <dl v-if="!compact && progress" class="progress-metrics">
      <div v-if="progress.batch"><dt>补采批次</dt><dd>{{ progress.batch }}</dd></div>
      <div v-if="count"><dt>待核对</dt><dd>{{ count.pending }}</dd></div>
      <div v-for="(metric, name) in progress.metrics" :key="name">
        <dt>{{ name }}</dt><dd>{{ fmtInt(metric[0]) }} {{ metric[1] }}</dd>
      </div>
    </dl>
  </div>
</template>

<style scoped>
.collection-progress:not(.compact) {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  align-items: center;
  gap: var(--space-2) var(--space-5);
  flex: none;
  margin-block-end: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface);
}
.progress-step h2 { font-size: var(--text-base); margin-block-end: var(--space-1); }
.progress-phase, .progress-metrics dt { color: var(--color-text-secondary); }
.progress-phase, .progress-current, .progress-metrics { font-size: var(--text-sm); }
.progress-current { margin-block-start: var(--space-1); overflow-wrap: anywhere; }
.progress-summary, .progress-metrics, .progress-metrics div {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-2);
  align-items: baseline;
}
.progress-summary { justify-content: space-between; }
.progress-summary, .progress-metrics dd { font-variant-numeric: tabular-nums; }
.progress-summary strong { color: var(--color-primary-hover); }
.progress-metrics {
  grid-column: 1 / -1;
  column-gap: var(--space-4);
  margin: 0;
}
.progress-metrics dd { margin: 0; font-weight: 600; }
progress { display: block; inline-size: 100%; accent-color: var(--color-primary); }
.compact { font-size: var(--text-xs); margin-block-start: var(--space-1); }
.compact progress { block-size: 0.55rem; }
@container (max-width: 620px) {
  .collection-progress:not(.compact) { grid-template-columns: minmax(0, 1fr); }
}
</style>
