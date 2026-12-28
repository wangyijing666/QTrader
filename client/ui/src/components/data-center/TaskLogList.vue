<script setup lang="ts">
import { logLineKind } from './taskFormat'
import type { TaskLogItem } from '@/types'

defineProps<{ lines: TaskLogItem[] }>()
</script>

<template>
  <ol v-if="lines.length" class="task-log-list" aria-label="任务执行日志" tabindex="0">
    <li v-for="(line, index) in [...lines].reverse()" :key="index" :class="logLineKind(line.msg)">
      <span>{{ line.ts }}</span>{{ line.msg }}
    </li>
  </ol>
  <p v-else class="log-empty">暂无执行日志。服务重启前的结果可在记录中查看。</p>
</template>

<style scoped>
.task-log-list {
  min-height: 0;
  overflow: auto;
  list-style: none;
  padding-inline-end: var(--space-2);
  font-size: var(--text-sm);
}
.task-log-list li { padding-block: var(--space-2); overflow-wrap: anywhere; }
.task-log-list li + li { border-top: 1px solid var(--color-border-light); }
.task-log-list span { margin-inline-end: var(--space-2); color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.task-log-list .error { color: var(--color-danger); }
.task-log-list .warn { color: var(--color-warning); }
.log-empty { margin-block: var(--space-3); color: var(--color-text-secondary); }
</style>
