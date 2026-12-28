<script setup lang="ts">
defineOptions({ name: 'TrainingPage' })
/**
 * AI 训练营 — 主页面
 * 两大模式：日K回放（逐日判断买卖）、分时回放（盘中播放买卖）+ 历史成绩。
 */
import { ref } from 'vue'
import DailyReplay from '@/components/training/DailyReplay.vue'
import IntradayReplay from '@/components/training/IntradayReplay.vue'
import HistoryList from '@/components/training/HistoryList.vue'

type TabKey = 'daily' | 'intraday' | 'history'

const active = ref<TabKey>('daily')

const tabs: Array<{ key: TabKey; label: string }> = [
  { key: 'daily', label: '日K回放' },
  { key: 'intraday', label: '分时回放' },
  { key: 'history', label: '成绩记录' },
]
</script>

<template>
  <div class="training-page">
    <div class="tabs">
      <button
        v-for="t in tabs"
        :key="t.key"
        class="tab"
        :class="{ active: active === t.key }"
        @click="active = t.key"
      >{{ t.label }}</button>
    </div>

    <div class="tab-body">
      <DailyReplay v-if="active === 'daily'" />
      <IntradayReplay v-else-if="active === 'intraday'" />
      <HistoryList v-else />
    </div>
  </div>
</template>

<style scoped>
.training-page {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  height: 100%;
}
.tabs {
  display: flex;
  gap: var(--space-2);
}
.tab {
  padding: var(--space-2) var(--space-5);
  border: 1px solid var(--color-border);
  background: var(--color-surface);
  border-radius: var(--radius-md);
  cursor: pointer;
  font-size: var(--text-base);
  color: var(--color-text-secondary);
  transition: var(--transition-base);
}
.tab:hover {
  color: var(--color-primary);
}
.tab.active {
  border-color: var(--color-primary);
  color: var(--color-primary);
  background: var(--color-primary-bg);
  font-weight: 600;
}
.tab-body {
  flex: 1;
  min-height: 0;
}
</style>
