<script setup lang="ts">
// 结构照 IconLogs.vue：仅 defineProps<{ size?: number }>，无状态、无副作用。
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
    <!-- 柱状图 + 分位曲线：指标看板（延迟分位 / Token 成本） -->
    <line x1="4" y1="20" x2="20" y2="20" />
    <line x1="7" y1="20" x2="7" y2="13" />
    <line x1="12" y1="20" x2="12" y2="8" />
    <line x1="17" y1="20" x2="17" y2="16" />
    <polyline points="5 9 10 5 15 7 20 3" />
  </svg>
</template>
