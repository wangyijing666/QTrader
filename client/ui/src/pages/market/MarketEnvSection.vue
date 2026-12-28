<script setup lang="ts">
defineOptions({ name: 'MarketEnvSection' })
/**
 * 市场环境 — 全市场 ADX 分布判定：趋势市/震荡市/过渡市（MarketPage 子区块）
 * 数据自持：拉取 /market/env，向父页面暴露 load(refresh) 由页面统一编排加载（最慢，后台加载）。
 */
import { ref, computed } from 'vue'
import { getMarketEnv } from '@/api/market'
import { sectionData, useMarketSection } from './useMarketSection'
import Card from '@/components/common/Card.vue'
import SectionState from '@/components/common/SectionState.vue'
import type { MarketEnv } from '@/types'


// ── 市场环境（全市场 ADX 分布：趋势市/震荡市/过渡市） ──
const marketEnv = ref<MarketEnv | null>(null)

const { loading, loadError, load, refresh } = useMarketSection('市场环境', async (force) => {
  marketEnv.value = sectionData(await getMarketEnv(force))
})

defineExpose({ load, refresh })

const trendPct = computed(() => marketEnv.value?.stock_count
  ? Math.round(marketEnv.value.breakdown.trend / marketEnv.value.stock_count * 100) : 0)
const rangePct = computed(() => marketEnv.value?.stock_count
  ? Math.round(marketEnv.value.breakdown.range / marketEnv.value.stock_count * 100) : 0)
const transPct = computed(() => marketEnv.value?.stock_count
  ? Math.round(marketEnv.value.breakdown.transition / marketEnv.value.stock_count * 100) : 0)

function envClass(label: string) {
  return label === '趋势市' ? 'up' : label === '震荡市' ? 'down' : label === '过渡市' ? 'warn' : ''
}
function envHint(label: string) {
  return { '趋势市': '趋势股占比达到 60%', '震荡市': '趋势股占比不超过 40%', '过渡市': '趋势股占比介于 40% 和 60% 之间' }[label] || ''
}

/** 空态文案：无数据 / 数据不足 两种（P2-5 三态统一） */
const envEmptyText = computed(() =>
  marketEnv.value ? '全市场日K数据不足，暂无法判定环境' : '暂无市场环境数据')
</script>

<template>
  <!-- ── 市场环境（全市场 ADX 分布：趋势市/震荡市） ── -->
  <Card title="市场环境" class="env-card">
    <template #extra>
      <span v-if="marketEnv?.as_of || marketEnv?.stock_count" class="sentiment-ts">日线截至 {{ marketEnv.as_of || marketEnv.date }}</span>
      <button class="card-refresh-btn" @click="refresh" :disabled="loading">
        <span v-if="loading">刷新中</span>
        <span v-else>刷新</span>
      </button>
    </template>

    <!-- 三态统一（P2-5）：数据为 null / 样本不足时展示空态文案而非空白 -->
    <SectionState
      :error="loadError"
      :loading="loading"
      :empty="!marketEnv || !marketEnv.stock_count"
      :empty-text="envEmptyText"
      loading-text="扫描全市场计算 ADX 分布..."
    >
      <div v-if="marketEnv" class="env-body">
        <template v-if="marketEnv.stock_count">
        <div class="env-hint" v-if="marketEnv.universe">
          {{ marketEnv.universe }}<span v-if="marketEnv.excluded_count">，排除 {{ marketEnv.excluded_count }} 只非股票证券</span>
        </div>
        <div v-if="marketEnv.window_start" class="env-hint">归档范围 {{ marketEnv.window_start }} 至 {{ marketEnv.as_of || marketEnv.date }}</div>
        <p v-if="marketEnv.missing_dates?.length" class="env-gap" role="status">
          缺少 {{ marketEnv.missing_dates.join('、') }} 的日线，按已有归档日计算。
        </p>
        <p v-else-if="marketEnv.calendar_error" class="env-gap" role="status">
          无法核验交易日是否连续。{{ marketEnv.calendar_error }}
        </p>
        <span v-if="marketEnv.invalid_count" class="env-hint">不完整或异常的日线未纳入，共 {{ marketEnv.invalid_count }} 只。</span>
        <div class="env-main">
          <div class="env-label-wrap">
            <span class="env-label" :class="envClass(marketEnv.label)">{{ marketEnv.label }}</span>
            <span class="env-hint">{{ envHint(marketEnv.label) }}</span>
          </div>
          <div class="env-stats">
            <div class="env-stat">
              <span class="es-label">趋势股占比</span>
              <span class="es-value">{{ marketEnv.trending_ratio == null ? '--' : (marketEnv.trending_ratio * 100).toFixed(0) + '%' }}</span>
            </div>
            <div class="env-stat">
              <span class="es-label">平均 ADX</span>
              <span class="es-value">{{ marketEnv.avg_adx?.toFixed(1) ?? '--' }}</span>
            </div>
            <div class="env-stat">
              <span class="es-label">样本数</span>
              <span class="es-value">{{ marketEnv.stock_count }}</span>
            </div>
          </div>
        </div>
        <div class="env-breakdown">
          <div class="eb-row">
            <span class="eb-label">趋势（ADX≥25）</span>
            <div class="eb-bar"><div class="eb-fill" :style="{ width: trendPct + '%' }"></div></div>
            <span class="eb-num">{{ marketEnv.breakdown.trend }}</span>
          </div>
          <div class="eb-row">
            <span class="eb-label">震荡（ADX≤20）</span>
            <div class="eb-bar"><div class="eb-fill range" :style="{ width: rangePct + '%' }"></div></div>
            <span class="eb-num">{{ marketEnv.breakdown.range }}</span>
          </div>
          <div class="eb-row">
            <span class="eb-label">过渡</span>
            <div class="eb-bar"><div class="eb-fill transition" :style="{ width: transPct + '%' }"></div></div>
            <span class="eb-num">{{ marketEnv.breakdown.transition }}</span>
          </div>
        </div>
      </template>
      </div>
    </SectionState>
  </Card>
</template>

<style scoped>
.env-gap { margin: 4px 0; color: var(--color-warning); font-size: var(--text-xs); line-height: 1.6; }
.sentiment-ts {
  font-size: 11px;
  color: var(--color-text-secondary);
  margin-right: 8px;
}

/* ── 按钮变体 ── */
.btn-text {
  padding: 4px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  transition: all 0.15s;
}

.btn-text:hover {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.btn-text:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* ── 市场环境卡片（全市场 ADX 分布） ── */
.env-card {
  font-size: 13px;
}

.env-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.env-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.env-label-wrap {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.env-label {
  font-size: 22px;
  font-weight: 700;
  padding: 2px 14px;
  border-radius: var(--radius-md);
  background: rgba(128, 128, 128, 0.12);
  color: var(--color-text);
}

.env-label.up {
  background: rgba(231, 76, 60, 0.14);
  color: var(--color-up);
}

.env-label.down {
  background: rgba(46, 204, 113, 0.14);
  color: var(--color-down);
}

.env-label.warn {
  background: rgba(241, 196, 15, 0.16);
  color: var(--color-warning);
}

.env-hint {
  font-size: 12px;
  color: var(--color-text-secondary);
}

.env-stats {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
}

.env-stat {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.es-label {
  font-size: 11px;
  color: var(--color-text-secondary);
}

.es-value {
  font-size: 16px;
  font-weight: 600;
}

.env-breakdown {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.eb-row {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
}

.eb-label {
  width: 96px;
  color: var(--color-text-secondary);
  flex-shrink: 0;
}

.eb-bar {
  flex: 1;
  height: 8px;
  border-radius: 4px;
  background: var(--color-border);
  overflow: hidden;
}

.eb-fill {
  height: 100%;
  border-radius: 4px;
  background: #e74c3c;
}

.eb-fill.range {
  background: #2ecc71;
}

.eb-fill.transition {
  background: #f1c40f;
}

.eb-num {
  width: 40px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.card-refresh-btn {
  background: none;
  border: 1px solid var(--color-border);
  color: var(--color-text-secondary);
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 4px;
  cursor: pointer;
  transition: all 0.2s;
}
.card-refresh-btn:hover:not(:disabled) {
  background: var(--color-hover);
  color: var(--color-text);
  border-color: var(--color-text-secondary);
}
.card-refresh-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
