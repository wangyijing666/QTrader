<script lang="ts">
import { shallowReactive } from 'vue'

interface DialogEntry {
  element: HTMLElement
  returnFocus: HTMLElement | null
}

const openDialogs = shallowReactive<DialogEntry[]>([])
let previousOverflow = ''
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'

defineProps<{ show: boolean; title?: string }>()
const emit = defineEmits<{ 'update:show': [value: boolean] }>()

const boxRef = ref<HTMLElement | null>(null)
let dialog: DialogEntry | null = null
const layer = computed(() => openDialogs.findIndex(entry => entry.element === boxRef.value))
const covered = computed(() => layer.value >= 0 && layer.value < openDialogs.length - 1)

function close() {
  if (!covered.value) emit('update:show', false)
}

function onKeydown(event: KeyboardEvent) {
  if (!dialog || openDialogs[openDialogs.length - 1] !== dialog || event.defaultPrevented || event.isComposing) return
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
    return
  }
  if (event.key !== 'Tab') return

  const box = dialog.element
  const focusable = [...box.querySelectorAll<HTMLElement>(
    'a[href], button, input, select, textarea, [tabindex], [contenteditable="true"]',
  )].filter(element =>
    (element.tabIndex >= 0 || element.isContentEditable) &&
    !element.matches(':disabled, input[type="hidden"]') &&
    !element.closest('[hidden], [inert]') &&
    element.checkVisibility?.({ checkVisibilityCSS: true }) !== false,
  )
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  const current = document.activeElement
  if (!first || !last || current === box || !box.contains(current)
      || (event.shiftKey ? current === first : current === last)) {
    event.preventDefault()
    ;(event.shiftKey ? last || box : first || box).focus()
  }
}

function detach() {
  if (!dialog) return
  const removed = dialog
  const index = openDialogs.indexOf(removed)
  const wasTop = index === openDialogs.length - 1
  for (const entry of openDialogs) {
    if (entry !== removed && removed.element.contains(entry.returnFocus)) entry.returnFocus = removed.returnFocus
  }
  openDialogs.splice(index, 1)
  dialog = null
  document.removeEventListener('keydown', onKeydown)
  if (!openDialogs.length) document.body.style.overflow = previousOverflow
  if (!wasTop) return

  const top = openDialogs[openDialogs.length - 1]
  const original = removed.returnFocus
  // 元素上仍可能有 Vue 本轮尚未更新的 inert，等 DOM 更新后再交还焦点。
  queueMicrotask(() => {
    if (top !== openDialogs[openDialogs.length - 1]) return
    if (original?.isConnected && !original.closest('[inert]') && (!top || top.element.contains(original))) {
      original.focus()
    } else {
      top?.element.focus()
    }
  })
}

watch(boxRef, element => {
  if (!element) {
    detach()
    return
  }
  if (!openDialogs.length) {
    previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  }
  const current = document.activeElement
  dialog = { element, returnFocus: current instanceof HTMLElement ? current : null }
  openDialogs.push(dialog)
  document.addEventListener('keydown', onKeydown)
  element.focus()
}, { flush: 'post' })

onBeforeUnmount(detach)
</script>

<template>
  <Teleport to="body">
    <div v-if="show" class="modal-overlay" :inert="covered"
      :style="{ zIndex: `calc(var(--z-modal) + ${Math.max(0, layer)})` }" @click.self="close">
      <div
        ref="boxRef"
        class="modal-box"
        role="dialog"
        aria-modal="true"
        :aria-label="title || '对话框'"
        tabindex="-1"
      >
        <div class="modal-hd">
          <div class="hd-accent"></div>
          <span class="hd-title"><slot name="header">{{ title || '' }}</slot></span>
          <button class="hd-close" @click="close" aria-label="关闭弹窗" title="关闭">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" />
            </svg>
          </button>
        </div>
        <div class="modal-bd">
          <slot />
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.modal-overlay {
  position: fixed;
  top: 0; left: 0; right: 0; bottom: 0;
  background: rgba(0, 0, 0, 0.6);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 12px;
  z-index: var(--z-modal);
  backdrop-filter: blur(4px);
}
.modal-box {
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-xl);
  min-width: min(380px, 100%);
  max-width: min(640px, 100%);
  max-height: min(80dvh, 100%);
  overflow-y: auto;
  box-shadow: var(--shadow-lg);
}
.modal-hd {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-4) var(--space-5);
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--color-text);
  border-bottom: 1px solid var(--color-border);
}
.hd-accent {
  width: 3px;
  height: 14px;
  background: var(--color-primary);
  border-radius: var(--radius-sm);
  flex-shrink: 0;
}
.hd-title {
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}
.hd-close {
  width: 28px;
  height: 28px;
  border: none;
  background: transparent;
  color: var(--color-text-muted);
  border-radius: var(--radius-sm);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: var(--transition-fast);
}
.hd-close:hover {
  background: var(--color-surface-hover);
  color: var(--color-text);
}
.hd-close svg {
  width: 16px;
  height: 16px;
}
.modal-bd {
  padding: var(--space-5);
}
</style>
