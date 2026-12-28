<script setup lang="ts">
defineProps<{ size?: number }>()
</script>

<template>
  <svg :width="size || 20" :height="size || 20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
    <path d="M3 3v18h18" />
    <path d="M7 14l3-4 3 3 4-6" />
    <circle cx="7" cy="14" r="1.2" />
    <circle cx="10" cy="10" r="1.2" />
    <circle cx="13" cy="13" r="1.2" />
    <circle cx="17" cy="7" r="1.2" />
  </svg>
</template>
