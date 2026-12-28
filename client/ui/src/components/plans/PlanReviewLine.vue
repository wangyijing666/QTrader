<script setup lang="ts">
/**
 * 「最近复盘」行（spec 55 前端入口）
 *
 * 挂在交易计划卡片的「操作建议」区：把盘后复盘结论（是否触及计划位 / 建议动作）
 * 贴回它对应的那张计划上，形成"计划 → 次日复盘"的闭环。
 *
 * 之前盘后复盘只有后端 API + AI 对话 prompt 注入，前端零入口（用户看不到）；
 * 数据源 `GET /api/local/review/recent`，按 stock_code 与当前计划匹配。
 */
import { computed } from 'vue'
import type { PlanReviewItem } from '@/types'

const props = defineProps<{ review: PlanReviewItem | null }>()

/** verdict → 展示（标签 / 颜色），与后端 VERDICT_LABEL 保持一致 */
const VERDICT_META: Record<string, { label: string; color: string }> = {
  triggered: { label: '触及', color: '#e67e22' },
  deviation: { label: '偏离', color: '#d35400' },
  not_triggered: { label: '未触及', color: '#7f8c8d' },
  no_data: { label: '证据不足或需核查', color: '#95a5a6' },
}

const meta = computed(() => VERDICT_META[props.review?.verdict || ''] || { label: props.review?.verdict || '—', color: '#95a5a6' })
</script>

<template>
  <div v-if="review" class="review-line" :title="review.summary">
    <span class="rv-title">最近复盘</span>
    <span class="rv-badge" :style="{ background: meta.color }">{{ meta.label }}</span>
    <span class="rv-date">{{ review.review_date }}</span>
    <span v-if="review.legacy" class="rv-date">旧规则归档</span>
    <span class="rv-summary">{{ review.summary }}</span>
    <span v-if="review.suggested_action" class="rv-action">{{ review.suggested_action }}</span>
  </div>
</template>

<style scoped>
.review-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 8px;
  padding: 6px 10px;
  border-radius: 5px;
  background: #f7f8fa;
  border-left: 3px solid #bdc3c7;
  font-size: 12px;
  color: #555;
}
.rv-title { color: #999; flex-shrink: 0; }
.rv-badge {
  padding: 1px 8px;
  border-radius: 3px;
  color: #fff;
  font-weight: 600;
  font-size: 11px;
  flex-shrink: 0;
}
.rv-date { color: #999; font-variant-numeric: tabular-nums; flex-shrink: 0; }
.rv-summary { flex: 1 1 220px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.rv-action { color: #2980b9; font-weight: 600; flex-shrink: 0; }
</style>
