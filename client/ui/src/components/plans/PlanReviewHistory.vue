<script setup lang="ts">
import { ref } from 'vue'
import { getReviewList } from '@/api/reviews'
import type { PlanReviewItem } from '@/types'

const day = ref('')
const items = ref<PlanReviewItem[]>([])
const notice = ref('')
const loaded = ref(false)
let request = 0

const conditions = { touched: '已触及', not_touched: '未触及', insufficient_data: '证据不足', manual_check: '人工核查' }

async function load(): Promise<void> {
  const current = ++request
  const target = day.value
  loaded.value = true
  notice.value = '正在读取计划核对'
  items.value = []
  try {
    const result = await getReviewList({ date: target || undefined })
    if (current !== request) return
    if (result.code !== 200 || !result.data || (target && result.data.date !== target)) {
      throw new Error(result.msg || '无法读取所选交易日')
    }
    day.value = result.data.date || target
    items.value = result.data.items
    notice.value = items.value.length ? '' : '该日暂无计划核对记录'
  } catch (cause) {
    if (current === request) notice.value = cause instanceof Error ? cause.message : '计划核对读取失败'
  }
}

function open(event: Event): void {
  if ((event.currentTarget as HTMLDetailsElement).open && !loaded.value) {
    void load()
  }
}
</script>

<template>
  <details class="plan-history" @toggle="open">
    <summary>计划核对与历史提醒</summary>
    <label>交易日 <input v-model="day" type="date" @change="load"></label>
    <p :role="loaded ? 'status' : undefined">{{ notice }}</p>
    <article v-for="item in items" :key="item.stock_code">
      <h4>{{ item.stock_name }} {{ item.stock_code }}</h4>
      <p>{{ item.summary }} <span v-if="item.legacy">（旧规则归档）</span></p>
      <details v-for="version in item.versions" :key="version.plan_version_id">
        <summary>计划版本 #{{ version.plan_version_id }}</summary>
        <p>生效 {{ version.confirmed_at }} 至 {{ version.effective_until }}（北京时间）</p>
        <p v-if="version.origin_trace_id">生成 Trace {{ version.origin_trace_id }}</p>
        <p v-if="version.legacy">旧计划无结构化条件</p>
        <p v-else>分钟覆盖 {{ version.minute_coverage.available }}/{{ version.minute_coverage.expected }}</p>
        <ul v-if="version.conditions.length">
          <li v-for="condition in version.conditions" :key="condition.condition_id">
            {{ condition.condition }} · {{ conditions[condition.result] }}
            <template v-if="condition.evidence">
              · {{ condition.evidence.source }} {{ condition.evidence.end_at || condition.evidence.as_of }}
              · {{ condition.evidence.price }} 元
            </template>
          </li>
        </ul>
        <div v-for="alert in version.recorded_alerts" :key="alert.alert_id">
          已记录提醒 {{ alert.alert_id }}（{{ alert.fired_at }}）
          <ul><li v-for="quote in alert.quotes" :key="quote.as_of">{{ quote.source }} {{ quote.as_of }} · {{ quote.price }} 元</li></ul>
        </div>
      </details>
    </article>
  </details>
</template>

<style scoped>
.plan-history { padding: 10px 12px; border: 1px solid var(--border-color, #ddd); border-radius: 6px; max-height: 42vh; overflow: auto; }
.plan-history > label { display: block; margin-top: 10px; }
.plan-history > article { margin: 8px 0; }
.plan-history p { margin: 6px 0; }
</style>
