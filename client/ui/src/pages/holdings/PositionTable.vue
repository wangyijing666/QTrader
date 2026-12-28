<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { get5DayIntraday, getIntradayByDate, getKline } from '@/api/market'
import { PERIOD_COUNT, PERIOD_MAP } from '@/stores/market'
import Card from '@/components/common/Card.vue'
import IntradayChart from '@/components/chart/IntradayChart.vue'
import OpeningAuctionChart from '@/components/chart/OpeningAuctionChart.vue'
import KlineChart from '@/components/chart/KlineChart.vue'
import FiveDayChart from '@/components/chart/FiveDayChart.vue'
import type { FiveDayData, HoldingRow, IntradayData, KlineData } from '@/types'

const props = defineProps<{
  positions: HoldingRow[]
  holdingCount: number
  closedCount: number
  tradeDate?: string
  readAt?: string
  positionsOk: boolean
}>()

const emit = defineEmits<{
  'go-to-stock': [code: string]
  'quick-sell': [code: string, name: string]
}>()

const expandedCode = ref<string | null>(null)
const openedDate = ref('')
const detail = computed(() => props.positions.find(row => row.stock_code === expandedCode.value))
type ChartMode = 'intraday' | '5day' | 'kline' | 'week' | 'month' | 'quarter' | 'year'
type HoldingChart =
  | { mode: 'intraday'; data: IntradayData }
  | { mode: '5day'; data: FiveDayData }
  | { mode: Exclude<ChartMode, 'intraday' | '5day'>; data: KlineData }
const chartTabs: { mode: ChartMode; label: string }[] = [
  { mode: 'intraday', label: '分时' }, { mode: '5day', label: '5日' }, { mode: 'kline', label: '日线' },
  { mode: 'week', label: '周线' }, { mode: 'month', label: '月线' }, { mode: 'quarter', label: '季线' },
  { mode: 'year', label: '年线' },
]
const chartMode = ref<ChartMode>('intraday')
const chartLabel = computed(() => chartTabs.find(tab => tab.mode === chartMode.value)!.label)
const chart = ref<HoldingChart | null>(null)
const chartState = ref<'loading' | 'unavailable' | 'ready'>('loading')
const chartMessage = computed(() => {
  const label = chartMode.value === 'intraday' ? '当日分时' : chartLabel.value
  return chartState.value === 'loading' ? `正在读取${label}…` : `${label}数据不可用`
})

function navigateChartTabs(event: KeyboardEvent): void {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  const tabs = [...(event.currentTarget as HTMLElement).querySelectorAll<HTMLButtonElement>('[role="tab"]')]
  const index = tabs.indexOf(event.target as HTMLButtonElement)
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 :
    (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
  tabs[next].focus()
}

watch(() => props.tradeDate, () => { expandedCode.value = null })
watch(() => [props.tradeDate, props.positions.find(row => row.is_closed)?.stock_code] as const, ([day, code]) => {
  if (day && code && openedDate.value !== day && !expandedCode.value) {
    openedDate.value = day
    expandedCode.value = code
  }
}, { immediate: true })

watch(() => [detail.value?.stock_code, props.tradeDate, chartMode.value] as const, async ([code, day, mode], previous, onCleanup) => {
  if (code !== previous?.[0] || day !== previous?.[1] || mode !== previous?.[2]) chart.value = null
  if (!code || !day) return
  chartState.value = 'loading'
  let current = true
  onCleanup(() => { current = false })
  try {
    let next: HoldingChart | null = null
    if (mode === 'intraday') {
      const response = await getIntradayByDate(code, day)
      if (response.code === 200 && response.data?.code === code
          && response.data.trade_date?.replace(/-/g, '') === day.replace(/-/g, '') && response.data.prices?.length) {
        next = { mode, data: response.data }
      }
    } else if (mode === '5day') {
      const response = await get5DayIntraday(code)
      if (response.code === 200 && response.data?.code === code
          && response.data.days?.some(item => item.prices?.some(price => price != null))) {
        next = { mode, data: response.data }
      }
    } else {
      const response = await getKline(code, PERIOD_COUNT[mode], PERIOD_MAP[mode])
      if (response.code === 200 && response.data?.code === code && response.data.period === PERIOD_MAP[mode]
          && response.data.dates?.length && response.data.close?.length) {
        next = { mode, data: response.data }
      }
    }
    if (!current) return
    chart.value = next
    chartState.value = next ? 'ready' : 'unavailable'
  } catch {
    if (current) {
      chart.value = null
      chartState.value = 'unavailable'
    }
  }
}, { immediate: true })

const tradeMarks = computed(() => (detail.value?.today_deals ?? []).flatMap(deal =>
  deal.time && (deal.side === '买入' || deal.side === '卖出')
    ? [{ time: deal.time.slice(0, 5), signal: deal.side === '买入' ? 'buy' : 'sell',
        price: deal.price, reason: deal.side + ' ' + format(deal.volume, 0) + ' 股 · ' + format(deal.price, 3) + ' 元' }]
    : [],
))
const singleClosingDeal = computed(() => {
  const row = detail.value
  if (!row?.is_closed || row.today_net_profit == null || !row.today_settlement_fees || row.today_deals.length !== 1) return null
  const deal = row.today_deals[0]
  return deal.side === '卖出' ? deal : null
})

function format(value: number | null | undefined, digits = 2): string {
  return value == null || !Number.isFinite(value) ? '—' :
    value.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function percent(value: number | null | undefined, digits = 2): string {
  return value == null || !Number.isFinite(value) ? '—' : format(value, digits) + '%'
}

function profitClass(value: number | null | undefined): string {
  return value == null || value === 0 ? '' : value < 0 ? 'loss' : 'gain'
}
</script>

<template>
  <Card class="holdings-detail">
    <template #header>
      <span id="holdings-detail-title">持仓明细</span>
      <span v-if="positionsOk" class="table-meta">
        {{ holdingCount }} 只在持<template v-if="closedCount"> · {{ closedCount }} 只当日清仓</template>
      </span>
    </template>
    <template #extra>
      <span v-if="tradeDate" class="table-meta">收益日期 <time :datetime="tradeDate">{{ tradeDate }}</time>
        <template v-if="readAt"> · <time :datetime="readAt">{{ readAt.slice(0, 10) }} {{ readAt.slice(11, 19) }}</time> 读取</template>
      </span>
    </template>

    <p v-if="!positionsOk" class="table-state" role="status">当前持仓数据不可用。</p>
    <p v-else-if="!positions.length" class="table-state" role="status">暂无持仓或今日清仓记录。</p>
    <div v-else class="holdings-scroll" role="region" aria-labelledby="holdings-detail-title" tabindex="0">
      <table class="positions-table" aria-labelledby="holdings-detail-title">
        <thead>
          <tr>
            <th scope="col">证券</th>
            <th scope="col" title="扣除当日已交割成交的实收费用。">当日净盈亏</th>
            <th scope="col" title="按本轮交割成交净额计算，收益率以含费买入支出为基数。">累计净盈亏</th>
            <th scope="col">市值 / 个股仓位</th>
            <th scope="col">持仓 / 可用</th>
            <th scope="col">成本 / 现价</th>
            <th scope="col">持仓盈亏</th>
          </tr>
        </thead>
        <tbody v-for="row in positions" :key="row.stock_code">
          <tr class="stock-row" :class="{ 'is-expanded': expandedCode === row.stock_code }">
            <th scope="row">
              <button type="button" class="stock-toggle"
                :aria-expanded="expandedCode === row.stock_code" :aria-controls="'holding-' + row.stock_code"
                @click="expandedCode = expandedCode === row.stock_code ? null : row.stock_code">
                <i class="chevron" aria-hidden="true"></i>
                <span><strong>{{ row.stock_name || row.stock_code }}</strong><small class="symbol">{{ row.stock_code }}</small></span>
                <span v-if="row.is_closed" class="closed-tag">已清仓</span>
              </button>
            </th>
            <td class="row-daily-profit" :class="profitClass(row.today_net_profit)" :title="row.today_net_profit_reason">
              <strong>{{ format(row.today_net_profit) }}</strong>
              <small>{{ row.today_net_profit_reason || percent(row.today_net_profit_ratio, 3) }}</small>
            </td>
            <td class="row-cumulative-profit" :class="profitClass(row.cumulative_net_profit)" :title="row.cumulative_net_profit_reason">
              <strong>{{ format(row.cumulative_net_profit) }}</strong>
              <small>{{ row.cumulative_net_profit_reason || percent(row.cumulative_net_profit_ratio, 3) }}</small>
            </td>
            <td><strong>{{ format(row.market_value) }}</strong><small>{{ percent(row.position_ratio, 1) }}</small></td>
            <td><strong>{{ format(row.volume, 0) }}</strong><small>{{ format(row.can_use_volume, 0) }}</small></td>
            <td><strong>{{ format(row.avg_price, 3) }}</strong><small>{{ format(row.last_price || null, 3) }}</small></td>
            <td :class="profitClass(row.profit)">
              <strong>{{ format(row.profit) }}</strong><small v-if="row.profit_ratio != null">{{ percent(row.profit_ratio) }}</small>
            </td>
          </tr>
          <tr v-show="expandedCode === row.stock_code" :id="'holding-' + row.stock_code" class="stock-detail">
            <td colspan="7">
              <div v-if="expandedCode === row.stock_code" class="position-detail-layout">
                <section class="stock-chart" :class="{ 'is-multi-period': chartMode !== 'intraday' }"
                  :aria-label="row.stock_name + chartLabel + '走势'" :aria-busy="chartState === 'loading'">
                  <div class="chart-heading">
                    <div class="chart-tabs" role="tablist" aria-label="行情周期" @keydown="navigateChartTabs">
                      <button v-for="tab in chartTabs" :id="'holding-chart-' + row.stock_code + '-' + tab.mode"
                        :key="tab.mode" type="button" role="tab" :data-chart-mode="tab.mode"
                        :aria-selected="chartMode === tab.mode" :tabindex="chartMode === tab.mode ? 0 : -1"
                        @click="chartMode = tab.mode">{{ tab.label }}</button>
                    </div>
                    <span class="chart-refresh-slot">
                      <span v-if="chartState === 'loading'" class="chart-refresh">
                        <progress class="chart-refresh-spinner" :aria-label="chartLabel + '图刷新中'"></progress>
                        刷新中
                      </span>
                    </span>
                  </div>
                  <div role="tabpanel" :aria-labelledby="'holding-chart-' + row.stock_code + '-' + chartMode" tabindex="0">
                    <OpeningAuctionChart v-if="chartMode === 'intraday'" :code="row.stock_code" />
                    <IntradayChart v-if="chart?.mode === 'intraday'" :data="chart.data" :trade-marks="tradeMarks" compact />
                    <FiveDayChart v-else-if="chart?.mode === '5day'" :data="chart.data" compact />
                    <KlineChart v-else-if="chart" :key="chart.mode" :data="chart.data" indicator="ma"
                      :cost-price="row.avg_price ?? undefined" compact />
                    <p v-else class="chart-state" role="status">{{ chartMessage }}</p>
                  </div>
                </section>
                <section class="stock-evidence" :aria-label="row.stock_name + '当日收益详情'">
                  <h3>{{ row.today_deals.length ? '当日成交' : '收益明细' }}</h3>
                  <ul v-if="row.today_deals.length" class="fills-list">
                    <li v-for="(deal, index) in row.today_deals" :key="index">
                      <strong>{{ deal.side }} {{ format(deal.volume, 0) }} 股 · {{ format(deal.price, 3) }} 元</strong>
                      <time v-if="deal.time">{{ deal.time }}</time>
                    </li>
                  </ul>
                  <dl class="stock-totals">
                    <div><dt>昨收</dt><dd>{{ format(row.pre_close, 3) }}</dd></div>
                    <div><dt>当日净盈亏</dt><dd :class="profitClass(row.today_net_profit)">{{ format(row.today_net_profit) }}</dd></div>
                    <template v-if="row.today_settlement_fees">
                      <div><dt :title="row.today_settlement_source">实收费用</dt><dd>{{ format(row.today_settlement_fees.total) }}</dd></div>
                      <div v-if="row.today_settlement_fees.commission != null"><dt>佣金</dt><dd>{{ format(row.today_settlement_fees.commission) }}</dd></div>
                      <div v-if="row.today_settlement_fees.stamp_tax != null"><dt>印花税</dt><dd>{{ format(row.today_settlement_fees.stamp_tax) }}</dd></div>
                      <div v-if="row.today_settlement_fees.transfer_fee != null"><dt>过户费</dt><dd>{{ format(row.today_settlement_fees.transfer_fee) }}</dd></div>
                    </template>
                  </dl>
                  <p v-if="singleClosingDeal" class="closing-formula">
                    （{{ format(singleClosingDeal.price) }} − {{ format(row.pre_close) }}）× {{ format(singleClosingDeal.volume, 0) }}
                    − {{ format(row.today_settlement_fees?.total) }}
                  </p>
                  <div class="stock-actions">
                    <button type="button" @click="emit('go-to-stock', row.stock_code)">完整详情</button>
                    <button v-if="!row.is_closed" type="button" class="btn-sell"
                      @click="emit('quick-sell', row.stock_code, row.stock_name)">卖出提示</button>
                  </div>
                </section>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </Card>
</template>

<style scoped>
.holdings-detail :deep(.card-bd) { padding: var(--space-3) 0 0; }
.holdings-detail :deep(.card-hd) { flex-wrap: wrap; }
.holdings-detail :deep(.hd-extra) { min-width: 0; flex-shrink: 1; }
.table-meta time { white-space: nowrap; }
.table-meta { color: var(--color-text-muted); font-size: var(--text-xs); font-weight: 400; }
.holdings-scroll {
  container-type: inline-size;
  overflow-x: auto;
  border-radius: 0 0 var(--radius-lg) var(--radius-lg);
}
.holdings-scroll:focus-visible { outline-offset: -2px; }
.positions-table {
  border-collapse: separate;
  border-spacing: 0;
  width: 100%;
  min-width: 44rem;
  table-layout: fixed;
  font-variant-numeric: tabular-nums;
}
.positions-table :is(th, td) { padding: 9px 16px; text-align: right; white-space: nowrap; }
.positions-table thead th {
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  font-weight: 600;
  font-size: var(--text-xs);
  border-block: 1px solid var(--color-border);
}
.positions-table thead th:first-child { width: 24%; }
.positions-table th:first-child {
  position: sticky;
  inset-inline-start: 0;
  text-align: left;
  z-index: 1;
}
.stock-row th { background: var(--color-surface); }
.stock-row :is(th, td) { border-bottom: 1px solid var(--color-border-light); font-size: var(--text-sm); }
.stock-row.is-expanded :is(th, td) { background: var(--color-surface-hover); }
.stock-row small { display: block; margin-top: 3px; font-size: var(--text-xs); }
.stock-row :is(.row-daily-profit, .row-cumulative-profit) small { overflow: hidden; text-overflow: ellipsis; }
.stock-row td:not(.loss, .gain) small, .symbol { color: var(--color-text-muted); }
.stock-toggle {
  display: flex;
  align-items: center;
  text-align: left;
  gap: 7px;
  min-height: 34px;
  padding: 0;
  background: none;
  border: 0;
  color: var(--color-text);
  cursor: pointer;
  font: inherit;
}
.stock-toggle:hover strong { color: var(--color-primary-hover); }
.chevron {
  display: block;
  width: 6px;
  height: 6px;
  margin: 0 3px 2px 1px;
  border: solid var(--color-primary);
  border-width: 0 1.5px 1.5px 0;
  transform: rotate(-45deg);
}
.stock-toggle[aria-expanded="true"] .chevron { transform: rotate(45deg); }
.closed-tag {
  color: var(--color-primary-hover);
  background: var(--color-primary-bg);
  border-radius: var(--radius-sm);
  padding: 2px 4px;
  font-size: var(--text-xs);
  font-weight: 500;
}
.loss { color: var(--color-down); }
.gain { color: var(--color-up); }
.stock-detail td { padding: 0; text-align: left; border-bottom: 1px solid var(--color-border); }
.position-detail-layout {
  position: sticky;
  inset-inline-start: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 12.5rem;
  gap: 14px;
  padding: 12px 16px;
  max-inline-size: 100cqi;
}
.stock-chart { min-width: 0; }
.chart-heading { display: flex; align-items: center; gap: 8px; min-height: 32px; margin-bottom: 4px; color: var(--color-text-muted); font-size: var(--text-xs); }
.chart-tabs { display: flex; flex: 1; min-width: 0; overflow-x: auto; scrollbar-width: thin; }
.chart-tabs button {
  position: relative;
  flex: none;
  border: 0;
  background: none;
  color: var(--color-text-secondary);
  font: inherit;
  padding: 7px 10px;
  cursor: pointer;
}
.chart-tabs button:hover { color: var(--color-primary-hover); }
.chart-tabs button[aria-selected="true"] { color: var(--color-primary-hover); }
.chart-tabs button[aria-selected="true"]::after { content: ''; position: absolute; inset: auto 8px 0; border-bottom: 2px solid currentColor; }
.chart-refresh-slot { flex: none; inline-size: 4.5rem; display: flex; justify-content: flex-end; }
.chart-refresh { display: inline-flex; align-items: center; gap: 5px; color: var(--color-primary-hover); }
.chart-refresh-spinner {
  appearance: none;
  inline-size: 12px;
  block-size: 12px;
  border: 1.5px solid currentColor;
  border-top-color: transparent;
  border-radius: 50%;
  background: none;
  animation: chart-refresh-spin 0.8s linear infinite;
}
.chart-refresh-spinner::-webkit-progress-bar { display: none; background: none; }
.chart-refresh-spinner::-webkit-progress-value { display: none; background: none; }
.chart-refresh-spinner::-moz-progress-bar { display: none; background: none; }
@keyframes chart-refresh-spin { to { transform: rotate(1turn); } }
@media (prefers-reduced-motion: reduce) {
  .chart-refresh-spinner { animation-duration: 6s; }
}
.chart-state { min-height: 204px; margin: 0; display: grid; place-items: center; color: var(--color-text-muted); font-size: var(--text-sm); }
.is-multi-period .chart-state { min-height: 320px; }
.stock-evidence { border-inline-start: 1px solid var(--color-border); padding-inline-start: 13px; }
.stock-evidence h3 { font-size: var(--text-sm); margin: 0 0 6px; }
.fills-list { list-style: none; margin: 0; padding: 0 0 8px; }
.fills-list li { padding-block: 4px; font-size: var(--text-sm); white-space: normal; }
.fills-list time { display: block; margin-top: 3px; font-size: var(--text-xs); color: var(--color-text-muted); }
.stock-totals { margin: 0; padding-block: 6px; border-top: 1px solid var(--color-border); }
.stock-totals div { display: flex; justify-content: space-between; gap: 6px; font-size: var(--text-sm); margin-block: 3px; }
.stock-totals dt { color: var(--color-text-muted); }
.stock-totals dd { margin: 0; font-weight: 600; }
.closing-formula { margin: 0 0 8px; color: var(--color-text-muted); font-size: var(--text-xs); }
.stock-actions { display: flex; gap: 8px; }
.stock-actions button {
  border: 1px solid var(--color-border);
  background: var(--color-surface);
  border-radius: var(--radius-sm);
  padding: 4px 7px;
  color: var(--color-primary-hover);
  cursor: pointer;
}
.table-state { text-align: center; padding: 28px 16px; color: var(--color-text-secondary); }
@container (width < 40rem) {
  .positions-table :is(th, td):not([colspan]) { padding-inline: 9px; }
}
@container (width < 33rem) {
  .position-detail-layout { grid-template-columns: minmax(0, 1fr); padding-inline: 9px; }
  .stock-evidence { border-inline-start: 0; padding: 8px 0 0; border-top: 1px solid var(--color-border); }
}
</style>
