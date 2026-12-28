<script setup lang="ts">
/**
 * Section 三态统一组件（P2-5 抽取）
 *
 * 背景：行情页 5 个卡片的三态实现不一致——
 *   OverviewSection / SentimentSection 只有 `v-if`（数据为 null 时整块空白）
 *   MarketEnvSection / CalendarSection 用 `.section-empty`
 *   LimitUpDownSection 用 `.state-error` 范式
 * 本组件统一为：错误 → 加载中 → 空 → 正常内容（默认插槽），
 * 并保证「数据为 null」时至少渲染一句空态文案，不再出现空白区块。
 *
 * 用法：
 *   <SectionState :loading="x" :error="err" :empty="!data" empty-text="暂无数据">
 *     <div v-if="data">…</div>
 *   </SectionState>
 */
withDefaults(defineProps<{
  /** 加载中 */
  loading?: boolean
  /** 空态（通常传 !data，渲染空态时不渲染插槽） */
  empty?: boolean
  /** 错误信息（非空则优先展示错误态） */
  error?: string | null
  /** 空态文案 */
  emptyText?: string
  /** 默认错误文案（error 为空字符串时不展示错误态） */
  errorText?: string
  /** 加载文案 */
  loadingText?: string
}>(), {
  loading: false,
  empty: false,
  error: '',
  emptyText: '暂无数据',
  errorText: '加载失败，请稍后重试',
  loadingText: '加载中...',
})
</script>

<template>
  <div v-if="error" class="state-error" role="alert">{{ error }}</div>
  <div v-else-if="loading" class="state-loading">{{ loadingText }}</div>
  <div v-else-if="empty" class="section-empty">{{ emptyText }}</div>
  <slot v-else />
</template>

<style scoped>
.state-loading {
  padding: 20px;
  text-align: center;
  color: var(--color-text-secondary);
  font-size: 13px;
}
.section-empty {
  padding: 24px 0;
  text-align: center;
  color: var(--color-text-secondary);
  font-size: 13px;
}
.state-error {
  padding: 12px 16px;
  text-align: center;
  background: rgba(231, 76, 60, 0.08);
  border-radius: var(--radius-md);
  color: var(--color-danger);
  font-size: 13px;
}
</style>
