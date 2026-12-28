<script setup lang="ts">
defineProps<{ text?: string }>()
</script>

<template>
  <div class="spinner">
    <div class="spinner-ring"></div>
    <span v-if="text" class="spinner-text">{{ text }}</span>
  </div>
</template>

<style scoped>
.spinner {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 20px;
  gap: 12px;
}
.spinner-ring {
  width: 28px;
  height: 28px;
  border: 2px solid var(--color-border);
  border-top-color: var(--color-primary);
  border-radius: 50%;
  animation: spin 0.7s linear infinite;
}
@keyframes spin {
  to { transform: rotate(360deg); }
}
.spinner-text {
  font-size: var(--text-sm);
  color: var(--color-text-muted);
}
</style>
