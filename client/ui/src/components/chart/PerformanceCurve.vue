<script setup lang="ts">
import { computed } from 'vue'
import type { PerformancePoint } from '@/api/performance'

const props = withDefaults(defineProps<{
  label: string
  points: PerformancePoint[]
  color?: string
}>(), { color: '#1a73e8' })

const W = 320
const H = 92
const PAD = 8
const valid = computed(() => props.points.filter(p => Number.isFinite(Number(p.nav_index))))
const coordinates = computed(() => {
  const points = valid.value
  if (points.length < 2) return ''
  const ys = points.map(p => Number(p.nav_index))
  const min = Math.min(...ys)
  const max = Math.max(...ys)
  const span = max - min || 1
  return points.map((p, i) => {
    const x = PAD + (W - PAD * 2) * i / (points.length - 1)
    const y = H - PAD - (Number(p.nav_index) - min) / span * (H - PAD * 2)
    return `${x.toFixed(1)},${y.toFixed(1)}`
  }).join(' ')
})
const returnPct = computed(() => {
  const points = valid.value
  if (points.length < 2 || Number(points[0].nav_index) <= 0) return null
  return (Number(points[points.length - 1].nav_index) / Number(points[0].nav_index) - 1) * 100
})
</script>

<template>
  <div class="perf-curve">
    <div class="perf-curve-head">
      <span>{{ label }}</span>
      <b v-if="returnPct !== null" :class="returnPct >= 0 ? 'up' : 'down'">
        {{ returnPct >= 0 ? '+' : '' }}{{ returnPct.toFixed(2) }}%
      </b>
      <span v-else class="muted">--</span>
    </div>
    <svg v-if="coordinates" :viewBox="`0 0 ${W} ${H}`" role="img" :aria-label="`${label}净值曲线`">
      <polyline :points="coordinates" fill="none" :stroke="color" stroke-width="2.5" vector-effect="non-scaling-stroke" />
    </svg>
    <div v-else class="perf-empty">净值点不足 2 个</div>
  </div>
</template>

<style scoped>
.perf-curve { min-width: 0; padding: 10px 12px; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); }
.perf-curve-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 6px; font-size: var(--text-sm); }
.perf-curve-head b { font-family: var(--font-mono); }
.perf-curve-head .up { color: var(--color-up); }
.perf-curve-head .down { color: var(--color-down); }
.perf-curve-head .muted { color: var(--color-text-muted); }
.perf-curve svg { display: block; width: 100%; height: 92px; }
.perf-empty { display: grid; min-height: 92px; place-items: center; color: var(--color-text-muted); font-size: var(--text-xs); }
</style>
