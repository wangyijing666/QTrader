<script setup lang="ts">
/**
 * 历史行情徽标（Spec 111）。兼容紧凑日期和 ISO 日期，按口径显示截止日或快照保存日。
 */
import { computed } from 'vue'
import type { HistoricalDataMeta } from '@/types'

const props = withDefaults(defineProps<{
  stale?: boolean
  asOf?: string
  dateBasis?: HistoricalDataMeta['date_basis']
  label?: string
}>(), {
  stale: false,
  asOf: '',
})

/** 统一成 `YYYY-MM-DD`；已是其它格式则原样透出 */
const normalizedAsOf = computed<string>(() => {
  const d = (props.asOf || '').trim()
  if (/^\d{8}$/.test(d)) return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  return d
})

const snapshotSaved = computed(() => props.dateBasis === 'snapshot_saved')
const dateLabel = computed(() => {
  if (!normalizedAsOf.value) return ''
  return `（${snapshotSaved.value ? '保存于' : '截至'} ${normalizedAsOf.value}）`
})
const title = computed(() => `该数据为历史记录，非实时行情${dateLabel.value}`)
</script>

<template>
  <span v-if="stale" class="stale-badge" role="note" :title="title" :aria-label="title">
    {{ label ?? (snapshotSaved ? '历史快照' : '历史数据') }}{{ dateLabel }}
  </span>
</template>

<style scoped>
.stale-badge {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px 8px;
  border-radius: 4px;
  background: linear-gradient(135deg, #f39c12 0%, #e67e22 100%);
  color: #fff;
  font-size: 11px;
  font-weight: 500;
  line-height: 1.4;
  white-space: nowrap;
  flex-shrink: 0;
}
</style>
