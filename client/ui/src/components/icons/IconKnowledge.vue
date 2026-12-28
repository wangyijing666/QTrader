<script setup lang="ts">
// 结构照 IconMetrics.vue：仅 defineProps<{ size?: number }>，无状态、无副作用。
// 图标组件已被 vitest.config.ts 的 coverage.exclude（src/components/icons/**）豁免覆盖。
defineProps<{ size?: number }>()
</script>
<template>
  <svg
    :width="size ?? 20"
    :height="size ?? 20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"
  >
    <!-- 书页 + 书签：研报知识库（RAG 检索与引用溯源） -->
    <path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H19v15H6.5A2.5 2.5 0 0 0 4 20.5z" />
    <line x1="4" y1="20.5" x2="19" y2="20.5" />
    <line x1="8" y1="7" x2="15" y2="7" />
    <line x1="8" y1="10.5" x2="15" y2="10.5" />
    <line x1="8" y1="14" x2="12" y2="14" />
  </svg>
</template>
