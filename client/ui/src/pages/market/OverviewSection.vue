<script setup lang="ts">
defineOptions({ name: 'OverviewSection' })
/**
 * 大盘概览 — 指数行情 + 个股/ETF 涨跌分布（MarketPage 子区块）
 * 数据自持：本组件自行拉取 /market/overview，向父页面暴露 load() 由页面统一编排加载。
 */
import { ref, computed } from 'vue'
import { useRouter } from 'vue-router'
import { getMarketOverview } from '@/api/market'
import { sectionData, useMarketSection } from './useMarketSection'
import Card from '@/components/common/Card.vue'
import SectionState from '@/components/common/SectionState.vue'
import StaleBadge from '@/components/common/StaleBadge.vue'
import { marketExclusions } from '@/utils/marketSource'
import type { MarketOverview } from '@/types'

const router = useRouter()

// ── 市场概览 ──
const overview = ref<MarketOverview | null>(null)
// 已提供同日子集时，指数与宽度必须同时使用该子集。
const snapshot = computed(() => overview.value?.dated ?? overview.value)
const breadth = computed(() => snapshot.value?.breadth)
const exclusions = computed(() => {
  const dated = overview.value?.dated
  if (!dated) return ''
  if (typeof dated.excluded_count === 'number') return marketExclusions(dated)
  const raw = overview.value?.breadth
  if (!raw || !dated.breadth) return ''
  const count = (overview.value?.listed_count ?? raw.total_stocks + raw.total_etfs)
    - dated.breadth.total_stocks - dated.breadth.total_etfs
  return marketExclusions({ excluded_count: count })
})

/** 柱状图配置：每根柱子的字段定义 */
const BAR_FIELDS = [
  { key: 'le_minus5', label: '<-5', color: 'bar-green' },
  { key: 'minus5_minus3', label: '-5~-3', color: 'bar-green' },
  { key: 'minus3_minus1', label: '-3~-1', color: 'bar-green' },
  { key: 'minus1_0', label: '-1~0', color: 'bar-green' },
  { key: 'flat', label: '0', color: 'bar-gray' },
  { key: '0_1', label: '0~1', color: 'bar-red' },
  { key: '1_3', label: '1~3', color: 'bar-red' },
  { key: '3_5', label: '3~5', color: 'bar-red' },
  { key: 'ge_5', label: '>5', color: 'bar-red' },
]

function buildBars(cat: { [k: string]: number }): Array<{ key: string; label: string; color: string; count: number; pct: number }> {
  const maxVal = Math.max(...BAR_FIELDS.map(f => cat[f.key] || 0), 1)
  return BAR_FIELDS.map(f => ({
    ...f,
    count: cat[f.key] || 0,
    pct: Math.round(((cat[f.key] || 0) / maxVal) * 100),
  }))
}

const stockBars = computed(() => breadth.value ? buildBars(breadth.value.stocks) : [])
const etfBars = computed(() => breadth.value ? buildBars(breadth.value.etfs) : [])

function breadthSummary(cat: { [k: string]: number }, total: number) {
  const down = (cat.le_minus5 || 0) + (cat.minus5_minus3 || 0) + (cat.minus3_minus1 || 0) + (cat.minus1_0 || 0)
  const flat = cat.flat || 0
  const up = (cat['0_1'] || 0) + (cat['1_3'] || 0) + (cat['3_5'] || 0) + (cat.ge_5 || 0)
  const t = total || 1
  return {
    down, flat, up,
    downPct: Math.round(down / t * 100),
    flatPct: Math.round(flat / t * 100),
    upPct: Math.round(up / t * 100),
  }
}

const stockSummary = computed(() => breadth.value
  ? breadthSummary(breadth.value.stocks, breadth.value.total_stocks) : null)
const etfSummary = computed(() => breadth.value
  ? breadthSummary(breadth.value.etfs, breadth.value.total_etfs) : null)

const { loading, loadError, load, refresh } = useMarketSection('大盘概览', async (force) => {
  overview.value = sectionData(await getMarketOverview(force))
  if (overview.value?.trade_date_warning && !overview.value.dated) {
    const warning = overview.value.trade_date_warning
    overview.value = null
    throw new Error(warning)
  }
  if (overview.value?.dated && !breadth.value) return '缺少同日涨跌分布'
})

defineExpose({ load, refresh })

function goToStock(code: string) {
  router.push(`/stock/${code}`)
}
</script>

<template>
  <!-- ── 大盘指数 + 涨跌分布 ── -->
  <Card title="大盘概览" class="overview-card">
    <template #extra>
      <StaleBadge :stale="overview?.stale" :as-of="overview?.as_of" :date-basis="overview?.date_basis" />
      <span v-if="overview?.timestamp" class="overview-ts">生成 {{ overview.timestamp }}</span>
      <button class="card-refresh-btn" @click="refresh" :disabled="loading">
        <span v-if="loading">刷新中</span>
        <span v-else>刷新</span>
      </button>
    </template>
    <!-- 三态统一（P2-5）：数据为 null 时展示空态文案而非空白 -->
    <SectionState
      :error="loadError"
      :loading="loading"
      :empty="!overview"
      empty-text="暂无大盘概览数据"
      loading-text="加载中..."
    >
      <div v-if="overview" class="overview-body data-layer">
      <div class="market-basis">
        <span>{{ overview.dated ? '行情日 ' + overview.dated.as_of : '行情日未核实' }}</span>
        <span v-if="overview.universe">{{ overview.universe }}</span>
        <span v-if="exclusions">{{ exclusions }}</span>
      </div>
      <p v-if="overview.sample_warning" class="sample-warning" role="status">{{ overview.sample_warning }}</p>
      <div v-if="snapshot?.indices.length" class="index-row">
        <button
          v-for="idx in snapshot.indices"
          :key="idx.code"
          class="index-card"
          @click="goToStock(idx.code)"
        >
          <span class="idx-name">{{ idx.name }}</span>
          <span class="idx-price" :class="idx.change > 0 ? 'up' : idx.change < 0 ? 'down' : ''">
            {{ idx.last_price.toFixed(2) }}
          </span>
          <span class="idx-change-row" :class="idx.change > 0 ? 'up' : idx.change < 0 ? 'down' : ''">
            <span>{{ idx.change > 0 ? '+' : '' }}{{ idx.change.toFixed(2) }}</span>
            <span class="idx-pct">{{ idx.change > 0 ? '+' : '' }}{{ idx.change_pct.toFixed(2) }}%</span>
          </span>
        </button>
      </div>
      <div v-if="!breadth" role="alert">缺少同日涨跌分布，无法统计上涨和下跌家数。</div>
      <div v-else class="breadth-row">
        <div class="breadth-col">
          <div class="breadth-title">个股（{{ breadth.total_stocks }}）<span>涨跌幅区间（%）</span></div>
          <div class="histogram">
            <div v-for="bar in stockBars" :key="bar.key" class="hist-bar">
              <span class="bar-val">{{ bar.count }}</span>
              <div class="bar-fill" :class="bar.color" :style="{height: bar.pct + '%'}"></div>
              <span class="bar-label-x">{{ bar.label }}</span>
            </div>
          </div>
          <!-- 涨跌汇总条 -->
          <div v-if="stockSummary" class="breadth-bar">
            <span class="down">跌 {{ stockSummary.down }}（{{ stockSummary.downPct }}%）</span>
            <span>平 {{ stockSummary.flat }}</span>
            <span class="up">涨 {{ stockSummary.up }}（{{ stockSummary.upPct }}%）</span>
          </div>
        </div>
        <div class="breadth-divider"></div>
        <div class="breadth-col">
          <div class="breadth-title">ETF（{{ breadth.total_etfs }}）<span>涨跌幅区间（%）</span></div>
          <div class="histogram">
            <div v-for="bar in etfBars" :key="bar.key" class="hist-bar">
              <span class="bar-val">{{ bar.count }}</span>
              <div class="bar-fill" :class="bar.color" :style="{height: bar.pct + '%'}"></div>
              <span class="bar-label-x">{{ bar.label }}</span>
            </div>
          </div>
          <!-- 涨跌汇总条 -->
          <div v-if="etfSummary" class="breadth-bar">
            <span class="down">跌 {{ etfSummary.down }}（{{ etfSummary.downPct }}%）</span>
            <span>平 {{ etfSummary.flat }}</span>
            <span class="up">涨 {{ etfSummary.up }}（{{ etfSummary.upPct }}%）</span>
          </div>
        </div>
      </div>
      </div>
    </SectionState>
  </Card>
</template>

<style scoped>
/* ── 大盘概览 ── */
.overview-card {
  font-size: 13px;
}

.overview-ts {
  font-size: 11px;
  color: var(--color-text-secondary);
  margin-right: 8px;
}

.overview-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.market-basis, .breadth-title {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  font-size: 12px;
  color: var(--color-text-secondary);
}
.market-basis span:first-child { font-weight: 600; color: var(--color-text); }
.sample-warning {
  margin: 0;
  font-size: 12px;
  color: var(--color-warning);
}
.breadth-title { justify-content: space-between; }
.up { color: var(--color-up); }
.down { color: var(--color-down); }

.index-row {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.index-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  padding: 8px 4px;
  font: inherit;
  color: inherit;
  font-variant-numeric: tabular-nums;
  border: 1px solid transparent;
  background: var(--color-bg);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: background 0.12s;
  flex: 1;
  min-width: 108px;
}

.index-card:hover {
  background: var(--color-hover);
}

.idx-name {
  font-size: 11px;
  color: var(--color-text-secondary);
  font-weight: 500;
}

.idx-price {
  font-size: 18px;
  font-weight: 700;
  line-height: 1.2;
}

.idx-change-row {
  font-size: 12px;
  font-weight: 500;
  display: flex;
  align-items: center;
  gap: 6px;
}

.idx-pct {
  font-size: 11px;
  opacity: 0.85;
}

/* ── 涨跌分布横向排列 ── */
.breadth-row {
  display: flex;
  gap: 16px;
}

.breadth-col {
  flex: 1;
  min-width: 0;
}

.breadth-divider {
  width: 1px;
  background: var(--color-border);
  align-self: stretch;
  margin: 0 4px;
}

.breadth-title {
  font-weight: 600;
  margin-bottom: 4px;
}

/* ── 柱状图 ── */
.histogram {
  display: flex;
  align-items: flex-end;
  gap: 3px;
  height: 72px;
  padding-top: 14px;
  position: relative;
}

.hist-bar {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  height: 100%;
  min-width: 0;
  position: relative;
}

.bar-val {
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  margin-bottom: 2px;
  color: var(--color-text);
}

.bar-fill {
  width: 70%;
  border-radius: 3px 3px 0 0;
  transition: height 0.4s ease;
  min-height: 0;
  flex-shrink: 0;
}

.bar-fill.bar-green { background: #27ae60; }
.bar-fill.bar-gray { background: #bdc3c7; }
.bar-fill.bar-red { background: #e74c3c; }

.bar-label-x {
  position: absolute;
  bottom: -14px;
  font-size: 10px;
  color: var(--color-text-secondary);
  white-space: nowrap;
  text-align: center;
}

.breadth-bar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 2px;
  margin-top: 22px;
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
@container (max-width: 720px) {
  .breadth-row { flex-direction: column; }
  .breadth-divider { height: 1px; width: auto; }
  .index-card { flex: 1 1 30%; }
}
@container (max-width: 430px) {
  .index-row { display: grid; gap: 3px; }
  .index-card { display: grid; grid-template-columns: 1fr 1fr 1.45fr; text-align: right; }
  .idx-name { text-align: left; }
  .idx-price { font-size: 14px; }
  .idx-change-row { justify-content: flex-end; flex-wrap: wrap; gap: 3px; }
  .bar-label-x { font-size: 9px; }
  .histogram { gap: 1px; }
  .bar-val { font-size: 10px; }
}

/* ── 刷新按钮 ── */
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
