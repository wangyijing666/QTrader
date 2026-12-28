<script setup lang="ts">
import { computed } from 'vue'
import type { ChatProgressEntry, ToolCallInfo } from '@/types'

const props = defineProps<{
  entries?: ChatProgressEntry[] | null
  tools?: ToolCallInfo[] | null
}>()

const labels: Record<ChatProgressEntry['state'], string> = {
  running: '执行中',
  done: '已完成',
  reused: '复用本轮结果',
  no_data: '未查到数据',
  stale: '未覆盖目标日',
  failed: '失败',
  waiting: '待确认',
  stopped: '已停止',
  unconfirmed: '未收到结果',
}

const rows = computed<ChatProgressEntry[]>(() => props.entries ?? (props.tools ?? []).map((tool, index) => ({
  id: tool.call_id ?? `archived-${index}`,
  title: tool.label || tool.name,
  state: tool.ok === false ? 'failed' : tool.reused ? 'reused' : tool.ok ? 'done' : 'unconfirmed',
  tool: { name: tool.name, duration_ms: tool.duration_ms, attempts: tool.attempts },
})))

function elapsed(milliseconds?: number) {
  if (milliseconds == null || !Number.isFinite(milliseconds) || milliseconds < 0) return ''
  return milliseconds < 1000 ? `${Math.round(milliseconds)} 毫秒` : `${(milliseconds / 1000).toFixed(1)} 秒`
}

const sourceLabels: Record<string, string> = {
  qmt_shared: 'QMT 共享行情',
  mysql: 'MySQL',
}

function sourceLabel(value: string) {
  return sourceLabels[value] ?? value
}

const freshnessLabels: Record<string, string> = {
  fresh: '有效',
  reference: '可按日期引用',
  session_snapshot: '休市快照',
  historical: '历史记录',
  stale: '已过期',
  unverified: '时点未核实',
  partial: '部分时效未通过',
}

function freshnessLabel(tool: NonNullable<ChatProgressEntry['tool']>) {
  const status = tool.freshness_status ?? ''
  const label = freshnessLabels[status] ?? status
  return tool.freshness_as_of ? `${label}（截至 ${tool.freshness_as_of}）` : label
}
</script>

<template>
  <ol v-if="rows.length" class="activity-log" aria-label="本轮执行步骤" role="list">
    <li v-for="entry in rows" :key="entry.id" :data-state="entry.state" class="activity-row">
      <component :is="entry.tool ? 'details' : 'div'" :class="{ 'activity-tool': entry.tool }">
        <component :is="entry.tool ? 'summary' : 'div'" class="activity-heading">
          <span class="activity-main">
            <span class="activity-title">{{ entry.title }}</span>
            <span v-if="entry.summary" class="activity-description">{{ entry.summary }}</span>
          </span>
          <span class="activity-meta">
            <span class="activity-state">{{ entry.state === 'done' && entry.tool ? '已返回' : labels[entry.state] }}</span>
            <span v-if="entry.tool?.duration_ms != null" class="activity-time">{{ elapsed(entry.tool.duration_ms) }}</span>
          </span>
        </component>
        <dl v-if="entry.tool" class="activity-details">
          <dt>工具</dt><dd><code>{{ entry.tool.name }}</code></dd>
          <template v-if="entry.tool.purpose && entry.summary !== entry.tool.purpose">
            <dt>用途</dt><dd>{{ entry.tool.purpose }}</dd>
          </template>
          <template v-for="parameter in entry.tool.parameters" :key="parameter.label">
            <dt>{{ parameter.label }}</dt><dd>{{ parameter.value }}</dd>
          </template>
          <template v-if="entry.tool.data_source">
            <dt>数据来源</dt><dd>{{ sourceLabel(entry.tool.data_source) }}</dd>
          </template>
          <template v-if="entry.tool.freshness_status">
            <dt>时效</dt><dd>{{ freshnessLabel(entry.tool) }}</dd>
          </template>
          <template v-if="(entry.tool.attempts ?? 0) > 1">
            <dt>尝试次数</dt><dd>{{ entry.tool.attempts }}</dd>
          </template>
        </dl>
      </component>
    </li>
  </ol>
</template>

<style scoped>
.activity-log {
  list-style: none;
  margin: var(--space-1) 0 var(--space-2);
  padding: 0;
  font-size: var(--text-sm);
}
.activity-row {
  --step-color: var(--color-text-muted);
  position: relative;
  padding-inline-start: var(--space-4);
  min-width: 0;
}
.activity-row::before {
  content: '';
  position: absolute;
  inset-inline-start: 4px;
  inset-block-start: 13px;
  inline-size: 7px;
  block-size: 7px;
  background: var(--step-color);
  border-radius: 50%;
}
.activity-row:not(:last-child)::after {
  content: '';
  position: absolute;
  inset-inline-start: 7px;
  inset-block: 20px -13px;
  border-inline-start: 1px solid var(--color-border);
}
.activity-row[data-state="running"] { --step-color: var(--color-primary); }
.activity-row[data-state="failed"] { --step-color: var(--color-danger); }
.activity-row[data-state="no_data"], .activity-row[data-state="waiting"] { --step-color: var(--color-warning); }
.activity-heading {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: var(--space-2);
  padding: var(--space-2);
  line-height: 1.45;
}
.activity-tool > summary {
  position: relative;
  list-style: none;
  border-radius: var(--radius-sm);
  cursor: pointer;
  padding-inline-end: 21px;
}
.activity-tool > summary::-webkit-details-marker { display: none; }
.activity-tool > summary::after {
  content: '';
  position: absolute;
  inset-inline-end: 6px;
  inset-block-start: 13px;
  width: 6px;
  height: 6px;
  border: solid var(--color-text-muted);
  border-width: 0 1.5px 1.5px 0;
  transform: rotate(-45deg);
}
.activity-tool[open] > summary::after { transform: rotate(45deg); }
.activity-tool > summary:hover { background: var(--color-surface-hover); }
.activity-tool > summary:focus-visible { outline: 2px solid var(--color-primary); }
.activity-main { display: grid; min-width: 0; overflow-wrap: anywhere; }
.activity-title { color: var(--color-text); font-weight: 600; }
.activity-description, .activity-time { color: var(--color-text-secondary); }
.activity-description { margin-block-start: 3px; }
.activity-meta { display: grid; justify-items: end; color: var(--step-color); font-variant-numeric: tabular-nums; }
.activity-row[data-state="running"] .activity-state { color: var(--color-primary-hover); font-weight: 600; }
.activity-details {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 3px var(--space-3);
  margin: 0 var(--space-2) var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-inline-start: 1px solid var(--color-border);
  background: var(--color-surface-alt);
}
.activity-details dt { color: var(--color-text-secondary); }
.activity-details dd { margin: 0; overflow-wrap: anywhere; color: var(--color-text); }
</style>
