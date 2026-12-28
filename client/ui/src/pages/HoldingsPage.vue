<script setup lang="ts">
defineOptions({ name: 'HoldingsPage' })
import { ref, computed, watch, onMounted, onUnmounted, onActivated, onDeactivated } from 'vue'
import { useRouter } from 'vue-router'
import { useHoldingsStore } from '@/stores/holdings'
import { useOperationStore } from '@/stores/operation'
import { getBatchIntraday } from '@/api/market'
import { marketWS } from '@/api/ws'
import Card from '@/components/common/Card.vue'
import Spinner from '@/components/common/Spinner.vue'
import Modal from '@/components/common/Modal.vue'
import PositionTable from './holdings/PositionTable.vue'
import HoldingFactorRisk from './holdings/HoldingFactorRisk.vue'
import WatchlistSection from './holdings/WatchlistSection.vue'
import WatchFactorChanges from './impact/WatchFactorChanges.vue'
import type { Quote } from '@/types'

const store = useHoldingsStore()
const opStore = useOperationStore()
const router = useRouter()
const selectedActivity = ref<'deal' | 'order'>('deal')
const refreshing = ref(false)
let refreshTimer: ReturnType<typeof setInterval> | null = null
let active = false
let generation = 0
const tradeActivity = computed(() => [
  { kind: 'deal', heading: '今日成交', label: '成交', state: store.dealsActivity },
  { kind: 'order', heading: '今日委托', label: '委托', state: store.ordersActivity },
] as const)
const showTradeActivity = computed<boolean>((wasVisible) => {
  const orders = store.ordersActivity
  if (orders.status === 'loading') return wasVisible === true
  return orders.status === 'ready' && orders.rows.length > 0
})
const activityLoading = computed(() => refreshing.value || tradeActivity.value.some(item => item.state.status === 'loading'))
const activityMessage = computed(() => {
  if (store.error || showTradeActivity.value) return ''
  const orders = store.ordersActivity
  return orders.status === 'unavailable' ? orders.message : ''
})
const account = computed(() => store.summary ?? store.asset)
const holdingRows = computed(() => [...(store.summary?.holding_rows ?? [])]
  .sort((left, right) => Math.abs(right.today_net_profit ?? 0) - Math.abs(left.today_net_profit ?? 0)))
const closedCount = computed(() => holdingRows.value.filter(row => row.is_closed).length)

function accountNumber(value: number | null | undefined, digits = 2): string {
  return value == null || !Number.isFinite(value) ? '—' :
    value.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function profitColor(value: number | null | undefined): string {
  return value == null || value === 0 ? '' : value < 0 ? 'loss' : 'gain'
}

function navigateActivityTabs(event: KeyboardEvent): void {
  const { key } = event
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(key)) return
  event.preventDefault()
  selectedActivity.value = key === 'Home' ? 'deal' : key === 'End' ? 'order' :
    selectedActivity.value === 'deal' ? 'order' : 'deal'
  const tabs = event.currentTarget as HTMLElement
  tabs.querySelector<HTMLButtonElement>('#activity-tab-' + selectedActivity.value)?.focus()
}

async function refreshActivity(): Promise<void> {
  if (!active || refreshing.value || store.loading) return
  const current = generation
  refreshing.value = true
  try {
    if (store.error) await store.loadHoldings()
    else await Promise.all([store.fetchPortfolio(true), store.fetchTradeActivity()])
  } finally {
    if (current === generation) refreshing.value = false
  }
}

// ── 自选股（核心逻辑复用共享 composable） ──
import { useWatchlist } from '@/composables/useWatchlist'
const wl = useWatchlist()
const watchlistQuotes = ref<Record<string, Quote>>({})
const watchlistQuoteOwner = Symbol('持仓页自选股')
let offWatchlistQuotes: (() => void) | null = null

function syncWatchlistQuoteSubscription(): void {
  if (!offWatchlistQuotes) return
  const codes = new Set(wl.codes.value)
  for (const code of Object.keys(watchlistQuotes.value)) {
    if (!codes.has(code)) delete watchlistQuotes.value[code]
  }
  for (const code of codes) {
    const snapshot = marketWS.getQuoteSnapshot(code)
    if (snapshot) watchlistQuotes.value[code] = snapshot
  }
  if (codes.size) marketWS.subscribe('quote', [...codes], watchlistQuoteOwner)
  else marketWS.unsubscribe('quote', watchlistQuoteOwner)
}

function startWatchlistQuotes(): void {
  if (offWatchlistQuotes) return
  offWatchlistQuotes = marketWS.on('quote', ({ code, data }) => {
    if (!wl.codes.value.includes(code)) return
    if (Number.isFinite(data?.last_price) && data.last_price > 0) watchlistQuotes.value[code] = data
    else delete watchlistQuotes.value[code]
  })
  syncWatchlistQuoteSubscription()
}

function stopWatchlistQuotes(): void {
  if (!offWatchlistQuotes) return
  offWatchlistQuotes()
  offWatchlistQuotes = null
  marketWS.unsubscribe('quote', watchlistQuoteOwner)
}

watch(wl.codes, () => {
  syncWatchlistQuoteSubscription()
  for (const code of Object.keys(watchlistIntraday.value)) {
    if (!wl.codes.value.includes(code)) {
      loadedIntradayCodes.value.delete(code)
      delete watchlistIntraday.value[code]
    }
  }
})

// ── 分时图 (Sparkline) ──
const watchlistIntraday = ref<Record<string, number[]>>({})
const loadedIntradayCodes = ref<Set<string>>(new Set())
const loadingIntradayCodes = ref<Set<string>>(new Set())

// 后端 backfill 是后台线程逐只补下载：本次请求缺数的股票短周期重试（≤3 次），
// 下载一完成下一轮就命中——不再干等 30s 轮询（修"一直转圈"）
const intradayRetry = new Map<string, number>()
let retryTimer: ReturnType<typeof setTimeout> | null = null
let initialTimer: ReturnType<typeof setTimeout> | null = null
let watchlistSyncing = false
const intradayError = ref('')
const retryCodes = new Set<string>()

function scheduleIntradayRetry(missed: string[]): void {
  for (const code of missed) {
    const attempts = intradayRetry.get(code) ?? 0
    if (attempts >= 3) continue
    intradayRetry.set(code, attempts + 1)
    retryCodes.add(code)
  }
  if (retryTimer || !retryCodes.size) return
  retryTimer = setTimeout(() => {
    retryTimer = null
    const codes = [...retryCodes]
    retryCodes.clear()
    void loadBatchIntraday(codes)
  }, 5000)
}

async function loadBatchIntraday(codes: string[]): Promise<void> {
  if (!active || document.visibilityState === 'hidden') return
  const current = generation
  const toLoad = codes.filter(c => wl.codes.value.includes(c) &&
    !loadedIntradayCodes.value.has(c) && !loadingIntradayCodes.value.has(c))
  if (!toLoad.length) return
  for (const code of toLoad) loadingIntradayCodes.value.add(code)
  try {
    const r = await getBatchIntraday(toLoad, undefined, true)
    if (!active || current !== generation) return
    if (r.code !== 200 || !r.data) throw new Error(r.msg || '接口未返回分时数据')
    intradayError.value = ''
    const missed: string[] = []
    for (const code of toLoad) {
      if (!wl.codes.value.includes(code)) continue
      const prices = r.data[code]
      if (Array.isArray(prices) && prices.length && prices.every(p => Number.isFinite(p) && p > 0)) {
        watchlistIntraday.value[code] = prices
        loadedIntradayCodes.value.add(code)
        intradayRetry.delete(code)
        retryCodes.delete(code)
      } else {
        delete watchlistIntraday.value[code]
        missed.push(code)
      }
    }
    scheduleIntradayRetry(missed)
  } catch (e: unknown) {
    if (!active || current !== generation) return
    for (const code of toLoad) delete watchlistIntraday.value[code]
    intradayError.value = '自选分时加载失败，' + (e instanceof Error ? e.message : '请检查行情连接')
  } finally {
    if (current === generation) {
      for (const code of toLoad) loadingIntradayCodes.value.delete(code)
    }
  }
}

function loadIntradayForCode(code: string): void {
  void loadBatchIntraday([code])
}

async function readAccount(): Promise<void> {
  const opId = opStore.start('正在加载持仓数据', 'ui')
  const current = generation
  void loadAlerts()
  await store.loadHoldings()
  if (store.error && current === generation) opStore.fail(opId, store.error)
  else opStore.complete(opId, current === generation ? '持仓核心数据加载完成' : '已结束上次持仓读取')
}

function activate(): void {
  if (active) return
  active = true
  const current = ++generation
  startWatchlistQuotes()
  void readAccount()
  initialTimer = setTimeout(async () => {
    initialTimer = null
    await wl.ready
    if (active && current === generation) void loadBatchIntraday(wl.codes.value.slice(0, 3))
  }, 1500)
  refreshTimer = setInterval(() => {
    if (document.visibilityState === 'hidden') return
    void refreshActivity()
    void loadAlerts()
    loadedIntradayCodes.value.clear()
    intradayRetry.clear()
    void loadBatchIntraday(wl.codes.value.slice(0, 3))
  }, 30000)
  window.addEventListener('focus', onFocusRefresh)
}

function deactivate(): void {
  if (!active) return
  active = false
  ++generation
  refreshing.value = false
  stopWatchlistQuotes()
  if (refreshTimer) clearInterval(refreshTimer)
  if (initialTimer) clearTimeout(initialTimer)
  if (retryTimer) clearTimeout(retryTimer)
  refreshTimer = initialTimer = retryTimer = null
  retryCodes.clear()
  intradayRetry.clear()
  loadingIntradayCodes.value.clear()
  loadedIntradayCodes.value.clear()
  watchlistIntraday.value = {}
  watchlistQuotes.value = {}
  intradayError.value = ''
  alertsController?.abort()
  alertsController = null
  alerts.value = []
  alertsError.value = ''
  tradeWarning.value = null
  window.removeEventListener('focus', onFocusRefresh)
}

onMounted(activate)
onActivated(() => {
  if (!active) {
    onFocusRefresh()
    activate()
  }
})
onDeactivated(deactivate)
onUnmounted(deactivate)

function onFocusRefresh() {
  if (watchlistSyncing) return
  watchlistSyncing = true
  wl.sync().finally(() => { watchlistSyncing = false })
}

// ── 今日告警（29-SPEC：止损/止盈/加仓触发记录） ──
const alerts = ref<any[]>([])
const alertsError = ref('')
let alertsController: AbortController | null = null
const watchlistError = ref('')
const tradeWarning = ref<{ action: string; code: string; name: string } | null>(null)
const ALERT_META: Record<string, { label: string; color: string }> = {
  take_profit: { label: '止盈', color: '#2ecc71' },
  stop_loss: { label: '止损', color: '#e74c3c' },
  add_plan: { label: '加仓', color: '#f39c12' },
}
async function loadAlerts(): Promise<void> {
  if (!active || alertsController) return
  const controller = new AbortController()
  alertsController = controller
  try {
    const r = await fetch('/api/local/plans/alerts?limit=10', { signal: controller.signal })
    const j = await r.json()
    if (controller.signal.aborted) return
    if (r.ok === false || j?.code !== 200 || !Array.isArray(j?.data?.alerts)) {
      throw new Error(j?.msg || '告警数据不可用')
    }
    if (!store.verifyAccountRevision(j.account_revision)) return
    alerts.value = j.data.alerts
    alertsError.value = ''
  } catch (e: unknown) {
    if (controller.signal.aborted) return
    alerts.value = []
    alertsError.value = '告警加载失败，' + (e instanceof Error ? e.message : '请检查连接')
  } finally {
    if (alertsController === controller) alertsController = null
  }
}

watch(() => store.accountVersion, () => {
  alertsController?.abort()
  alertsController = null
  alerts.value = []
  alertsError.value = ''
  tradeWarning.value = null
  selectedActivity.value = 'deal'
  if (active) void readAccount()
})

function showTradeWarning(action: string, code: string, name: string): void {
  tradeWarning.value = { action, code, name: name || code }
}

function goToStock(code: string) {
  router.push(`/stock/${code}`)
}

async function removeWatchlistEntry(code: string): Promise<void> {
  watchlistError.value = ''
  try {
    await wl.remove(code)
  } catch (e: unknown) {
    watchlistError.value = e instanceof Error ? e.message : '移除自选失败'
  }
}
</script>

<template>
  <div class="holdings-page">
    <!-- 加载状态 -->
    <Spinner v-if="store.loading && !store.asset" text="加载中..." />

    <!-- 今日告警（29-SPEC：止损/止盈/加仓触发记录，持仓页即时可见） -->
    <p v-if="alertsError" role="alert" class="account-warning">{{ alertsError }}
      <button type="button" class="activity-refresh" @click="loadAlerts">重试</button>
    </p>
    <div v-if="alerts.length" class="card alerts-card">
      <div class="alerts-head">
        <span class="alerts-title">今日告警</span>
        <span class="alerts-count">{{ alerts.length }} 条</span>
      </div>
      <div v-for="a in alerts" :key="a.alert_id" class="alert-row">
        <span class="alert-badge" :style="{ background: ALERT_META[a.trigger_type]?.color || '#888' }">
          {{ ALERT_META[a.trigger_type]?.label || a.trigger_type }}
        </span>
        <span class="alert-stock" @click="goToStock(a.stock_code)">{{ a.stock_code }}<template v-if="a.stock_name"> {{ a.stock_name }}</template></span>
        <span class="alert-cond">{{ a.trigger_text }}</span>
        <span class="alert-price">{{ typeof a.trigger_price === 'number' ? a.trigger_price.toFixed(2) : '--' }} → {{ typeof a.last_price === 'number' ? a.last_price.toFixed(2) : '--' }}</span>
        <span class="alert-action" v-if="a.plan_action">{{ a.plan_action }}</span>
        <span class="alert-time">{{ a.fired_at?.slice(11) }}</span>
        <span class="alert-status" :class="a.status">{{ a.status === 'acked' ? '已读' : '未读' }}</span>
      </div>
    </div>

    <!-- 错误状态 -->
    <p v-if="store.error" role="alert" class="account-warning">{{ store.error }}
      <button type="button" class="activity-refresh" :disabled="store.loading || refreshing" @click="readAccount">重新读取</button>
    </p>
    <p v-if="activityMessage" role="status" class="account-warning">{{ activityMessage }}</p>

    <Card v-if="account" class="account-overview">
      <template #header>
        <span>账户概览</span><span class="account-meta">人民币 A 股</span>
      </template>
      <template #extra>
        <span v-if="store.summary" class="account-meta">仓位 <strong>{{ accountNumber(store.summary.position_ratio, 1) }}%</strong></span>
      </template>
      <dl class="account-metrics">
        <div><dt>总资产</dt><dd>{{ accountNumber(account.total_asset) }}</dd></div>
        <div><dt>浮动盈亏</dt><dd :class="profitColor(account.position_profit)">{{ accountNumber(account.position_profit) }}</dd></div>
        <div class="daily-profit" title="扣除当日交割单实收费用。比率以当前总资产减当日净盈亏为基数。">
          <dt>当日净盈亏</dt>
          <dd :class="profitColor(store.summary?.today_net_profit)">
            <span class="daily-profit-amount">{{ accountNumber(store.summary?.today_net_profit) }}</span>
            <small v-if="store.summary?.today_net_profit_ratio != null">{{ accountNumber(store.summary.today_net_profit_ratio) }}%</small>
          </dd>
        </div>
        <div><dt>总市值</dt><dd>{{ accountNumber(account.market_value) }}</dd></div>
        <div><dt>可用资金</dt><dd>{{ accountNumber(account.cash) }}</dd></div>
        <div><dt>可取资金</dt><dd class="unavailable-amount" title="当前账户数据未提供可取资金">—</dd></div>
      </dl>
      <p v-if="store.summary?.trade_date" class="account-note">
        收益交易日 {{ store.summary.trade_date }}
        <template v-if="store.summary.read_at && store.summary.trade_date !== store.summary.read_at.slice(0, 10)">
          · 开盘前沿用上一交易日
        </template>
      </p>
      <p v-if="store.summary?.today_net_profit_reason" class="account-note" role="status">
        {{ store.summary.today_net_profit_reason }}
      </p>
    </Card>

    <p v-if="store.summary?.positions_ok && store.summary.positions_verified === false" role="status" class="account-warning">
      当前持仓来自未完整核验的 QMT 数据，暂不能确认是否已清仓。
    </p>
    <PositionTable v-if="store.summary"
      :positions="holdingRows"
      :holding-count="store.summary.holding_count"
      :closed-count="closedCount"
      :positions-ok="store.summary.positions_ok === true"
      :trade-date="store.summary.trade_date"
      :read-at="store.summary.read_at"
      @go-to-stock="goToStock"
      @quick-sell="(code, name) => showTradeWarning('下单', code, name)"
    />

    <HoldingFactorRisk :key="store.accountVersion" :positions="store.summary?.positions_ok ? store.summary.positions : undefined" :portfolio-date="store.summary?.trade_date" />

    <Card v-if="showTradeActivity" class="activity-panel">
      <template #header><span>交易记录</span></template>
      <template #extra>
        <button type="button" class="activity-refresh" :disabled="activityLoading" @click="refreshActivity">
          刷新数据
        </button>
      </template>
      <div class="trade-activity">
        <div class="activity-tabs" role="tablist" aria-label="交易记录类型" @keydown="navigateActivityTabs">
          <button v-for="panel in tradeActivity" :id="'activity-tab-' + panel.kind" :key="panel.kind"
            type="button" role="tab" :aria-selected="selectedActivity === panel.kind"
            :tabindex="selectedActivity === panel.kind ? 0 : -1" @click="selectedActivity = panel.kind">
            {{ panel.label }}
          </button>
        </div>
        <section v-for="panel in tradeActivity" v-show="selectedActivity === panel.kind" :key="panel.kind"
          class="activity-content" role="tabpanel" :aria-labelledby="'activity-tab-' + panel.kind"
          :tabindex="panel.state.status === 'ready' && panel.state.rows.length ? undefined : 0">
          <span :id="'activity-' + panel.kind" class="visually-hidden">{{ panel.heading }}</span>
          <div class="activity-status" role="status">
            <p v-if="panel.state.status === 'unavailable'" class="activity-error">{{ panel.state.message }}</p>
            <template v-else-if="panel.state.status === 'ready'">
              <p>QMT 客户端缓存 · {{ panel.state.trade_date }} · 读取于
                <time :datetime="panel.state.read_at">{{ panel.state.read_at.slice(0, 10) }} {{ panel.state.read_at.slice(11, 19) }}</time>
              </p>
              <p v-if="!panel.state.rows.length">未查到当日{{ panel.label }}</p>
            </template>
            <p v-else>{{ panel.state.status === 'loading' ? '查询中…' : '等待查询' }}</p>
          </div>
          <div v-if="panel.state.status === 'ready' && panel.state.rows.length" class="activity-scroll"
            role="region" :aria-labelledby="`activity-${panel.kind}`" tabindex="0">
            <table>
              <thead>
                <tr>
                  <th scope="col">时间</th><th scope="col">标的</th><th scope="col">方向</th>
                  <th scope="col">{{ panel.kind === 'order' ? '委托价' : '成交价' }}</th>
                  <th scope="col">{{ panel.kind === 'order' ? '已成/委托量' : '成交量' }}</th>
                  <th v-if="panel.kind === 'order'" scope="col">状态</th>
                  <th v-if="panel.kind === 'order'" scope="col">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(row, index) in panel.state.rows" :key="index">
                  <td>{{ row.time ?? '未提供' }}</td><td>{{ row.stock_name }} {{ row.stock_code }}</td>
                  <td>{{ row.side }}</td><td>{{ row.price > 0 ? row.price.toFixed(3) : '未报限价' }}</td>
                  <td>{{ 'traded' in row ? `${row.traded ?? '—'}/${row.volume}` : row.volume }}</td>
                  <td v-if="'status' in row">{{ row.status }}</td>
                  <td v-if="'is_done' in row">
                    <button v-if="row.is_done === false" type="button" class="btn-cancel"
                      @click="showTradeWarning('撤单', row.stock_code, row.stock_name)">撤单提示</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </Card>

    <!-- 自选股（子组件） -->
    <WatchFactorChanges :codes="wl.codes.value" />
    <div v-if="intradayError" class="watchlist-action-error" role="alert">{{ intradayError }}</div>
    <div v-if="watchlistError" class="watchlist-action-error" role="alert">{{ watchlistError }}</div>
    <WatchlistSection
      :codes="wl.codes.value"
      :quotes="watchlistQuotes"
      :intraday-data="watchlistIntraday"
      :loading-codes="loadingIntradayCodes"
      @go-to-stock="goToStock"
      @load-intraday="loadIntradayForCode"
      @remove="removeWatchlistEntry"
    />

    <Modal :show="!!tradeWarning" title="交易通道未接入" @update:show="!$event && (tradeWarning = null)">
      <div class="trade-warning" role="alert">
        <p class="trade-warning-title">{{ tradeWarning?.name }}（{{ tradeWarning?.code }}）</p>
        <p>当前数据源未接入实盘交易，本次{{ tradeWarning?.action }}不会提交。请在券商客户端手动处理。</p>
        <div class="trade-warning-actions">
          <button type="button" class="trade-warning-ack" @click="tradeWarning = null">我知道了</button>
        </div>
      </div>
    </Modal>
  </div>
</template>

<style scoped>
.alerts-card {
  background: #fff;
  border: 1px solid #eee;
  border-left: 3px solid #2980b9;
  border-radius: 8px;
  padding: 14px;
  margin-bottom: 10px;
}
.alerts-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.alerts-title {
  font-size: 15px;
  font-weight: 600;
  color: #333;
}
.alerts-count {
  font-size: 12px;
  color: #999;
}
.alert-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 7px 0;
  font-size: 13px;
  color: #666;
  border-bottom: 1px solid #f0f0f0;
}
.alert-row:last-child {
  border-bottom: none;
}
.alert-badge {
  padding: 2px 8px;
  border-radius: 3px;
  color: #fff;
  font-size: 11px;
  font-weight: 600;
  flex-shrink: 0;
}
.alert-stock {
  color: #2980b9;
  cursor: pointer;
  font-weight: 600;
}
.alert-cond {
  flex: 1 1 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.alert-price {
  font-size: 12px;
  color: #666;
}
.alert-action {
  color: #333;
  font-weight: 500;
}
.alert-time {
  font-size: 11px;
  color: #999;
}
.alert-status {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 3px;
}
.alert-status.acked {
  background: #f0f0f0;
  color: #999;
}
.alert-status.fired {
  background: #e74c3c33;
  color: #e74c3c;
  font-weight: 600;
}

/* 资产网格 */
.account-overview :deep(.card-bd) { padding: var(--space-3) 0 0; }
.account-meta { color: var(--color-text-muted); font-size: var(--text-xs); font-weight: 400; }
.account-meta strong { color: var(--color-text); margin-inline-start: 4px; }
.account-metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  margin: 0;
  border-top: 1px solid var(--color-border);
  font-variant-numeric: tabular-nums;
}
.account-metrics div { padding: 12px 20px; border-inline-end: 1px solid var(--color-border); }
.account-metrics div:nth-child(3n) { border-inline-end: 0; }
.account-metrics div:nth-child(n + 4) { border-top: 1px solid var(--color-border); }
.account-metrics dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
.account-metrics dd {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 8px;
  margin: 4px 0 0;
  font-size: var(--text-2xl);
  font-weight: 700;
}
.account-metrics dd small { font-size: var(--text-sm); }
.account-metrics dd.unavailable-amount { color: var(--color-text-muted); }
.loss { color: var(--color-down); }
.gain { color: var(--color-up); }
.account-note { padding: 8px 20px; margin: 0; border-top: 1px solid var(--color-border); color: var(--color-text-secondary); }
@media (max-width: 560px) {
  .account-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .account-metrics div:nth-child(n) { padding-inline: 12px; border-inline-end: 1px solid var(--color-border); }
  .account-metrics div:nth-child(2n) { border-inline-end: 0; }
  .account-metrics div:nth-child(n + 3) { border-top: 1px solid var(--color-border); }
  .account-metrics dd { font-size: var(--text-xl); }
}
.account-warning {
  display: flex;
  gap: var(--space-2);
  align-items: center;
  flex-wrap: wrap;
  margin: 0 0 var(--space-2);
  padding: var(--space-3) var(--space-4);
  background: var(--color-surface);
  border-left: 3px solid var(--color-warning);
  color: var(--color-warning);
  overflow-wrap: anywhere;
  font-size: var(--text-sm);
}

/* ── 交易告警 ── */
.trade-warning {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  color: var(--color-text-secondary);
  line-height: 1.7;
}
.trade-warning-title {
  margin: 0;
  color: var(--color-text);
  font-weight: 600;
}
.trade-warning-actions {
  display: flex;
  justify-content: flex-end;
}
.trade-warning-ack {
  padding: 6px 14px;
  border: 1px solid var(--color-warning);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  cursor: pointer;
}
.btn-cancel {
  padding: 3px 10px;
  border: 1px solid #b45309;
  border-radius: 4px;
  background: #fff;
  color: #b45309;
  font-size: 12px;
  cursor: pointer;
}

/* ── 自选股 ── */
.watchlist-action-error {
  color: #b42318;
  font-size: var(--text-sm);
  padding: 8px 12px;
  background: #fef3f2;
  border-radius: var(--radius-md);
}

.activity-panel :deep(.card-bd) { padding: var(--space-2) 0 0; }
.activity-tabs { display: flex; gap: 16px; border-bottom: 1px solid var(--color-border); padding-inline: var(--space-5); }
.activity-tabs button {
  position: relative;
  min-height: 34px;
  padding: 0 2px;
  background: none;
  border: 0;
  color: var(--color-text-secondary);
  cursor: pointer;
  font: inherit;
}
.activity-tabs button[aria-selected="true"] { color: var(--color-primary-hover); }
.activity-tabs button[aria-selected="true"]::after {
  position: absolute;
  inset: auto 0 0;
  content: "";
  border-bottom: 2px solid currentColor;
}
.activity-content { padding: 7px var(--space-5) var(--space-3); }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.activity-status p { margin: 4px 0; color: var(--color-text-secondary); font-size: var(--text-sm); }
.activity-status .activity-error { color: var(--color-danger, #b42318); }
.activity-scroll { overflow: auto; margin-top: 8px; }
.activity-scroll table { width: 100%; border-collapse: collapse; font-size: var(--text-sm); }
.activity-scroll :is(th, td) { padding: 8px; text-align: left; white-space: nowrap; border-bottom: 1px solid var(--color-border); }
.activity-refresh {
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  color: var(--color-text);
  cursor: pointer;
  font-size: var(--text-sm);
  padding: 4px 10px;
  margin-inline-start: 8px;
}
.activity-refresh:disabled { cursor: wait; opacity: 0.65; }
</style>
