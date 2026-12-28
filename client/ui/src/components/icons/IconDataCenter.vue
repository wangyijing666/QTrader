<script setup lang="ts">
defineProps<{ size?: number }>()
</script>

<template>
  <svg :width="size || 20" :height="size || 20" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <ellipse cx="12" cy="5.5" rx="8" ry="3.5" />
    <path d="M4 5.5v13a8 3.5 0 0 0 16 0v-13M4 12a8 3.5 0 0 0 16 0" />
  </svg>
</template>
