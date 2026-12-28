<script setup lang="ts">
import { computed } from 'vue'
import PerformanceCurve from './PerformanceCurve.vue'
import type { PerformanceCompare } from '@/api/performance'

const props = defineProps<{
  compare: PerformanceCompare | null
  loading: boolean
  snapshotLoading: boolean
  canSnapshot: boolean
  notice?: string
}>()

const emit = defineEmits<{
  (e: 'snapshot'): void
}>()

const realPoints = computed(() => props.compare?.real?.nav || [])
const backtestPoints = computed(() => props.compare?.backtest?.nav || [])
const hasAnyPoint = computed(() => realPoints.value.length > 0 || backtestPoints.value.length > 0)
const aligned = computed(() => Number(props.compare?.aligned_days || 0))
</script>

<template>
  <section class="perf-panel" aria-label="实盘与回测净值对比">
    <header class="perf-head">
      <div>
        <h3>实盘 vs 回测净值</h3>
        <p>只对齐实盘与回测都有快照的日期；口径不同，差异仅作参考。</p>
      </div>
      <button type="button" class="snapshot-btn" :disabled="!canSnapshot || snapshotLoading" @click="emit('snapshot')">
        {{ snapshotLoading ? '记录中...' : '记录今日快照' }}
      </button>
    </header>

    <div v-if="loading" class="perf-state">正在读取净值快照...</div>
    <template v-else>
      <div v-if="hasAnyPoint" class="perf-grid">
        <PerformanceCurve label="实盘账户" :points="realPoints" color="#1a73e8" />
        <PerformanceCurve label="策略回测" :points="backtestPoints" color="#f59e0b" />
      </div>
      <div v-else class="perf-state">还没有净值快照。完成回测后可点“记录今日快照”。</div>

      <div v-if="notice" class="perf-notice">{{ notice }}</div>
      <div v-if="compare?.error" class="perf-note">{{ compare.error }}</div>
      <div v-else-if="aligned >= 2" class="perf-stats">
        <span>共同日期 {{ aligned }} 天</span>
        <span>实盘 {{ compare?.real.aligned_return_pct?.toFixed(2) ?? '--' }}%</span>
        <span>回测 {{ compare?.backtest.aligned_return_pct?.toFixed(2) ?? '--' }}%</span>
        <strong>差异 {{ compare?.divergence_pct?.toFixed(2) ?? '--' }} 个百分点</strong>
      </div>
      <div v-else-if="hasAnyPoint" class="perf-note">至少需要 2 个共同日期才能计算区间收益差异。</div>
    </template>
  </section>
</template>

<style scoped>
.perf-panel { margin-top: 14px; padding: 14px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface-alt); }
.perf-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.perf-head h3 { margin: 0 0 4px; font-size: var(--text-md); }
.perf-head p { margin: 0; color: var(--color-text-muted); font-size: var(--text-xs); line-height: 1.6; }
.snapshot-btn { flex-shrink: 0; padding: 6px 12px; border: 1px solid var(--color-primary); border-radius: var(--radius-md); background: var(--color-surface); color: var(--color-primary); cursor: pointer; }
.snapshot-btn:disabled { opacity: .5; cursor: not-allowed; }
.perf-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.perf-state, .perf-note { padding: 14px; color: var(--color-text-muted); font-size: var(--text-sm); }
.perf-notice { margin-top: 10px; color: var(--color-info); font-size: var(--text-sm); }
.perf-stats { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px; font-size: var(--text-sm); }
.perf-stats strong { color: var(--color-primary); }
@media (max-width: 720px) { .perf-grid { grid-template-columns: 1fr; } .perf-head { flex-direction: column; } }
</style>
