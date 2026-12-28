<script setup lang="ts">
/**
 * 通用分页表格
 *
 * - 表头 sticky，表体固定最大高度，超出滚动；
 * - 底部分页条，`rows` 变化时自动回到第 1 页；
 * - 空数据只显示空态，不渲染分页条；
 * - 行点击通过 `row-click` 事件抛出（对话表用）。
 */
import { computed, ref, watch } from 'vue'

export interface DataColumn {
  key: string
  label: string
  width?: string
  align?: 'left' | 'right' | 'center'
  formatter?: (row: Record<string, any>) => string
}

const props = withDefaults(defineProps<{
  columns: DataColumn[]
  rows: Array<Record<string, any>>
  pageSize?: number
  maxHeight?: string
  rowKey?: string | ((row: Record<string, any>) => string | number)
  emptyText?: string
  clickable?: boolean
}>(), {
  pageSize: 10,
  maxHeight: '320px',
  rowKey: undefined,
  emptyText: '暂无数据',
  clickable: false,
})

const emit = defineEmits<{
  'row-click': [row: Record<string, any>]
}>()

const page = ref(1)

const totalPages = computed(() =>
  Math.max(1, Math.ceil(props.rows.length / Math.max(1, props.pageSize))),
)

const pagedRows = computed(() => {
  const start = (page.value - 1) * props.pageSize
  return props.rows.slice(start, start + props.pageSize)
})

watch(() => props.rows, () => {
  page.value = 1
})

function keyOf(row: Record<string, any>, index: number): string | number {
  if (typeof props.rowKey === 'function') return props.rowKey(row)
  if (typeof props.rowKey === 'string' && props.rowKey in row) return row[props.rowKey]
  return index
}

function cellText(row: Record<string, any>, column: DataColumn): string {
  if (column.formatter) return column.formatter(row)
  const value = row[column.key]
  return value === null || value === undefined ? '--' : String(value)
}
</script>

<template>
  <div class="data-table">
    <div v-if="rows.length === 0" class="table-empty" :style="{ height: maxHeight }">
      {{ emptyText }}
    </div>
    <template v-else>
      <div class="table-scroll" :style="{ height: maxHeight }">
        <table>
          <thead>
            <tr>
              <th
                v-for="column in columns"
                :key="column.key"
                scope="col"
                :style="{ width: column.width, textAlign: column.align || 'left' }"
              >
                {{ column.label }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="(row, index) in pagedRows"
              :key="keyOf(row, index)"
              :class="{ clickable }"
              @click="clickable && emit('row-click', row)"
            >
              <td
                v-for="column in columns"
                :key="column.key"
                :style="{ textAlign: column.align || 'left' }"
              >
                <slot :name="`cell-${column.key}`" :row="row">{{ cellText(row, column) }}</slot>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="rows.length > pageSize" class="table-footer">
        <span class="table-total">共 {{ rows.length }} 条</span>
        <button type="button" :disabled="page <= 1" @click="page -= 1">上一页</button>
        <span class="table-page">第 {{ page }} / {{ totalPages }} 页</span>
        <button type="button" :disabled="page >= totalPages" @click="page += 1">下一页</button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.data-table {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}

.table-scroll {
  flex: 0 0 auto;
  min-height: 0;
  overflow: auto;
}

table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-base);
}

thead th {
  position: sticky;
  top: 0;
  z-index: 1;
  padding: 4px 6px;
  background: var(--color-surface);
  border-bottom: 1px solid var(--color-border-light);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  font-weight: 500;
  white-space: nowrap;
}

tbody td {
  height: 32px;
  padding: 4px 6px;
  border-bottom: 1px solid var(--color-border-light);
  font-family: var(--font-mono);
  white-space: nowrap;
}

tbody tr.clickable {
  cursor: pointer;
}

tbody tr.clickable:hover {
  background: var(--color-surface-hover);
}

.table-footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-2);
  padding-top: var(--space-2);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

/* 窄容器（如两表并排）下整块换行，而不是把「上一页」拆成竖排单字 */
.table-total,
.table-page {
  font-family: var(--font-mono);
  white-space: nowrap;
}

.table-footer button {
  flex-shrink: 0;
  padding: 2px 8px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-surface);
  color: var(--color-text-secondary);
  font-family: inherit;
  font-size: var(--text-sm);
  white-space: nowrap;
  cursor: pointer;
}

.table-footer button:disabled {
  cursor: not-allowed;
  opacity: 0.45;
}

.table-empty {  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 96px;
  color: var(--color-text-muted);
  font-size: var(--text-base);
}
</style>
