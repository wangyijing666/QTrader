<script setup lang="ts">
/**
 * 分页组件（P2-5 抽取）
 *
 * 背景：NewsList.vue 与 ReportList.vue 各自实现了一份逐行同构的分页逻辑与样式
 * （含 `'...'` 省略逻辑，合计 ~110 行重复）。本组件统一承载：
 * - `page` / `total` / `pageSize` → 计算 `totalPages` 与页码序列
 * - `change` 事件向外抛出目标页码（点击当前页 / 越界不抛）
 * - 总页数 ≤ 1 时整体不渲染（保持原 `v-if="totalPages > 1"` 行为）
 * - 可选 `extra` 插槽（如 ReportList 的「共 N 条」）
 */
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  /** 当前页（1 起） */
  page: number
  /** 总记录数 */
  total: number
  /** 每页条数 */
  pageSize?: number
}>(), { pageSize: 10 })

const emit = defineEmits<{ change: [page: number] }>()

const totalPages = computed(() => Math.max(1, Math.ceil(props.total / props.pageSize)))

const pageNumbers = computed<(number | string)[]>(() => {
  const current = props.page
  const total = totalPages.value
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1)
  // 显示当前页附近的页码
  const pages: (number | string)[] = [1]
  const start = Math.max(2, current - 2)
  const end = Math.min(total - 1, current + 2)
  if (start > 2) pages.push('...')
  for (let i = start; i <= end; i++) pages.push(i)
  if (end < total - 1) pages.push('...')
  if (total > 1) pages.push(total)
  return pages
})

/** 切页：越界或原地点击不触发（与原 goPage 行为一致） */
function go(page: number) {
  if (page < 1 || page > totalPages.value || page === props.page) return
  emit('change', page)
}
</script>

<template>
  <div v-if="totalPages > 1" class="pagination">
    <button
      class="page-btn"
      :disabled="page <= 1"
      @click="go(page - 1)"
    >上一页</button>

    <template v-for="p in pageNumbers" :key="p">
      <span v-if="p === '...'" class="page-ellipsis">...</span>
      <button
        v-else
        class="page-btn"
        :class="{ active: p === page }"
        :aria-current="p === page ? 'page' : undefined"
        @click="go(p as number)"
      >{{ p }}</button>
    </template>

    <button
      class="page-btn"
      :disabled="page >= totalPages"
      @click="go(page + 1)"
    >下一页</button>

    <slot name="extra" />
  </div>
</template>

<style scoped>
.pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 12px 0 4px;
  flex-wrap: wrap;
}
.page-btn {
  min-width: 32px;
  height: 28px;
  padding: 0 8px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-surface);
  color: var(--color-text-secondary);
  font-size: 12px;
  cursor: pointer;
  transition: var(--transition-fast);
  font-family: inherit;
}
.page-btn:hover:not(:disabled) {
  border-color: var(--color-primary);
  color: var(--color-primary);
}
.page-btn.active {
  background: var(--color-primary);
  border-color: var(--color-primary);
  color: #fff;
}
.page-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.page-ellipsis {
  width: 24px;
  text-align: center;
  color: var(--color-text-muted);
  font-size: 12px;
}
</style>
