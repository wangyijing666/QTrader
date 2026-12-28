<script setup lang="ts">
import { computed } from 'vue'
import type { KlineFileProgress, KlineWriteProgress } from '@/types'

const props = defineProps<{
  label: string
  message: string
  fileProgress?: KlineFileProgress | null
  writeProgress?: KlineWriteProgress | null
}>()

const count = computed(() => {
  const progress = props.writeProgress ?? props.fileProgress
  return progress && progress.total > 0 ? progress : undefined
})
const format = new Intl.NumberFormat('zh-CN')
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 })
const countText = computed(() => {
  if (!count.value) return undefined
  const { processed, total } = count.value
  return props.writeProgress
    ? `本阶段已写入 ${format.format(processed)} / ${format.format(total)} 条 · ${percent.format(processed / total)}`
    : `已处理 ${format.format(processed)} / ${format.format(total)} 个文件`
})
</script>

<template>
  <div class="kline-operation-progress">
    <p role="status">{{ message }}</p>
    <div class="progress-line">
      <progress :aria-label="label" :aria-valuetext="countText" :value="count?.processed" :max="count?.total" />
      <span v-if="countText">{{ countText }}</span>
    </div>
  </div>
</template>

<style scoped>
.kline-operation-progress {
  margin-block-start: var(--space-2);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  line-height: 1.5;
}

.progress-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1) var(--space-2);
  font-variant-numeric: tabular-nums;
}

progress {
  flex: 0 1 11rem;
  min-inline-size: 0;
  max-inline-size: 100%;
  accent-color: var(--color-primary);
}
</style>
