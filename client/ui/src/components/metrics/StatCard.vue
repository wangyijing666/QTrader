<script setup lang="ts">
/**
 * 统一指标卡片骨架
 *
 * 字号只允许四级（见页面样式规范）：
 * L1 主数值 32px / L2 卡片标题 16px / L3 正文 13px / L4 辅助 12px。
 */
import { useId } from 'vue'
import MetricInfo from './MetricInfo.vue'

defineProps<{
  title: string
  subtitle?: string
  description?: string
  value?: string
  unit?: string
  info?: string
  error?: boolean
  loading?: boolean
  metricKey?: string
}>()

const titleId = useId()
const descriptionId = `${titleId}-description`
</script>

<template>
  <section
    class="stat-card"
    :data-metric="metricKey"
    :class="{ 'is-error': error }"
    :aria-labelledby="titleId"
    :aria-describedby="description ? descriptionId : undefined"
  >
    <header class="stat-card-head">
      <div class="stat-card-title-row">
        <span :id="titleId" class="stat-card-title">{{ title }}</span>
        <MetricInfo v-if="info" :text="info" :label="title" />
      </div>
      <span v-if="subtitle" class="stat-card-subtitle">{{ subtitle }}</span>
    </header>
    <p v-if="description" :id="descriptionId" class="stat-card-description">{{ description }}</p>

    <div v-if="error" class="stat-card-error">加载失败</div>
    <div v-else-if="loading" class="stat-card-loading">加载中…</div>
    <template v-else>
      <div v-if="value !== undefined" class="stat-card-value">
        {{ value }}<span v-if="unit" class="stat-card-unit">{{ unit }}</span>
      </div>
      <slot />
    </template>

    <slot name="footer" />
  </section>
</template>

<style scoped>
.stat-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  min-width: 0;
  padding: var(--space-4);
  background: var(--color-surface);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
}

.stat-card.is-error {
  border-color: var(--color-danger);
}

.stat-card-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  min-width: 0;
}

.stat-card-title-row {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.stat-card-title {
  font-size: var(--text-lg);
  font-weight: 600;
  line-height: 1.3;
}

.stat-card-subtitle {
  overflow: hidden;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.stat-card-description {
  margin: 0;
  color: var(--color-text-secondary);
  font-size: var(--text-base);
  line-height: 1.5;
}

.stat-card-value {
  color: var(--color-text);
  font-family: var(--font-mono);
  font-size: var(--text-3xl);
  font-weight: 600;
  line-height: 1.1;
}

.stat-card-unit {
  margin-left: 4px;
  color: var(--color-text-muted);
  font-family: var(--font-sans);
  font-size: var(--text-sm);
  font-weight: 400;
}

.stat-card-error {
  color: var(--color-danger);
  font-size: var(--text-base);
}

.stat-card-loading {
  color: var(--color-text-muted);
  font-size: var(--text-base);
}
</style>
