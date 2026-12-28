<script setup lang="ts">
/**
 * 指标说明图标 + tooltip
 *
 * - hover 与键盘 focus 都能触发；
 * - 用 `role="tooltip"` 与 `aria-describedby`，不做纯视觉悬停。
 */
import { computed, onBeforeUnmount, ref } from 'vue'

const props = defineProps<{
  text: string
  label?: string
}>()

const tipId = `metric-tip-${Math.random().toString(36).slice(2, 9)}`
const ariaLabel = computed(() => `${props.label || '指标'}说明`)
const tip = ref<HTMLElement>()
const open = ref(false)

function show(event: Event): void {
  if (!tip.value) return
  const button = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const element = tip.value
  element.hidden = false
  const maxLeft = window.innerWidth - element.offsetWidth - 8
  const left = button.left + (button.width - element.offsetWidth) / 2
  const top = button.top - element.offsetHeight - 8
  element.style.left = Math.max(8, Math.min(left, maxLeft)) + 'px'
  element.style.top = Math.max(8, top >= 8 ? top :
    Math.min(button.bottom + 8, window.innerHeight - element.offsetHeight - 8)) + 'px'
  open.value = true
  window.addEventListener('resize', hide)
  window.addEventListener('scroll', hide, true)
}

function hide(): void {
  open.value = false
  window.removeEventListener('resize', hide)
  window.removeEventListener('scroll', hide, true)
}

onBeforeUnmount(hide)
</script>

<template>
  <span class="metric-info">
    <button
      type="button"
      class="metric-info-btn"
      :aria-label="ariaLabel"
      :aria-describedby="tipId"
      @mouseenter="show" @mouseleave="hide" @focus="show" @blur="hide"
      @keydown.esc.stop="hide"
    >
      <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
        <circle cx="8" cy="8" r="6.5" fill="none" stroke="currentColor" stroke-width="1.4" />
        <line x1="8" y1="7" x2="8" y2="11" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />
        <circle cx="8" cy="4.8" r="0.9" fill="currentColor" />
      </svg>
    </button>
    <span :id="tipId" ref="tip" :hidden="!open" role="tooltip" class="metric-info-tip">{{ text }}</span>
  </span>
</template>

<style scoped>
.metric-info {
  position: relative;
  display: inline-flex;
  align-items: center;
  vertical-align: middle;
}

.metric-info-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  background: none;
  color: var(--color-text-muted);
  cursor: help;
  line-height: 0;
}

.metric-info-btn:hover,
.metric-info-btn:focus-visible {
  color: var(--color-primary);
  outline: none;
}

.metric-info-tip {
  position: fixed;
  box-sizing: border-box;
  overflow-wrap: anywhere;
  z-index: 80;
  width: max-content;
  max-width: min(280px, calc(100vw - 16px));
  padding: 8px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  box-shadow: var(--shadow-md, 0 4px 12px rgba(0, 0, 0, 0.15));
  color: var(--color-text);
  font-size: var(--text-sm);
  font-weight: 400;
  line-height: 1.5;
  text-align: left;
  white-space: normal;
  pointer-events: none;
}
</style>
