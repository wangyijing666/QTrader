<script setup lang="ts">
import { computed } from 'vue'
import { getToolPresentation } from '@/utils/toolPresentation'

const props = defineProps<{ name?: string | null }>()
const presentation = computed(() => getToolPresentation(props.name ?? ''))
</script>

<template>
  <span class="tool-identity">
    <span class="tool-identity-heading">
      <strong>{{ presentation.label }}</strong>
      <code v-if="name" class="tool-identity-id">{{ name }}</code>
    </span>
    <span v-if="presentation.purpose" class="tool-identity-purpose">{{ presentation.purpose }}</span>
  </span>
</template>

<style scoped>
.tool-identity {
  display: inline-flex;
  flex-direction: column;
  min-width: 0;
  max-width: 100%;
  font-family: var(--font-sans);
  font-size: var(--text-base);
  line-height: 1.45;
  text-align: start;
  white-space: normal;
}

.tool-identity-heading {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 2px var(--space-2);
}

.tool-identity-id {
  min-width: 0;
  color: var(--color-text-muted);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
  overflow-wrap: anywhere;
}

.tool-identity-purpose {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
</style>
