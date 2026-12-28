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
    <!-- 大脑 + 记忆节点：Agent 记忆知识库 -->
    <path d="M9 4.5a3 3 0 0 0-3 3 3 3 0 0 0-1.5 5.6A3 3 0 0 0 7.5 18a3 3 0 0 0 4.5-1" />
    <path d="M15 4.5a3 3 0 0 1 3 3 3 3 0 0 1 1.5 5.6A3 3 0 0 1 16.5 18a3 3 0 0 1-4.5-1" />
    <line x1="12" y1="4" x2="12" y2="20" />
    <circle cx="9" cy="9" r="1" />
    <circle cx="15" cy="13" r="1" />
  </svg>
</template>
