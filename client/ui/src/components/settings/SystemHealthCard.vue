<script setup lang="ts">
/**
 * 系统健康检查卡片（53-SPEC）— 挂在「设置」页
 *
 * 一屏看清组件状态：MySQL/QMT/数据源/调度器/采集数据新鲜度/告警积压/LLM/日志/WS。
 * 数据由后端 `GET /api/local/system/health` 给出（每项 {item, label, status, value, detail}）。
 */
import { ref, computed, onMounted } from 'vue'
import { getSystemHealth } from '@/api/system'
import type { SystemHealthItem, SystemHealthReport } from '@/api/system'
import Card from '@/components/common/Card.vue'

const report = ref<SystemHealthReport | null>(null)
const loading = ref(false)
const errMsg = ref('')

/** 状态 → 文案与配色（与后端 ok/warn/error/unknown 一一对应） */
const STATUS_META: Record<string, { label: string; color: string }> = {
  ok: { label: '正常', color: '#2ecc71' },
  warn: { label: '注意', color: '#f39c12' },
  error: { label: '异常', color: '#e74c3c' },
  unknown: { label: '未知', color: '#7f8c8d' },
}
const ORDER = ['ok', 'warn', 'error', 'unknown'] as const

const items = computed<SystemHealthItem[]>(() => report.value?.items || [])
const chips = computed(() => {
  const s = report.value?.summary
  if (!s) return []
  return ORDER.filter((k) => (s[k] || 0) > 0).map((k) => ({
    key: k, label: STATUS_META[k].label, color: STATUS_META[k].color, count: s[k],
  }))
})

async function load() {
  loading.value = true
  errMsg.value = ''
  try {
    const r = await getSystemHealth()
    report.value = r?.data ?? null
  } catch (e: any) {
    report.value = null
    errMsg.value = e?.message ? `加载失败：${e.message}` : '加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(load)
defineExpose({ load })

function meta(status: string) {
  return STATUS_META[status] || { label: status, color: '#7f8c8d' }
}
</script>

<template>
  <Card title="系统健康" class="health-card">
    <template #extra>
      <span v-if="report?.checked_at" class="sh-time">{{ report.checked_at }}</span>
      <button class="btn-ghost sh-refresh" :disabled="loading" @click="load">
        {{ loading ? '检查中…' : '重新体检' }}
      </button>
    </template>

    <div v-if="errMsg" class="sh-err">{{ errMsg }}</div>
    <div v-else-if="loading && !report" class="sh-loading">检查中…</div>

    <template v-else-if="report">
      <div class="sh-head">
        <span class="sh-overall" :style="{ background: meta(report.overall).color }">
          {{ meta(report.overall).label }}
        </span>
        <span
          v-for="c in chips"
          :key="c.key"
          class="sh-chip"
          :style="{ borderColor: c.color, color: c.color }"
        >{{ c.label }} {{ c.count }}</span>
      </div>

      <div v-if="!items.length" class="sh-empty">暂无体检项</div>

      <ul v-else class="sh-list">
        <li v-for="it in items" :key="it.item" class="sh-item">
          <span class="sh-label">{{ it.label }}</span>
          <span class="sh-value">{{ it.value ?? '-' }}</span>
          <span class="sh-detail">{{ it.detail || '' }}</span>
          <span class="sh-badge" :style="{ background: meta(it.status).color }">
            {{ meta(it.status).label }}
          </span>
        </li>
      </ul>
    </template>

    <div v-else class="sh-empty">暂无体检结果</div>
  </Card>
</template>

<style scoped>
.health-card { container-type: inline-size; }
.health-card :deep(.card-hd) { flex-wrap: wrap; }
.health-card :deep(.hd-extra) { max-width: 100%; }
.sh-time {
  font-size: 11px;
  color: var(--color-text-muted);
  margin-right: var(--space-2);
}
.sh-refresh {
  font-size: 12px;
}
.sh-err {
  color: var(--color-danger, #e74c3c);
  font-size: 13px;
}
.sh-loading,
.sh-empty {
  color: var(--color-text-muted);
  font-size: 13px;
  padding: 6px 0;
}
.sh-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.sh-overall {
  padding: 2px 10px;
  border-radius: 4px;
  color: #fff;
  font-size: 12px;
  font-weight: 600;
}
.sh-chip {
  font-size: 12px;
  padding: 1px 8px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
}
.sh-list {
  list-style: none;
  margin: 0;
  padding: 0;
  font-size: 12px;
}
.sh-item {
  display: grid;
  grid-template-columns: 110px minmax(130px, 1fr) minmax(0, 2fr) auto;
  align-items: center;
  gap: 6px 10px;
  padding: 8px 4px;
  border-bottom: 1px solid var(--color-border);
  overflow-wrap: anywhere;
}
.sh-label {
  color: var(--color-text);
  font-weight: 600;
}
.sh-value {
  font-family: var(--font-mono, monospace);
  color: var(--color-text-secondary);
}
.sh-detail { color: var(--color-text-muted); }
@container (max-width: 620px) {
  .sh-item { grid-template-columns: minmax(0, 1fr) auto; }
  .sh-badge { grid-column: 2; grid-row: 1; }
  .sh-detail, .sh-value { grid-column: 1 / -1; }
  .sh-detail:empty { display: none; }
}
.sh-badge {
  padding: 1px 8px;
  border-radius: 4px;
  color: #fff;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
</style>
