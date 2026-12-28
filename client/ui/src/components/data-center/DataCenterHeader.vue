<script setup lang="ts">
defineProps<{ title: string; description: string }>()
</script>

<template>
  <header class="dataset-heading">
    <div class="dataset-intro">
      <h1>{{ title }}</h1>
      <p>{{ description }}</p>
      <slot name="feedback" />
    </div>
    <div class="dataset-actions">
      <slot />
    </div>
  </header>
</template>

<style scoped>
.dataset-heading {
  display: flex;
  flex: none;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  margin-block: var(--space-2) var(--space-5);
}
.dataset-intro { min-width: 0; }
h1 { font-size: var(--text-2xl); line-height: 1.4; }
p { margin-top: var(--space-1); color: var(--color-text-secondary); }
.dataset-actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-2); }
.dataset-actions :deep(.dataset-action) {
  min-height: 34px;
  padding-inline: var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font: inherit;
  cursor: pointer;
}
.dataset-actions :deep(.dataset-action:hover:not(:disabled)) { background: var(--color-surface-hover); }
.dataset-actions :deep(.dataset-action:disabled) { opacity: .55; cursor: default; }
.dataset-actions :deep(.dataset-primary) {
  border-color: var(--color-primary-hover);
  background: var(--color-primary-hover);
  color: white;
}
.dataset-actions :deep(.dataset-primary:hover:not(:disabled)) { background: var(--color-primary-active); }
:slotted(.dataset-feedback) { margin-top: var(--space-1); font-size: var(--text-sm); }
:slotted(.dataset-feedback.error) { color: var(--color-danger); }
@container (max-width: 510px) {
  .dataset-heading { margin-bottom: var(--space-3); }
  h1 { font-size: var(--text-xl); }
}
@media (max-height: 620px) {
  .dataset-heading { gap: var(--space-2); margin-block: 0 var(--space-2); }
  h1 { font-size: var(--text-xl); }
}
</style>
