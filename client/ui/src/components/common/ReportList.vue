<script setup lang="ts">
/**
 * 研报列表组件
 * - 评级分布柱状图（买入/增持/中性/减持/卖出 机构数 + 比例）
 * - 一致预期卡片（当年/次年 EPS + 净利润预测）
 * - 评级行：机构 + 评级彩色标签 + 报告摘要 + 发布日期，点击跳转 PDF
 */
import { computed } from 'vue'
import { useMarketStore } from '@/stores/market'
import Spinner from './Spinner.vue'
// 分页统一走 common/Pagination（P2-5：与 NewsList 的逐行重复已消除）
import Pagination from './Pagination.vue'

const store = useMarketStore()
const PAGE_SIZE = 10

const consensusItems = computed(() => store.reportItems.filter(i => i.source_file === 'ths_consensus'))
const ratingItems = computed(() => store.reportItems.filter(i => i.source_file === 'eastmoney'))
const loading = computed(() => store.reportLoading && store.reportItems.length === 0)

/** 评级 → 颜色类 */
function ratingClass(rating: string | null): string {
  const r = rating || ''
  if (r.includes('买入')) return 'tag-buy'
  if (r.includes('增持')) return 'tag-add'
  if (r.includes('中性')) return 'tag-neutral'
  if (r.includes('减持')) return 'tag-sell'
  if (r.includes('卖出')) return 'tag-sell'
  return 'tag-neutral'
}

/** 评级分布：后端全量统计（不随分页变化），展示机构数 + 占比 */
const ratingDist = computed(() => {
  return store.reportRatingDist.map(d => ({
    label: d.label,
    count: d.count,
    pct: d.pct,
    cls: d.label === '买入' ? '#e74c3c'
      : d.label === '增持' ? '#f39c12'
      : d.label === '中性' ? '#999'
      : '#27ae60',
  }))
})

// 分页
function goPage(page: number) {
  store.switchReportPage(page)
}

function fmtEps(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '--'
  return v.toFixed(2) + ' 元'
}

function fmtProfit(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '--'
  return v.toFixed(1) + ' 亿'
}

function openReport(url: string | null | undefined) {
  if (!url) return
  try {
    const target = new URL(url)
    if (target.protocol === 'https:' || target.protocol === 'http:') {
      window.open(target.href, '_blank', 'noopener,noreferrer')
    }
  } catch {
    // 如果原文地址不可用，本地研报条目仍可阅读。
  }
}
</script>

<template>
  <div class="report-list">
    <Spinner v-if="loading" text="加载研报..." />

    <div v-else-if="store.reportError && !store.reportItems.length" class="report-empty" role="alert">
      {{ store.reportError }}
      <button type="button" class="report-retry" @click="store.fetchReport(store.code, 1)">重试</button>
    </div>
    <div v-else-if="store.reportTotal === 0 && !store.reportLoading && !store.reportCollecting" class="report-empty">
      暂无研报数据
    </div>
    <div v-else-if="store.reportTotal === 0 && store.reportCollecting" class="report-empty">
      正在采集研报，请稍候...
    </div>

    <div v-else class="report-items">
      <p v-if="store.reportError" class="report-issue" role="alert">
        {{ store.reportError }}
        <button type="button" class="report-retry" @click="store.fetchReport(store.code, store.reportPage)">重试</button>
      </p>
      <!-- 评级分布柱状图 -->
      <div v-if="ratingDist.length" class="report-dist">
        <div class="report-dist-title">机构评级分布</div>
        <div class="report-dist-bars">
          <div v-for="d in ratingDist" :key="d.label" class="rd-row" :title="`${d.label} ${d.count} 家，占 ${d.pct}%`">
            <span class="rd-label">{{ d.label }}</span>
            <div class="rd-track">
              <div class="rd-bar" :style="{ width: Math.max(d.pct, d.count ? 4 : 0) + '%', background: d.cls }"></div>
            </div>
            <span class="rd-count">{{ d.count }}家</span>
            <span class="rd-pct">{{ d.pct }}%</span>
          </div>
        </div>
      </div>

      <!-- 一致预期 -->
      <div v-for="item in consensusItems" :key="item.broker + item.report_date" class="report-consensus">
        <div class="report-consensus-title">盈利预测一致预期</div>
        <div class="report-consensus-grid">
          <div class="rc-cell">
            <span class="rc-label">当年EPS</span>
            <span class="rc-value">{{ fmtEps(item.eps_forecast_current) }}</span>
          </div>
          <div class="rc-cell">
            <span class="rc-label">次年EPS</span>
            <span class="rc-value">{{ fmtEps(item.eps_forecast_next) }}</span>
          </div>
          <div class="rc-cell">
            <span class="rc-label">净利润预测</span>
            <span class="rc-value">{{ fmtProfit(item.revenue_forecast) }}</span>
          </div>
          <div class="rc-cell">
            <span class="rc-label">预测年度</span>
            <span class="rc-value">{{ item.report_date?.slice(0, 4) }}</span>
          </div>
        </div>
      </div>

      <!-- 评级列表 -->
      <div
        v-for="item in ratingItems"
        :key="item.broker + item.report_date"
        class="report-item"
        :class="{ clickable: !!item.url }"
        @click="openReport(item.url)"
      >
        <div class="report-title-row">
          <span class="report-rating" :class="ratingClass(item.rating)">{{ item.rating || '--' }}</span>
          <span class="report-broker">{{ item.broker }}</span>
          <span class="report-date">{{ item.report_date }}</span>
        </div>
        <div v-if="item.title" class="report-summary">
          {{ item.title }}
          <span v-if="item.url" class="report-open">打开报告</span>
        </div>
      </div>

      <!-- 分页（每页 10 条） -->
      <Pagination
        :page="store.reportPage"
        :total="store.reportTotal"
        :page-size="PAGE_SIZE"
        @change="goPage"
      >
        <template #extra>
          <span class="page-total">共 {{ store.reportTotal }} 条</span>
        </template>
      </Pagination>
    </div>
  </div>
</template>

<style scoped>
.report-list {
  font-size: 13px;
}
.report-issue { color: var(--color-danger); font-size: var(--text-sm); }
.report-retry { margin-inline: 6px; color: var(--color-primary); cursor: pointer; }
.report-empty {
  text-align: center;
  padding: 40px 20px;
  color: var(--color-text-muted);
  font-size: 13px;
}
.report-items {
  display: flex;
  flex-direction: column;
}

/* ── 评级分布柱状图 ── */
.report-dist {
  padding: 10px 0 12px;
  border-bottom: 1px solid var(--color-border-light);
  margin-bottom: 4px;
}
.report-dist-title {
  font-size: 11px;
  color: var(--color-text-muted);
  margin-bottom: 8px;
}
.report-dist-bars {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.rd-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.rd-label {
  width: 32px;
  font-size: 11px;
  color: var(--color-text-secondary);
  flex-shrink: 0;
}
.rd-track {
  flex: 1;
  height: 14px;
  background: var(--color-surface-hover);
  border-radius: 3px;
  overflow: hidden;
}
.rd-bar {
  height: 100%;
  border-radius: 3px;
  transition: width 0.3s;
}
.rd-count {
  width: 40px;
  font-size: 11px;
  color: var(--color-text-secondary);
  text-align: right;
  flex-shrink: 0;
}
.rd-pct {
  width: 36px;
  font-size: 11px;
  color: var(--color-text-muted);
  text-align: right;
  flex-shrink: 0;
}

/* ── 一致预期 ── */
.report-consensus {
  padding: 10px 0;
  border-bottom: 1px solid var(--color-border-light);
}
.report-consensus-title {
  font-size: 11px;
  color: var(--color-text-muted);
  margin-bottom: 6px;
}
.report-consensus-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 6px 12px;
}
.rc-cell {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
}
.rc-label {
  font-size: 11px;
  color: var(--color-text-secondary);
}
.rc-value {
  font-weight: 600;
  color: var(--color-text);
}

/* ── 评级行 ── */
.report-item {
  padding: 8px 0;
  border-bottom: 1px solid var(--color-border-light);
  transition: background var(--transition-fast);
}
.report-item.clickable {
  cursor: pointer;
}
.report-item.clickable:hover {
  background: var(--color-surface-hover);
}
.report-item:last-child {
  border-bottom: none;
}
.report-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.report-rating {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 3px;
  font-weight: 600;
  line-height: 1.6;
  flex-shrink: 0;
}
.tag-buy { background: var(--color-up-bg, rgba(231, 76, 60, 0.12)); color: var(--color-up, #e74c3c); }
.tag-add { background: rgba(243, 156, 18, 0.14); color: #f39c12; }
.tag-neutral { background: var(--color-surface-hover); color: var(--color-text-muted); }
.tag-sell { background: var(--color-down-bg, rgba(39, 174, 96, 0.12)); color: var(--color-down, #27ae60); }
.report-broker {
  flex: 1;
  color: var(--color-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.report-date {
  font-size: 11px;
  color: var(--color-text-muted);
  flex-shrink: 0;
}
.report-summary {
  margin-top: 4px;
  font-size: 12px;
  color: var(--color-text-secondary);
  display: flex;
  align-items: center;
  gap: 8px;
  padding-left: 38px;
}
.report-open {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--color-primary, #3498db);
}

/* ── 分页附加信息（分页按钮样式在 Pagination.vue 内） ── */
.page-total {
  font-size: 11px;
  color: var(--color-text-muted);
  margin-left: 6px;
}

</style>
