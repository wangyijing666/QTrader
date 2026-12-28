<script setup lang="ts">
/**
 * AI 训练营 — 历史成绩
 * 展示历史训练成绩（MySQL training_records），含收益率/成交/买卖点。
 */
import { ref, onMounted } from 'vue'
import { getTrainingRecords } from '@/api/training'
import type { TrainingRecord } from '@/api/training'

const records = ref<TrainingRecord[]>([])
const loading = ref(false)
const error = ref('')
const expanded = ref<number | null>(null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const resp = await getTrainingRecords(undefined, 50)
    if (resp.code !== 200) throw new Error(resp.message || '查询失败')
    records.value = resp.data ?? []
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function formatTime(created: string): string {
  if (!created) return ''
  return created.slice(0, 16).replace('T', ' ')
}

function retClass(pct: number): string {
  return pct >= 0 ? 'up' : 'down'
}

function toggle(id: number) {
  expanded.value = expanded.value === id ? null : id
}

onMounted(load)
</script>

<template>
  <div class="history">
    <div class="toolbar">
      <h3>历史成绩</h3>
      <button class="btn-primary" :disabled="loading" @click="load">
        {{ loading ? '加载中…' : '刷新' }}
      </button>
    </div>

    <div v-if="error" class="error">{{ error }}</div>

    <div v-if="records.length === 0 && !loading" class="empty">还没有训练记录，去玩一局吧。</div>

    <div class="list">
      <div v-for="r in records" :key="r.id" class="record" @click="toggle(r.id)">
        <div class="record-main">
          <span class="mode" :class="r.mode">{{ r.mode === 'daily' ? '日K' : '分时' }}</span>
          <span class="name">{{ r.stock_name || r.stock_code }}</span>
          <span class="code muted">{{ r.stock_code }}</span>
          <span class="date muted">{{ r.mode === 'daily' ? `${r.start_date?.slice(0, 10)} ~ ${r.end_date?.slice(0, 10)}` : r.start_date?.slice(0, 10) }}</span>
          <span class="time muted">{{ formatTime(r.created_at) }}</span>
          <span class="pct" :class="retClass(r.return_pct)">{{ r.return_pct.toFixed(2) }}%</span>
        </div>

        <div v-if="expanded === r.id" class="record-detail">
          <div class="detail-row">
            <span>初始资金</span><b class="mono">{{ r.initial_capital.toFixed(2) }}</b>
            <span>期末资产</span><b class="mono">{{ r.final_assets.toFixed(2) }}</b>
            <span>成交次数</span><b class="mono">{{ r.trade_count }}</b>
          </div>
          <div v-if="r.buy_points && r.buy_points.length" class="points">
            <div v-for="(p, i) in r.buy_points" :key="i" class="point-row">
              <span :class="p.side">{{ p.side === 'buy' ? '买' : '卖' }}</span>
              <span class="mono">{{ p.price.toFixed(2) }}</span>
              <span class="mono">{{ p.qty }}股</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.history {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}
.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.toolbar h3 {
  margin: 0;
  font-size: var(--text-lg);
  color: var(--color-text);
}
.error {
  color: #fff;
  font-size: var(--text-sm);
  padding: var(--space-2) var(--space-3);
  background: var(--color-danger);
  border-radius: var(--radius-md);
}
.empty {
  color: var(--color-text-muted);
  text-align: center;
  padding: var(--space-8);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
}
.list {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}
.record {
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: var(--space-3) var(--space-4);
  cursor: pointer;
  transition: var(--transition-fast);
}
.record:hover {
  border-color: var(--color-primary);
}
.record-main {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
  font-size: var(--text-sm);
}
.mode {
  padding: 1px 8px;
  border-radius: var(--radius-full);
  font-size: var(--text-xs);
  font-weight: 600;
}
.mode.daily {
  background: var(--color-primary-bg);
  color: var(--color-primary);
}
.mode.intraday {
  background: rgba(243, 156, 18, 0.12);
  color: var(--color-warning);
}
.name {
  font-weight: 600;
  color: var(--color-text);
}
.code {
  color: var(--color-text-muted);
}
.date,
.time {
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}
.pct {
  margin-left: auto;
  font-weight: 700;
  font-family: var(--font-mono);
  font-size: var(--text-md);
}
.up {
  color: var(--color-up);
}
.down {
  color: var(--color-down);
}
.muted {
  color: var(--color-text-muted);
}
.record-detail {
  border-top: 1px solid var(--color-border-light);
  margin-top: var(--space-3);
  padding-top: var(--space-3);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}
.detail-row {
  display: flex;
  gap: var(--space-3);
  font-size: var(--text-xs);
  color: var(--color-text-secondary);
  align-items: center;
}
.detail-row b {
  color: var(--color-text);
  font-family: var(--font-mono);
  margin-right: var(--space-4);
}
.points {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}
.point-row {
  display: flex;
  gap: var(--space-2);
  font-size: var(--text-xs);
  background: var(--color-surface-alt);
  padding: 2px 8px;
  border-radius: var(--radius-sm);
}
.point-row .buy {
  color: var(--color-up);
  font-weight: 700;
}
.point-row .sell {
  color: var(--color-down);
  font-weight: 700;
}
.mono {
  font-family: var(--font-mono);
}
</style>
