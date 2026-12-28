<script setup lang="ts">
/**
 * 卡片容器 — 暗色主题
 * - card-hd: 顶部标题区（可选），左侧 3px 蓝色装饰条
 * - card-bd: 主体区（默认插槽）
 */
defineProps<{ title?: string }>()
</script>

<template>
  <div class="card">
    <div v-if="title || $slots.header || $slots.extra" class="card-hd">
      <div class="hd-accent"></div>
      <slot name="header">{{ title }}</slot>
      <div v-if="$slots.extra" class="hd-extra">
        <slot name="extra" />
      </div>
    </div>
    <div class="card-bd">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.card {
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  margin-bottom: 8px; /* 减小卡片间距 */
  transition: box-shadow var(--transition-base);
}
.card:hover {
  box-shadow: var(--shadow-lg);
}
.card-hd {
  padding: var(--space-4) var(--space-5) 0 var(--space-5);
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--color-text);
  display: flex;
  align-items: center;
  gap: var(--space-2);
  position: relative;
}
.hd-accent {
  width: 3px;
  height: 14px;
  background: var(--color-primary);
  border-radius: var(--radius-sm);
  flex-shrink: 0;
}
.hd-extra {
  margin-left: auto;
  flex-shrink: 0;
}
.card-bd {
  padding: var(--space-4) var(--space-5) var(--space-5) var(--space-5);
}
</style>
