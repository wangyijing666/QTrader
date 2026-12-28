<script setup lang="ts">
/**
 * 任务状态徽标（spec 17 布局整改）
 *
 * 状态语义集中在 taskFormat.statusMeta，本组件只负责呈现：
 * 运行态（运行中/停止中）带呼吸点，结果态（成功/部分失败/失败/已中断/空闲）用色区分。
 * 颜色走亮色主题对比度（>=4.5:1），不再用 #aaa 这类低对比灰。
 */
import type { StatusMeta } from './taskFormat'

defineProps<{ meta: StatusMeta }>()
</script>

<template>
  <span class="tbadge" :class="meta.cls" :title="meta.hint">
    <span v-if="meta.cls === 'st-running'" class="pulse" aria-hidden="true"></span>
    {{ meta.label }}
  </span>
</template>

<style scoped>
.tbadge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.6;
  white-space: nowrap;
  flex-shrink: 0;
}
.st-idle { background: rgba(128, 128, 128, 0.14); color: var(--color-text-secondary); }
.st-running { background: var(--color-primary-bg); color: var(--color-primary); }
.st-cancelled,
.st-warn { background: rgba(243, 156, 18, 0.16); color: #b26a00; }
.st-ok { background: rgba(39, 174, 96, 0.14); color: #1e7a45; }
.st-error { background: rgba(231, 76, 60, 0.14); color: #c0392b; }

.pulse {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
  animation: tb-pulse 1.4s ease-in-out infinite;
}
@keyframes tb-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.25; }
}
@media (prefers-reduced-motion: reduce) {
  .pulse { animation: none; }
}
</style>
