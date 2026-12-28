<script setup lang="ts">
defineOptions({ name: 'SentimentSection' })
/**
 * 市场情绪仪表盘 — 综合分 + 指标卡片 + 板块情绪 TOP（MarketPage 子区块，§12.3）
 * 数据自持：拉取 /market/sentiment + /market/sentiment/history + /market/sentiment/sectors，
 * 向父页面暴露 load(refresh) 由页面统一编排加载。
 */
import { ref, computed } from 'vue'
import { getMarketSentiment, getSectorSentiment, getSentimentHistory } from '@/api/market'
import { sectionData, useMarketSection } from './useMarketSection'
import Card from '@/components/common/Card.vue'
import SectionState from '@/components/common/SectionState.vue'
import StaleBadge from '@/components/common/StaleBadge.vue'
import MiniSparkline from '@/components/chart/MiniSparkline.vue'
import { marketExclusions } from '@/utils/marketSource'
import type { MarketSentiment, SectorSentiment, SentimentHistoryItem } from '@/types'


// ── 市场情绪（§12.3） ──
const sentiment = ref<MarketSentiment | null>(null)
const sectorSentiment = ref<SectorSentiment[]>([])
const sentimentHistory = ref<SentimentHistoryItem[]>([])
const sectorSentimentDirection = ref<'top' | 'bottom'>('top')

const historyError = ref('')
const sectorError = ref('')
const sectorDate = ref('')
const sectorLoading = ref(false)
let sectorVersion = 0

async function loadSectorSentiment() {
  const version = ++sectorVersion
  sectorLoading.value = true
  sectorError.value = ''
  sectorDate.value = ''
  sectorSentiment.value = []
  try {
    const r = await getSectorSentiment(10, sectorSentimentDirection.value)
    if (version !== sectorVersion) return
    sectorSentiment.value = sectionData(r) ?? []
    sectorDate.value = r.as_of || ''
  } catch (e: any) {
    if (version === sectorVersion) sectorError.value = '板块情绪读取失败，' + e.message
  } finally {
    if (version === sectorVersion) sectorLoading.value = false
  }
}

function switchSectorDirection(dir: 'top' | 'bottom') {
  if (dir === sectorSentimentDirection.value && !sectorError.value) return
  sectorSentimentDirection.value = dir
  void loadSectorSentiment()
}

const { loading, loadError, load, refresh } = useMarketSection('市场情绪', async (force) => {
  historyError.value = ''
  sentimentHistory.value = []
  const [main, history] = await Promise.allSettled([getMarketSentiment(force), getSentimentHistory(30)])
  if (main.status === 'rejected') throw main.reason
  sentiment.value = sectionData(main.value)
  if (!sentiment.value) return
  try {
    if (history.status === 'rejected') throw history.reason
    sentimentHistory.value = sectionData(history.value) ?? []
  } catch (e: any) {
    historyError.value = '情绪走势读取失败，' + e.message
  }
  await loadSectorSentiment()
  return historyError.value || sectorError.value
})

const quoteDates = computed(() => {
  const s = sentiment.value
  if (s?.trade_date) return '行情日 ' + s.trade_date
  if (!s?.as_of || s.date_basis === 'snapshot_saved') return '行情日未核实'
  const first = s.as_of.slice(0, 10)
  const last = s.latest_as_of?.slice(0, 10)
  return last && first !== last ? `含多日行情 ${first} 至 ${last}` : `行情日 ${first}`
})

defineExpose({ load, refresh })

// 快照可能来自更早交易日，曲线不能混入快照之后的记录。
const plottedHistory = computed(() => {
  const current = sentiment.value
  const cutoff = current?.latest_as_of?.replace('T', ' ').slice(0, 19)
    || (current?.trade_date ? current.trade_date + ' 23:59:59' : '')
  return sentimentHistory.value.filter(item => !cutoff || item.recorded_at <= cutoff)
})
const sentimentCurve = computed(() => plottedHistory.value.map(h => h.composite_score).reverse())
const curveEnd = computed(() => plottedHistory.value[0]?.recorded_at?.slice(5, 16))

const SENTIMENT_LABELS: Record<string, string> = {
  up_down_ratio: '上涨占比',
  up_down_count_ratio: '涨跌家数比',
  volume_change: '成交额变化',
  limit_up_down_ratio: '涨跌停比',
}

const sentimentMetrics = computed(() => {
  const ind = sentiment.value?.indicators
  if (!ind) return []
  return Object.entries(ind)
    .filter(([k]) => SENTIMENT_LABELS[k])
    .map(([k, v]) => ({
      key: k,
      label: SENTIMENT_LABELS[k],
      value: v.value == null ? '--'
        : k === 'volume_change' || k === 'up_down_ratio' ? Math.round(v.value * 100) + '%' : v.value,
      signal: v.signal as string | null,
      score: v.score as number | null,
    }))
})

function trendClass(trend: string): string {
  if (trend === '上升') return 'trend-up'
  if (trend === '下降') return 'trend-down'
  return 'trend-flat'
}

function scoreClass(score: number | null): string {
  if (score == null) return ''
  if (score >= 60) return 'up'
  if (score < 40) return 'down'
  return ''
}

const LABEL_CLASS_MAP: Record<string, string> = {
  恐慌: 'panic',
  低迷: 'sluggish',
  正常: 'normal',
  活跃: 'active',
  狂热: 'frenzy',
}

function labelClass(label: string): string {
  return LABEL_CLASS_MAP[label] || 'normal'
}

function formatVolume(v: number | null | undefined) {
  if (v == null) return '--'
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿'
  if (v >= 1e4) return (v / 1e4).toFixed(0) + '万'
  return v.toString()
}
</script>

<template>
  <!-- ── 市场情绪仪表盘（§12.3） ── -->
  <Card title="市场情绪" class="sentiment-card">
    <template #extra>
      <StaleBadge :stale="sentiment?.stale" :as-of="sentiment?.as_of" :date-basis="sentiment?.date_basis" />
      <span v-if="sentiment?.timestamp" class="sentiment-ts">生成 {{ sentiment.timestamp }}</span>
      <button class="card-refresh-btn" @click="refresh" :disabled="loading">
        <span v-if="loading">刷新中</span>
        <span v-else>刷新</span>
      </button>
    </template>

    <!-- 三态统一（P2-5）：数据为 null 时展示空态文案而非空白 -->
    <SectionState
      :error="loadError"
      :loading="loading"
      :empty="!sentiment"
      empty-text="暂无市场情绪数据"
      loading-text="扫描全市场计算情绪指标..."
    >
    <div v-if="sentiment" class="sentiment-body">
      <div class="sentiment-main">
      <div class="quote-dates">
        <span>{{ quoteDates }}</span>
        <span v-if="sentiment.sample_count">{{ sentiment.universe }} {{ sentiment.sample_count }} 只</span>
        <span v-if="sentiment.excluded_count">{{ marketExclusions(sentiment) }}</span>
      </div>
      <!-- 综合分 + 标签 + 走势 -->
      <div class="sentiment-hero">
        <div v-if="sentiment.composite_score != null" class="gauge-wrap">
          <div class="gauge-ring" :style="{ '--score': sentiment.composite_score }">
            <span class="gauge-value">{{ sentiment.composite_score }}</span>
            <span class="gauge-label">综合分</span>
          </div>
        </div>
        <div class="hero-info">
          <div class="hero-labels">
            <span class="label-chip" :class="'chip-' + labelClass(sentiment.composite_label)">{{ sentiment.composite_label }}</span>
            <span v-if="sentiment.trend" class="trend-chip" title="与同一交易日更早窗口的记录比较" :class="trendClass(sentiment.trend)">{{ sentiment.trend }}</span>
          </div>
          <div class="hero-metrics">
            <div class="hero-metric">
              <span class="hm-label">样本成交额</span>
              <span class="hm-value">{{ formatVolume(sentiment.total_amount) }}</span>
            </div>
            <div v-if="!sentiment.indicators?.up_down_ratio" class="hero-metric">
              <span class="hm-label">上涨占比</span>
              <span class="hm-value">{{ sentiment.market_breadth == null ? '--' : Math.round(sentiment.market_breadth * 100) + '%' }}</span>
            </div>
          </div>
          <div v-if="historyError" class="senti-error" role="alert">{{ historyError }}</div>
          <div v-else-if="sentimentCurve.length > 1" class="sentiment-curve">
            <MiniSparkline :prices="sentimentCurve" :width="260" :height="34" />
            <span class="curve-label">近 30 天盘中记录 · 截至 {{ curveEnd }}</span>
          </div>
        </div>
      </div>

      <!-- 指标卡片 -->
      <div class="sentiment-grid">
        <div v-for="m in sentimentMetrics" :key="m.key" class="senti-cell">
          <span class="sc-label">{{ m.label }}</span>
          <span class="sc-value" :class="scoreClass(m.score)">{{ m.value ?? '--' }}</span>
          <span class="sc-signal">{{ m.signal || '--' }}</span>
          <div class="sc-bar">
            <div class="sc-fill" :style="{ width: (m.score ?? 0) + '%' }"></div>
          </div>
        </div>
      </div>
      <div v-if="sentiment.amount_missing || sentiment.volume_warning || sentiment.history_warning" class="data-note">
        <span v-if="sentiment.history_warning">{{ sentiment.history_warning }}</span>
        <span v-if="sentiment.amount_missing">缺少 {{ sentiment.amount_missing }} 只成交额，无法汇总。</span>
        <span v-if="sentiment.volume_warning">成交额变化未计分。{{ sentiment.volume_warning }}</span>
      </div>
      </div>

      <!-- 板块情绪（右侧纵向） -->
      <div class="sector-sentiment">
        <div v-if="sectorDate" class="quote-dates">板块行情日 {{ sectorDate }}</div>
        <div class="ss-tabs">
          <button
            class="ss-tab"
            :class="{ active: sectorSentimentDirection === 'top' }"
            @click="switchSectorDirection('top')"
          >情绪最强</button>
          <button
            class="ss-tab"
            :class="{ active: sectorSentimentDirection === 'bottom' }"
            @click="switchSectorDirection('bottom')"
          >情绪最弱</button>
        </div>
        <div v-if="sectorError" class="senti-error" role="alert">{{ sectorError }}</div>
        <div v-else-if="sectorLoading" role="status">读取板块情绪中</div>
        <div v-else-if="!sectorSentiment.length" role="status">暂无板块情绪数据</div>
        <div v-else class="ss-list">
          <div v-for="(s, i) in sectorSentiment" :key="s.name" class="ss-item">
            <span class="ss-rank">{{ i + 1 }}</span>
            <span class="ss-name" :title="s.name">{{ s.name }}</span>
            <span class="ss-label" :class="'chip-' + labelClass(s.label)">{{ s.label }}</span>
            <span class="ss-score">{{ s.score }}</span>
            <div class="ss-bar">
              <div class="ss-fill" :style="{ width: s.score + '%' }"></div>
            </div>
          </div>
        </div>
      </div>
    </div>
    </SectionState>
  </Card>
</template>

<style scoped>
.sentiment-card {
  font-size: 13px;
}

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

/* ── 涨跌共用 ── */
.up { color: var(--color-up); }
.down { color: var(--color-down); }

.sentiment-body {
  display: flex;
  gap: 20px;
  align-items: flex-start;
}

.sentiment-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.sentiment-hero {
  display: flex;
  gap: 20px;
  align-items: center;
  flex-wrap: wrap;
}

.gauge-wrap {
  flex-shrink: 0;
}

.gauge-ring {
  width: 108px;
  height: 108px;
  border-radius: 50%;
  background: conic-gradient(var(--color-primary) calc(var(--score) * 1%), var(--color-border) 0);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  position: relative;
}

.gauge-ring::before {
  content: '';
  position: absolute;
  inset: 10px;
  border-radius: 50%;
  background: var(--color-bg);
}

.gauge-value {
  position: relative;
  z-index: 1;
  font-size: 28px;
  font-weight: 800;
  line-height: 1.1;
}

.gauge-label {
  position: relative;
  z-index: 1;
  font-size: 11px;
  color: var(--color-text-secondary);
}

.hero-info {
  flex: 1;
  min-width: 220px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.hero-labels {
  display: flex;
  gap: 8px;
  align-items: center;
}

.label-chip,
.trend-chip {
  display: inline-block;
  padding: 3px 12px;
  border-radius: 12px;
  font-size: 12px;
  font-weight: 600;
}

.chip-panic { background: rgba(39, 174, 96, 0.18); color: var(--color-down); }
.chip-sluggish { background: rgba(46, 204, 113, 0.15); color: var(--color-down); }
.chip-normal { background: rgba(149, 165, 166, 0.18); color: var(--color-text-secondary); }
.chip-active { background: rgba(231, 76, 60, 0.15); color: var(--color-up); }
.chip-frenzy { background: rgba(231, 76, 60, 0.3); color: var(--color-up); }

.trend-chip.trend-up { background: rgba(231, 76, 60, 0.12); color: var(--color-up); }
.trend-chip.trend-down { background: rgba(46, 204, 113, 0.12); color: var(--color-down); }
.trend-chip.trend-flat { background: rgba(149, 165, 166, 0.12); color: var(--color-text-secondary); }

.hero-metrics {
  display: flex;
  gap: 24px;
}

.hero-metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.hm-label {
  font-size: 11px;
  color: var(--color-text-secondary);
}

.hm-value {
  font-size: 16px;
  font-weight: 700;
}

.sentiment-curve {
  display: flex;
  align-items: flex-start;
  flex-direction: column;
  gap: 3px;
}

.curve-label {
  font-size: 12px;
  color: var(--color-text-secondary);
}

/* 指标卡片网格 */
.sentiment-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}

.senti-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  background: var(--color-bg);
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
}

.sc-label {
  font-size: 11px;
  color: var(--color-text-secondary);
}

.sc-value {
  font-size: 18px;
  font-weight: 700;
}

.sc-signal {
  font-size: 11px;
  color: var(--color-text-secondary);
  height: 14px;
}

.sc-bar,
.ss-bar {
  width: 100%;
  height: 5px;
  border-radius: 3px;
  background: var(--color-border);
  overflow: hidden;
}

.sc-fill,
.ss-fill {
  height: 100%;
  border-radius: 3px;
  background: var(--color-primary);
  transition: width 0.3s;
}

/* 板块情绪 TOP（右侧纵向列表） */
.sector-sentiment {
  width: 300px;
  flex-shrink: 0;
  border-left: 1px solid var(--color-border);
  padding-left: 16px;
}

.ss-tabs {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--color-border);
  margin-bottom: 8px;
}

.ss-tab {
  padding: 4px 12px;
  border: none;
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  transition: all 0.15s;
}

.ss-tab:hover {
  color: var(--color-text);
}

.ss-tab.active {
  color: var(--color-primary);
  border-bottom-color: var(--color-primary);
  font-weight: 600;
}

.ss-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ss-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border-radius: var(--radius-md);
  transition: background 0.1s;
}

.ss-item:hover {
  background: var(--color-hover);
}

.ss-rank {
  font-size: 12px;
  color: var(--color-text-secondary);
  width: 18px;
  text-align: center;
}

.ss-name {
  flex: 1;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ss-label {
  font-size: 10px;
  padding: 2px 8px;
  border-radius: 10px;
}

.ss-score {
  font-size: 13px;
  font-weight: 700;
  width: 34px;
  text-align: right;
}

.ss-bar {
  width: 60px;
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

.senti-error { color: var(--color-danger); overflow-wrap: anywhere; }
.quote-dates, .data-note { display: flex; flex-wrap: wrap; gap: 4px 12px; font-size: 12px; color: var(--color-text-secondary); }
.data-note { color: var(--color-warning); }
.sentiment-curve :deep(svg), .sentiment-curve :deep(canvas) { max-width: 100%; }

@container (max-width: 860px) {
  .sentiment-body { flex-direction: column; align-items: stretch; }
  .sector-sentiment { width: auto; padding: 0; border: 0; }
  .ss-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 266px), 1fr)); }
  .ss-bar { width: 40px; }
}
@container (max-width: 510px) {
  .sentiment-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .sentiment-hero { gap: 12px; }
  .hero-info { min-width: 0; }
  .hero-labels, .hero-metrics, .sentiment-curve { flex-wrap: wrap; }
  .gauge-ring { width: 84px; height: 84px; }
  .gauge-value { font-size: 20px; }
  .ss-item { padding-inline: 2px; gap: 5px; }
}
</style>
