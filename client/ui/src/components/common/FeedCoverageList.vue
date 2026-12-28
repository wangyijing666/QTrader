<script setup lang="ts">
import type { FeedCoverage } from '@/api/market'
import { marketReadReason, marketSourceName, marketStateName, marketTime } from '@/utils/marketSource'

defineProps<{ rows?: FeedCoverage[] }>()
</script>

<template>
  <ul v-if="rows?.length" class="feed-coverage" aria-label="来源覆盖">
    <li v-for="row in rows" :key="row.source">
      {{ marketSourceName(row.source) }} · {{ marketStateName(row.status) }}
      <span v-if="row.covered_from && row.covered_to">
        {{ marketTime(row.covered_from) }} 至 {{ marketTime(row.covered_to) }}
      </span>
      <span v-if="row.reason">{{ marketReadReason(row.reason) }}</span>
      <span>检查 {{ marketTime(row.checked_at) }}</span>
    </li>
  </ul>
</template>

<style scoped>
.feed-coverage {
  margin: 8px 0;
  padding-inline-start: 20px;
  color: var(--color-text-muted);
  font-size: var(--text-xs);
}
.feed-coverage li span { margin-inline-start: 8px; }
</style>
