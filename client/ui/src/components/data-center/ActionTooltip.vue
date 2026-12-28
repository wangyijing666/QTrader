<script setup lang="ts">
import { onBeforeUnmount, useId, useTemplateRef } from 'vue'

defineProps<{ text: string }>()

const descriptionId = `action-tooltip-${useId()}`
const tip = useTemplateRef<HTMLSpanElement>('tip')
let hoverTimer: ReturnType<typeof setTimeout> | undefined
let hovered = false
let keyboardFocused = false

function show(): void {
  clearTimeout(hoverTimer)
  if (tip.value && !tip.value.matches(':popover-open')) tip.value.showPopover()
}

function enter(event: PointerEvent): void {
  if (event.pointerType === 'touch') return
  hovered = true
  hoverTimer = setTimeout(show, 250)
}

function leave(): void {
  hovered = false
  clearTimeout(hoverTimer)
  if (!keyboardFocused) tip.value?.hidePopover()
}

function focus(event: FocusEvent): void {
  keyboardFocused = event.target instanceof HTMLElement && event.target.matches(':focus-visible')
  if (keyboardFocused) show()
}

function blur(): void {
  keyboardFocused = false
  if (!hovered) tip.value?.hidePopover()
}

onBeforeUnmount(() => clearTimeout(hoverTimer))
</script>

<template>
  <span class="action-tooltip" :style="{ '--tooltip-anchor': `--${descriptionId}` }"
        @pointerenter="enter" @pointerleave="leave" @focusin="focus" @focusout="blur">
    <slot :description-id="descriptionId" />
    <span :id="descriptionId" ref="tip" class="action-tooltip-text" role="tooltip" popover="hint">{{ text }}</span>
  </span>
</template>

<style scoped>
.action-tooltip {
  display: inline-flex;
  anchor-name: var(--tooltip-anchor);
}

:slotted(button) {
  text-decoration: underline dotted;
  text-underline-offset: .22em;
}

/* 禁用按钮仍可由外层接收鼠标悬浮。 */
:slotted(button:disabled) { pointer-events: none; }

.action-tooltip-text {
  --tooltip-width: min(17rem, calc(100vw - 2 * var(--space-2)));
  position: fixed;
  position-anchor: var(--tooltip-anchor);
  position-try-fallbacks: flip-block;
  inset: auto;
  top: anchor(bottom);
  left: clamp(var(--space-2), calc(anchor(center) - var(--tooltip-width) / 2), calc(100% - var(--tooltip-width) - var(--space-2)));
  width: var(--tooltip-width);
  margin: 0;
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  box-shadow: var(--shadow-md);
  color: var(--color-text);
  font-size: var(--text-sm);
  line-height: 1.5;
}
</style>
